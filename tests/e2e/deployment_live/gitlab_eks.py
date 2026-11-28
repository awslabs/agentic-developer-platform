"""Read-only binding from the initial native GitLab invocation to its EKS worker.

Capture before approving the first planner gate: successful KEDA Jobs have a
short retention history. A missing/garbage-collected worker is incomplete proof.
"""
from .common import poll, require


def observe_trigger(context, invocation):
    selected = context.target["gitlab"]["eks"]
    tenant = context.target["owner"]["org_id"]
    invocation_id = invocation["invocation_id"]
    images = [c for c in context.target["provenance"] if c["module"] == "agent-worker" and c["kind"] == "ecr"]
    require(len(images) == 1, "worker_image_provenance_missing")
    image = images[0]["artifact"]

    def authority(pk, sk, fields):
        names = {"#f" + str(i): field for i, field in enumerate(fields)}
        return context.client("dynamodb").get_item(TableName=selected["authority_table"],
            Key={"pk": {"S": pk}, "sk": {"S": sk}}, ConsistentRead=True,
            ProjectionExpression=", ".join(names), ExpressionAttributeNames=names).get("Item", {})

    def read():
        dispatch = authority("INVOCATION#" + invocation_id, "DISPATCH", ["tenant_id"])
        require(dispatch.get("tenant_id") == {"S": tenant}, "eks_invocation_tenant_changed")
        execution = authority("TENANT#" + tenant, "EXEC#" + invocation_id,
                              ["workload_binding", "pod_name", "current_attempt"])
        uid, name = execution.get("workload_binding", {}).get("S"), execution.get("pod_name", {}).get("S")
        require(uid and name and invocation.get("run_id") == name, "eks_invocation_pod_binding_missing")
        reverse = authority("POD#" + uid, "BINDING", ["invocation_id", "tenant_id", "attempt"])
        require(reverse == {"invocation_id": {"S": invocation_id}, "tenant_id": {"S": tenant},
                            "attempt": execution["current_attempt"]}, "eks_pod_reverse_binding_changed")
        pod = context.kube(selected["cluster"], selected["namespace"], "pod", name)
        require(pod["metadata"]["uid"] == uid and pod["metadata"]["name"] == name
                and pod["metadata"]["namespace"] == selected["namespace"]
                and pod["spec"]["serviceAccountName"] == selected["service_account"], "eks_worker_identity_changed")
        owners = [r for r in pod["metadata"].get("ownerReferences", []) if r["kind"] == "Job" and r.get("controller")]
        require(len(owners) == 1, "eks_worker_job_ambiguous")
        job = context.kube(selected["cluster"], selected["namespace"], "job", owners[0]["name"])
        require(job["metadata"]["uid"] == owners[0]["uid"], "eks_worker_job_changed")
        parents = [r for r in job["metadata"].get("ownerReferences", []) if r["kind"] == "ScaledJob" and r.get("controller")]
        require(len(parents) == 1 and parents[0]["name"] == selected["scaled_job"], "eks_worker_scaledjob_changed")
        scaled = context.kube(selected["cluster"], selected["namespace"], "scaledjob", selected["scaled_job"])
        require(scaled["metadata"]["uid"] == parents[0]["uid"], "eks_worker_scaledjob_changed")
        containers = [c for c in pod["spec"]["containers"] if c["name"] == "agent-worker"]
        statuses = [c for c in pod["status"].get("containerStatuses", []) if c["name"] == "agent-worker"]
        require(len(containers) == len(statuses) == 1 and containers[0]["image"] == image
                and statuses[0].get("imageID", "").removeprefix("docker-pullable://").removeprefix("containerd://")
                    .rsplit("@", 1)[-1] == image.rsplit("@", 1)[-1], "eks_worker_image_not_qualified")
        require(not any(v["name"] == "JOB_NAME" for v in containers[0].get("env", [])),
                "eks_worker_run_id_mapping_changed")
        terminal = statuses[0].get("state", {}).get("terminated")
        if not terminal:
            return None
        require(terminal["exitCode"] == 0 and pod["status"]["phase"] != "Failed", "eks_worker_execution_failed")
        if pod["status"]["phase"] != "Succeeded" or not any(
                c["type"] == "Complete" and c["status"] == "True" for c in job["status"].get("conditions", [])):
            return None
        return {"invocation_id": invocation_id, "attempt": int(execution["current_attempt"]["N"]),
                "cluster": selected["cluster"], "namespace": selected["namespace"], "pod_name": name, "pod_uid": uid,
                "job_name": owners[0]["name"], "job_uid": owners[0]["uid"], "scaled_job_uid": parents[0]["uid"],
                "image": image, "source_sha": images[0]["source_sha"], "exit_code": 0,
                "pod_phase": "Succeeded", "job_complete": True}

    return poll(read, seconds=180, interval=5)
