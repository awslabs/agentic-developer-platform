"""Read an admitted collector workload through the selected Kubernetes provider."""

import base64
import hashlib
import json
import re
import subprocess
from datetime import datetime, timedelta
from urllib.parse import urlsplit

import native_source


DIGEST = re.compile(r"sha256:[0-9a-f]{64}\Z")
NAME = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\Z")
NODE_NAME = re.compile(r"[a-z0-9](?:[a-z0-9-]*[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]*[a-z0-9])?)*\Z")
UID = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}\Z")


class MetricsNotReady(ValueError):
    pass


def valid_node_name(value):
    return isinstance(value, str) and 0 < len(value) <= 253 and NODE_NAME.fullmatch(value) is not None


def kubernetes(config, verb, kind, name, body=None):
    kubeconfig, namespace = config.get("kubeconfig"), config.get("namespace")
    valid_name = valid_node_name(name) if kind == "node" else isinstance(name, str) and NAME.fullmatch(name)
    if (not isinstance(kubeconfig, str) or not kubeconfig.startswith("/") or
            not isinstance(namespace, str) or not NAME.fullmatch(namespace) or
            verb not in ("get", "create") or kind not in ("secret", "job", "pods", "pod", "metrics", "node") or
            not valid_name):
        raise ValueError("selected Kubernetes provider configuration is incomplete")
    command = ["kubectl", "--kubeconfig", kubeconfig, "--namespace", namespace]
    if kind == "metrics" and verb == "get":
        command += ["get", "pods.metrics.k8s.io", name, "-o", "json", "--ignore-not-found=true"]
    elif kind == "pods":
        command += ["get", "pods", "--selector", f"job-name={name}", "-o", "json"]
    elif verb == "create" and kind == "job" and body is not None:
        command += ["create", "-f", "-", "-o", "json"]
    elif verb == "get":
        command += ["get", kind, name, "-o", "json"]
        if kind == "job":
            command += ["--ignore-not-found=true"]
    else:
        raise ValueError("unsupported selected Kubernetes operation")
    try:
        completed = subprocess.run(command, input=json.dumps(body).encode() if body else None,
                                   stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=30, check=True)
        if len(completed.stdout) > 65536:
            raise ValueError("Kubernetes readback exceeds selected bound")
        if kind in ("job", "metrics") and verb == "get" and not completed.stdout.strip():
            return None
        return json.loads(completed.stdout)
    except (OSError, subprocess.SubprocessError, UnicodeError, ValueError) as error:
        raise ValueError("selected Kubernetes provider readback is unavailable") from error


def _instant(value):
    try:
        result = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if result.utcoffset() is not None:
            return result
    except (AttributeError, ValueError, TypeError):
        pass
    raise ValueError("workload observation time is missing or invalid")


def termination_finish_interval(value):
    finished = _instant(value)
    native_seconds = (isinstance(value, str) and re.fullmatch(
        r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:Z|[+-][0-9]{2}:[0-9]{2})", value))
    return finished, finished + timedelta(seconds=1) if native_seconds else finished


def termination_precedes_completion(finished, upper, completed):
    return upper <= completed if upper > finished else finished < completed


def _selection(config):
    job = config.get("job") if isinstance(config, dict) else None
    if (not isinstance(job, dict) or
            config.get("enabled") is not True or config.get("connectors_enabled") is not True or
            any(not isinstance(job.get(field), str) or not job[field] for field in
                ("tenant_id", "product_id", "project_id", "job_id", "url", "authorization")) or
            not isinstance(job.get("allowed_hosts"), list) or not job["allowed_hosts"] or
            any(not isinstance(config.get(field), str) or not NAME.fullmatch(config[field]) for field in
                ("namespace", "service_account", "config_secret", "ca_configmap_name", "cell_id")) or
            any(not isinstance(config.get(field), str) or not config[field] for field in
                ("existing_db_endpoint", "existing_db_resource_id", "writer_db_username",
                 "reader_db_username", "database_name", "database_ref", "role_ref", "worker_gateway_url")) or
            config["writer_db_username"] == config["reader_db_username"] or
            not isinstance(config.get("worker_allowed_hosts"), list) or not config["worker_allowed_hosts"] or
            any(not isinstance(host, str) or not host for host in config["worker_allowed_hosts"]) or
            not isinstance(config.get("worker_role_arn"), str) or
            not re.fullmatch(r"arn:aws:iam::[0-9]{12}:role/[A-Za-z0-9_+=,.@/-]+", config["worker_role_arn"]) or
            not isinstance(config.get("aws_region"), str) or
            not re.fullmatch(r"[a-z]{2}-[a-z]+-[0-9]", config["aws_region"]) or
            not isinstance(config.get("schema_manifest_sha256"), str) or
            not re.fullmatch(r"[0-9a-f]{64}", config["schema_manifest_sha256"]) or
            not isinstance(config.get("image"), str) or "@" not in config["image"] or
            not DIGEST.fullmatch(config["image"].split("@")[-1]) or
            type(config.get("run_index")) is not int or not 1 <= config["run_index"] <= 10 or
            not isinstance(config.get("source_revision"), str) or
            not re.fullmatch(r"[0-9a-f]{40}", config["source_revision"])):
        raise ValueError("pinned Product job and collector workload selection required")
    parsed = urlsplit(job["url"])
    gateway = urlsplit(config["worker_gateway_url"])
    if (parsed.scheme != "https" or parsed.hostname not in job["allowed_hosts"] or
            parsed.port not in (None, 443) or parsed.username or parsed.password or
            parsed.query or parsed.fragment or parsed.path !=
            f"/v1/products/{job['product_id']}/projects/{job['project_id']}/collection-jobs/{job['job_id']}"):
        raise ValueError("exact Product collection job endpoint required")
    if (gateway.scheme != "https" or gateway.hostname not in config["worker_allowed_hosts"] or
            gateway.username or gateway.password or
            gateway.query or gateway.fragment or gateway.path not in ("", "/") or gateway.port not in (None, 443)):
        raise ValueError("selected worker Gateway endpoint required")
    name = "devlake-" + hashlib.sha256((job["job_id"] + "\0" + str(config["run_index"])).encode()).hexdigest()[:32]
    return job, name


def _secret(config, job, api):
    secret = api(config, "get", "secret", config["config_secret"])
    try:
        data = json.loads(base64.b64decode(secret["data"]["config.json"], validate=True))
        metadata = secret["metadata"]
        cell = data["Cells"][0]
        expected_cell = {"DatabaseRef": config["database_ref"], "RoleRef": config["role_ref"],
                         "ResourceID": config["existing_db_resource_id"], "Host": config["existing_db_endpoint"],
                         "Database": config["database_name"], "Writer": config["writer_db_username"],
                         "Reader": config["reader_db_username"], "Region": config["aws_region"],
                         "CAPath": "/etc/devlake-ca/ca.pem"}
        if (set(data) != {"TenantID", "JobID", "ClaimKey", "GatewayURL", "Region", "Cells",
                          "SchemaPath", "BuildManifestPath"} or
                data["TenantID"] != job["tenant_id"] or data["JobID"] != job["job_id"] or
                data["GatewayURL"] != config["worker_gateway_url"] or data["Region"] != config["aws_region"] or
                data["SchemaPath"] != "/usr/share/devlake/schema-manifest.json" or
                data["BuildManifestPath"] != "/usr/share/devlake/source-manifest.json" or
                len(data["Cells"]) != 1 or cell != expected_cell or
                not isinstance(data["ClaimKey"], str) or
                not re.fullmatch(r"[A-Za-z0-9_-]{16,128}", data["ClaimKey"]) or
                metadata["name"] != config["config_secret"] or
                metadata["namespace"] != config["namespace"] or not UID.fullmatch(metadata["uid"]) or
                not isinstance(metadata["resourceVersion"], str) or not metadata["resourceVersion"]):
            raise ValueError("selected worker configuration differs from Product job")
        return metadata["uid"], metadata["resourceVersion"]
    except (KeyError, TypeError, ValueError, IndexError) as error:
        raise ValueError("selected worker configuration differs from Product job") from error


def _template(config, name, job):
    digest = hashlib.sha256(job["job_id"].encode()).hexdigest()
    labels = {"adp-product-job": digest[:63]}
    annotations = {"adp-product-job-sha256": digest}
    environment = {"DEVLAKE_CELL_ID": config["cell_id"], "DEVLAKE_DB_HOST": config["existing_db_endpoint"],
                   "DEVLAKE_DB_RESOURCE_ID": config["existing_db_resource_id"], "DEVLAKE_DB_AUTH": "iam",
                   "DEVLAKE_DB_USERNAME": config["writer_db_username"], "DEVLAKE_DB_SSLMODE": "verify-full",
                   "DEVLAKE_DB_CA_PATH": "/etc/devlake-ca/ca.pem",
                   "DEVLAKE_SCHEMA_MANIFEST_SHA256": config["schema_manifest_sha256"],
                   "FEATURE_DEVLAKE_CONNECTORS_ENABLED": "true", "DEVLAKE_COLLECTION_ENABLED": "true"}
    return {"apiVersion": "batch/v1", "kind": "Job",
            "metadata": {"name": name, "namespace": config["namespace"], "labels": labels, "annotations": annotations},
            "spec": {"backoffLimit": 0, "template": {
                "metadata": {"labels": labels, "annotations": annotations},
                "spec": {"restartPolicy": "Never", "serviceAccountName": config["service_account"],
                         "securityContext": {"runAsNonRoot": True, "seccompProfile": {"type": "RuntimeDefault"}},
                         "containers": [{"name": "worker", "image": config["image"],
                                         "args": ["--config", "/run/adp/config.json"],
                                         "env": [{"name": key, "value": value} for key, value in environment.items()],
                                         "resources": {"requests": {"cpu": "100m", "memory": "128Mi"},
                                                       "limits": {"cpu": "500m", "memory": "512Mi"}},
                                         "securityContext": {"allowPrivilegeEscalation": False,
                                                             "readOnlyRootFilesystem": True, "runAsUser": 65532,
                                                             "capabilities": {"drop": ["ALL"]}},
                                         "volumeMounts": [{"name": "assignment", "mountPath": "/run/adp", "readOnly": True},
                                                          {"name": "rds-ca", "mountPath": "/etc/devlake-ca", "readOnly": True}]}],
                         "volumes": [{"name": "assignment", "secret": {"secretName": config["config_secret"]}},
                                     {"name": "rds-ca", "configMap": {"name": config["ca_configmap_name"],
                                                                       "items": [{"key": "ca.pem", "path": "ca.pem"}]}}]}}}}


def _volumes_match(expected, actual, pod=False):
    if not isinstance(actual, list) or len(actual) < len(expected):
        return False
    for volume in expected:
        matches = [item for item in actual if isinstance(item, dict) and item.get("name") == volume["name"]]
        if len(matches) != 1:
            return False
        kind = "secret" if "secret" in volume else "configMap"
        selected = volume[kind]
        if not isinstance(matches[0].get(kind), dict) or any(
                matches[0][kind].get(field) != value for field, value in selected.items()):
            return False
    return all(item.get("name") in {volume["name"] for volume in expected} or
               (pod and item.get("name", "").startswith("kube-api-access-") and
                isinstance(item.get("projected"), dict)) or
               (pod and item.get("name") == "aws-iam-token" and isinstance(item.get("projected"), dict) and
                isinstance(item["projected"].get("sources"), list) and
                any(isinstance(source, dict) and isinstance(source.get("serviceAccountToken"), dict) and
                    source["serviceAccountToken"].get("audience") == "sts.amazonaws.com" and
                    source["serviceAccountToken"].get("path") == "token"
                    for source in item["projected"]["sources"])) for item in actual)


def _container_match(selected, observed, config=None):
    if any(observed.get(field) != value for field, value in selected.items() if field not in ("volumeMounts", "env")):
        return False
    environment = observed.get("env")
    if not isinstance(environment, list) or any(not isinstance(item, dict) for item in environment):
        return False
    expected = {item["name"]: item["value"] for item in selected["env"]}
    if len({item.get("name") for item in environment}) != len(environment) or any(
            item.get("value") != expected[item["name"]] for item in environment if item.get("name") in expected):
        return False
    if any(not any(item.get("name") == key and item.get("value") == value for item in environment)
           for key, value in expected.items()):
        return False
    extras = {item["name"]: item.get("value") for item in environment if item["name"] not in expected}
    if config is None:
        return not extras
    return (extras.get("AWS_ROLE_ARN") == config["worker_role_arn"] and
            extras.get("AWS_WEB_IDENTITY_TOKEN_FILE") == "/var/run/secrets/eks.amazonaws.com/serviceaccount/token" and
            all(key in ("AWS_ROLE_ARN", "AWS_WEB_IDENTITY_TOKEN_FILE", "AWS_REGION", "AWS_DEFAULT_REGION",
                        "AWS_STS_REGIONAL_ENDPOINTS") for key in extras) and
            all(extras.get(key, config["aws_region"]) == config["aws_region"]
                for key in ("AWS_REGION", "AWS_DEFAULT_REGION")) and
            extras.get("AWS_STS_REGIONAL_ENDPOINTS", "regional") == "regional")


def _checked_job(config, name, template, observed):
    try:
        metadata, spec = observed["metadata"], observed["spec"]
        pod = spec["template"]["spec"]
        selected = template["spec"]["template"]["spec"]
        if (metadata["name"] != name or metadata["namespace"] != config["namespace"] or
                not UID.fullmatch(metadata["uid"]) or
                any(metadata.get("labels", {}).get(key) != value for key, value in template["metadata"]["labels"].items()) or
                metadata.get("annotations", {}).get("adp-product-job-sha256") != template["metadata"]["annotations"]["adp-product-job-sha256"] or
                spec["backoffLimit"] != 0 or pod["restartPolicy"] != "Never" or
                pod.get("initContainers") or pod.get("ephemeralContainers") or
                pod["serviceAccountName"] != config["service_account"] or
                pod.get("securityContext") != selected["securityContext"] or
                len(pod["containers"]) != 1 or
                not _container_match(selected["containers"][0], pod["containers"][0]) or
                any(mount not in pod["containers"][0]["volumeMounts"] for mount in selected["containers"][0]["volumeMounts"]) or
                not _volumes_match(selected["volumes"], pod["volumes"]) or
                any(spec["template"]["metadata"].get("labels", {}).get(key) != value
                    for key, value in template["metadata"]["labels"].items()) or
                spec["template"]["metadata"].get("annotations", {}).get("adp-product-job-sha256") !=
                template["metadata"]["annotations"]["adp-product-job-sha256"]):
            raise ValueError("admitted worker Job differs from selected assignment")
        return metadata["uid"]
    except (KeyError, TypeError, ValueError) as error:
        raise ValueError("admitted worker Job differs from selected assignment") from error


def _persist_intent(config, job, name, created_at, secret_uid, secret_revision,
                    template, store, campaign_id, window, parent, read_only=False):
    import checkpoint_store

    if (type(window) is not int or not 0 <= window < 12 or
            not isinstance(parent, str) or not re.fullmatch(r"[0-9a-f]{64}", parent) or
            store.verify_chain(campaign_id, config["source_revision"], window - 1) != parent):
        raise ValueError("selected worker admission predecessor is unavailable")
    intent = {"campaign_id": campaign_id, "source_revision": config["source_revision"],
              "window": window, "parent_sha256": parent, "job_name": name,
              "product_job_sha256": hashlib.sha256(job["job_id"].encode()).hexdigest(),
              "product_created_at": created_at.isoformat(),
              "secret_uid": secret_uid, "secret_revision": secret_revision,
              "template_sha256": hashlib.sha256(json.dumps(template, sort_keys=True, separators=(",", ":")).encode()).hexdigest()}
    raw = json.dumps(intent, sort_keys=True, separators=(",", ":")).encode()
    stage = f"workload-intent-{window:02}-{name}"
    try:
        existing = store._read(campaign_id, config["source_revision"], stage)
    except checkpoint_store.MissingSnapshot:
        existing = None
    if existing is not None:
        if existing != raw:
            raise ValueError("durable worker admission intent differs")
        return
    if read_only:
        raise ValueError("durable worker admission intent is missing")
    try:
        store.client.put_object(Bucket=store.config["bucket"],
                                Key=store._key(campaign_id, config["source_revision"], stage),
                                ExpectedBucketOwner=store.config["bucket_owner"], Body=raw,
                                IfNoneMatch="*", ServerSideEncryption="aws:kms",
                                SSEKMSKeyId=store.config["kms_key_id"])
    except Exception:
        if store._read(campaign_id, config["source_revision"], stage) != raw:
            raise ValueError("worker admission intent publication is unavailable") from None
    if store._read(campaign_id, config["source_revision"], stage) != raw:
        raise ValueError("worker admission intent lacks attributable readback")


def admit(config, store, campaign_id, window, parent, api=kubernetes, product=native_source.gateway_read,
          allow_create=True):
    import workload_cleanup

    job, name = _selection(config)
    if allow_create:
        workload_cleanup.require_active(store, campaign_id, config["source_revision"], window, name)
    observed, digest = product(job["url"], job["authorization"], job["allowed_hosts"])
    if (not isinstance(observed, dict) or observed.get("job_id") != job["job_id"] or
            any(observed.get(field) != job[field] for field in ("tenant_id", "product_id", "project_id")) or
            observed.get("cell_id") != config["cell_id"] or
            observed.get("state") not in ("pending", "running", "succeeded") or
            not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest)):
        raise ValueError("admitted Product job is missing or differs")
    created_at = _instant(observed.get("created_at"))
    secret_uid, secret_revision = _secret(config, job, api)
    template = _template(config, name, job)
    _persist_intent(config, job, name, created_at, secret_uid, secret_revision,
                    template, store, campaign_id, window, parent, read_only=not allow_create)
    assigned = api(config, "get", "job", name)
    creation = None
    if allow_create and assigned is None and observed["state"] == "pending":
        creation = workload_cleanup.reserve_creation(config, store, campaign_id, window)
        workload_cleanup.check_creation_open(config, store, campaign_id, creation)
        try:
            api(config, "create", "job", name, template)
        except ValueError:
            pass
        assigned = api(config, "get", "job", name)
    job_uid = _checked_job(config, name, template, assigned)
    if allow_create and creation is None:
        workload_cleanup.resume_creation(config, store, campaign_id, job_uid)
    workload_cleanup.remember_assignment(config, store, campaign_id, window, parent, job_uid,
                                          read_only=not allow_create)
    if creation is not None:
        workload_cleanup.settle_creation(config, store, campaign_id, creation, job_uid)
    confirmation, confirmed_digest = product(job["url"], job["authorization"], job["allowed_hosts"])
    if (not isinstance(confirmation, dict) or
            any(confirmation.get(field) != observed.get(field) for field in
                ("job_id", "tenant_id", "product_id", "project_id", "cell_id", "created_at")) or
            confirmation.get("state") not in ("pending", "running", "succeeded") or
            not isinstance(confirmed_digest, str) or not re.fullmatch(r"[0-9a-f]{64}", confirmed_digest) or
            _secret(config, job, api) != (secret_uid, secret_revision)):
        raise ValueError("Product assignment changed during worker admission")
    return {"scope": "admitted-collector-workload", "source_revision": config["source_revision"],
            "product_job_sha256": hashlib.sha256(job["job_id"].encode()).hexdigest(),
            "product_read_sha256": digest, "product_created_at": created_at.isoformat(),
            "namespace": config["namespace"], "job_name": name,
            "job_uid": job_uid, "secret_uid": secret_uid, "secret_revision": secret_revision,
            "image": config["image"]}


def observe_pod(config, assignment, api=kubernetes, product=native_source.gateway_read):
    job, name = _selection(config)
    if (not isinstance(assignment, dict) or assignment.get("scope") != "admitted-collector-workload" or
            assignment.get("source_revision") != config["source_revision"] or
            assignment.get("namespace") != config["namespace"] or assignment.get("job_name") != name or
            assignment.get("image") != config["image"] or
            assignment.get("product_job_sha256") != hashlib.sha256(job["job_id"].encode()).hexdigest() or
            (assignment.get("secret_uid"), assignment.get("secret_revision")) != _secret(config, job, api)):
        raise ValueError("worker assignment differs from admitted Product job")
    if _checked_job(config, name, _template(config, name, job), api(config, "get", "job", name)) != assignment["job_uid"]:
        raise ValueError("admitted worker Job UID changed")
    observed, digest = product(job["url"], job["authorization"], job["allowed_hosts"])
    if (not isinstance(observed, dict) or observed.get("job_id") != job["job_id"] or
            any(observed.get(field) != job[field] for field in ("tenant_id", "product_id", "project_id")) or
            observed.get("state") not in ("running", "succeeded") or
            _instant(observed.get("created_at")) != _instant(assignment.get("product_created_at")) or
            not isinstance(observed.get("attempt_id"), str) or not observed["attempt_id"] or
            not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest)):
        raise ValueError("worker attempt is not admitted by Product")
    attempt_started = _instant(observed.get("attempt_started_at"))
    completed = _instant(observed["completed_at"]) if observed["state"] == "succeeded" else None
    if completed is not None and completed < attempt_started:
        raise ValueError("worker attempt completion precedes admission")
    listing = api(config, "get", "pods", name)
    pods = listing.get("items") if isinstance(listing, dict) else None
    if not isinstance(pods, list) or len(pods) != 1:
        raise ValueError("admitted worker Pod is missing or ambiguous")
    pod = pods[0]
    try:
        metadata, status, pod_spec = pod["metadata"], pod["status"], pod["spec"]
        selected = _template(config, name, job)["spec"]["template"]["spec"]
        owners = metadata["ownerReferences"]
        containers = status["containerStatuses"]
        if (metadata["namespace"] != config["namespace"] or not UID.fullmatch(metadata["uid"]) or
                not isinstance(owners, list) or len(owners) != 1 or not isinstance(owners[0], dict) or
                any(owners[0].get(field) != value for field, value in
                    {"apiVersion": "batch/v1", "kind": "Job", "name": name,
                     "uid": assignment["job_uid"], "controller": True}.items()) or
                metadata["labels"].get("adp-product-job") != hashlib.sha256(job["job_id"].encode()).hexdigest()[:63] or
                metadata.get("annotations", {}).get("adp-product-job-sha256") != assignment["product_job_sha256"] or
                pod_spec["serviceAccountName"] != config["service_account"] or
                pod_spec["restartPolicy"] != "Never" or
                pod_spec.get("initContainers") or pod_spec.get("ephemeralContainers") or
                pod_spec.get("securityContext") != selected["securityContext"] or
                len(pod_spec["containers"]) != 1 or
                not _container_match(selected["containers"][0], pod_spec["containers"][0], config=config) or
                any(mount not in pod_spec["containers"][0]["volumeMounts"] for mount in selected["containers"][0]["volumeMounts"]) or
                {"name": "aws-iam-token", "mountPath": "/var/run/secrets/eks.amazonaws.com/serviceaccount",
                 "readOnly": True} not in pod_spec["containers"][0]["volumeMounts"] or
                not _volumes_match(selected["volumes"], pod_spec["volumes"], pod=True) or
                len(containers) != 1 or containers[0]["name"] != "worker" or
                not isinstance(containers[0].get("imageID"), str) or
                not containers[0]["imageID"].endswith("@" + config["image"].split("@")[-1]) or
                not containers[0].get("containerID") or
                _instant(status["startTime"]) > attempt_started):
            raise ValueError("Pod container differs from admitted worker Job")
        return {"scope": "independent-collector-pod-readback", "source_revision": config["source_revision"],
                "attempt_id_sha256": hashlib.sha256(observed["attempt_id"].encode()).hexdigest(),
                "attempt_started_at": attempt_started.isoformat(),
                "attempt_completed_at": completed.isoformat() if completed is not None else None,
                "product_read_sha256": digest,
                "job_uid": assignment["job_uid"], "pod_uid": metadata["uid"],
                "pod_name": metadata["name"], "container_id_sha256": hashlib.sha256(
                    containers[0]["containerID"].encode()).hexdigest(), "image": config["image"],
                "resource_limits": {"vcpu": _quantity(pod_spec["containers"][0]["resources"]["limits"]["cpu"],
                                                    {"n": 1e-9, "u": 1e-6, "m": 1e-3}),
                                    "memory_mib": _quantity(
                                        pod_spec["containers"][0]["resources"]["limits"]["memory"],
                                        {"Ki": 1024, "Mi": 1048576, "Gi": 1073741824}) / 1048576},
                "started_at": _instant(status["startTime"]).isoformat()}
    except (KeyError, TypeError, ValueError) as error:
        raise ValueError("Pod container differs from admitted worker Job") from error


def observe_termination(config, assignment, api=kubernetes, product=native_source.gateway_read):
    before = observe_pod(config, assignment, api, product)
    if before["attempt_completed_at"] is None:
        raise ValueError("selected worker Product attempt has not completed")
    listing = api(config, "get", "pods", assignment["job_name"])
    pods = listing.get("items") if isinstance(listing, dict) else None
    if not isinstance(pods, list) or len(pods) != 1:
        raise ValueError("selected worker Pod termination is missing or ambiguous")
    try:
        pod = pods[0]
        status = pod["status"]
        container = status["containerStatuses"][0]
        termination = container["state"]["terminated"]
        started = _instant(termination["startedAt"])
        finished, finished_upper = termination_finish_interval(termination["finishedAt"])
        if (pod["metadata"]["uid"] != before["pod_uid"] or
                pod["metadata"]["name"] != before["pod_name"] or
                status["phase"] != "Succeeded" or len(status["containerStatuses"]) != 1 or
                container["name"] != "worker" or
                hashlib.sha256(container["containerID"].encode()).hexdigest() !=
                before["container_id_sha256"] or
                type(container["restartCount"]) is not int or container["restartCount"] != 0 or
                type(termination["exitCode"]) is not int or termination["exitCode"] != 0 or
                started > _instant(before["attempt_started_at"]) or
                started < _instant(before["started_at"]) or
                finished < started or
                termination_precedes_completion(finished, finished_upper,
                                                _instant(before["attempt_completed_at"]))):
            raise ValueError("selected worker Pod did not complete the Product attempt")
    except (IndexError, KeyError, TypeError, ValueError) as error:
        raise ValueError("selected worker Pod termination is invalid") from error
    after = observe_pod(config, assignment, api, product)
    stable = ("source_revision", "job_uid", "pod_uid", "pod_name", "container_id_sha256", "image",
              "attempt_id_sha256", "attempt_started_at", "attempt_completed_at", "resource_limits")
    if any(before[key] != after[key] for key in stable):
        raise ValueError("selected worker Pod or Product attempt changed during termination readback")
    return {"scope": "independent-worker-pod-termination", "source_revision": before["source_revision"],
            "job_uid": before["job_uid"], "pod_uid": before["pod_uid"],
            "container_id_sha256": before["container_id_sha256"], "image": before["image"],
            "attempt_id_sha256": before["attempt_id_sha256"],
            "attempt_started_at": before["attempt_started_at"],
            "attempt_completed_at": before["attempt_completed_at"],
            "pod_name": before["pod_name"], "container_started_at": started.isoformat(),
            "terminated_before": finished_upper.isoformat(),
            "terminated_at": finished.isoformat(), "resource_limits": before["resource_limits"]}


def _quantity(value, suffixes):
    from decimal import Decimal, InvalidOperation

    if not isinstance(value, str):
        raise ValueError("independent worker resource sample is invalid")
    for suffix, scale in suffixes.items():
        if value.endswith(suffix):
            value = value[:-len(suffix)]
            break
    else:
        scale = 1
    try:
        number = Decimal(value) * Decimal(scale)
        if number.is_finite() and 0 <= number < 10 ** 15:
            return float(number)
    except InvalidOperation:
        pass
    raise ValueError("independent worker resource sample is invalid")


def sample(config, assignment, api=kubernetes, product=native_source.gateway_read):
    before = observe_pod(config, assignment, api, product)
    metrics = api(config, "get", "metrics", before["pod_name"])
    if metrics is None:
        raise MetricsNotReady("selected worker metrics are not yet available")
    after = observe_pod(config, assignment, api, product)
    stable = ("source_revision", "job_uid", "pod_uid", "pod_name", "container_id_sha256",
              "image", "attempt_id_sha256", "attempt_started_at", "resource_limits")
    if any(before[key] != after[key] for key in stable):
        raise ValueError("worker or Product attempt changed during resource sample")
    try:
        timestamp = _instant(metrics["timestamp"])
        seconds = int(metrics["window"].removesuffix("s"))
        containers = metrics["containers"]
        if (metrics["metadata"]["name"] != before["pod_name"] or
                metrics["metadata"]["namespace"] != config["namespace"] or
                not re.fullmatch(r"[1-9][0-9]{0,2}s", metrics["window"]) or
                seconds > 120 or len(containers) != 1 or containers[0]["name"] != "worker" or
                timestamp <= _instant(before["attempt_started_at"]) or
                (after["attempt_completed_at"] is not None and timestamp > _instant(after["attempt_completed_at"]))):
            raise ValueError("worker resource sample is outside native attempt")
        if (timestamp - _instant(before["attempt_started_at"])).total_seconds() < seconds:
            if after["attempt_completed_at"] is not None:
                raise ValueError("worker resource sample is outside native attempt")
            raise MetricsNotReady("worker resource sample interval is not yet ready")
        cpu = _quantity(containers[0]["usage"]["cpu"], {"n": 1e-9, "u": 1e-6, "m": 1e-3})
        memory = _quantity(containers[0]["usage"]["memory"],
                           {"Ki": 1024, "Mi": 1048576, "Gi": 1073741824}) / 1048576
    except MetricsNotReady:
        raise
    except (KeyError, TypeError, ValueError, OverflowError) as error:
        raise ValueError("worker resource sample is missing or invalid") from error
    return {"scope": "independent-kubernetes-pod-metrics-sample", "source_revision": config["source_revision"],
            "job_uid": before["job_uid"], "pod_uid": before["pod_uid"],
            "container_id_sha256": before["container_id_sha256"],
            "attempt_id_sha256": before["attempt_id_sha256"],
            "attempt_started_at": before["attempt_started_at"], "image": before["image"],
            "sampled_at": timestamp.isoformat(), "window_seconds": seconds,
            "vcpu": cpu, "memory_mib": memory, "resource_limits": before["resource_limits"]}


def persist_sample(config, assignment, store, campaign_id, window, index, parent,
                   api=kubernetes, product=native_source.gateway_read, read_only=False):
    import checkpoint_store

    if (type(window) is not int or not 0 <= window < 12 or type(index) is not int or not 0 <= index < 240 or
            not isinstance(parent, str) or not re.fullmatch(r"[0-9a-f]{64}", parent) or
            not isinstance(assignment, dict) or assignment.get("source_revision") != config.get("source_revision")):
        raise ValueError("bounded durable workload observation required")
    job, name = _selection(config)
    if (assignment.get("job_name") != name or assignment.get("namespace") != config["namespace"] or
            assignment.get("product_job_sha256") != hashlib.sha256(job["job_id"].encode()).hexdigest() or
            assignment.get("image") != config["image"] or
            not isinstance(assignment.get("job_uid"), str) or not UID.fullmatch(assignment["job_uid"])):
        raise ValueError("durable worker assignment differs from selected job")
    revision = config["source_revision"]
    identity_fields = ("scope", "source_revision", "product_job_sha256", "product_created_at",
                       "namespace", "job_name", "job_uid", "secret_uid", "secret_revision", "image")
    selection = hashlib.sha256(json.dumps({key: assignment.get(key) for key in identity_fields},
                                          sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    stage = f"workload-sample-{window:02}-{index:03}"
    pinned = {"campaign_id": campaign_id, "source_revision": revision, "window": window,
              "index": index, "parent_sha256": parent, "assignment_sha256": selection}
    limits = _template(config, name, job)["spec"]["template"]["spec"]["containers"][0]["resources"]["limits"]
    expected_limits = {"vcpu": _quantity(limits["cpu"], {"n": 1e-9, "u": 1e-6, "m": 1e-3}),
                       "memory_mib": _quantity(limits["memory"],
                                               {"Ki": 1024, "Mi": 1048576, "Gi": 1073741824}) / 1048576}

    def read():
        try:
            raw = store._read(campaign_id, revision, stage)
        except checkpoint_store.MissingSnapshot:
            return None
        try:
            receipt = json.loads(raw)
            measured = receipt["sample"]
            if (json.dumps(receipt, sort_keys=True, separators=(",", ":")).encode() != raw or
                    set(receipt) != {*pinned, "sample"} or
                    any(receipt.get(key) != value for key, value in pinned.items()) or
                    not isinstance(measured, dict) or
                    measured.get("scope") != "independent-kubernetes-pod-metrics-sample" or
                    measured.get("source_revision") != revision or
                    measured.get("job_uid") != assignment.get("job_uid") or
                    measured.get("image") != assignment.get("image") or
                    measured.get("resource_limits") != expected_limits or
                    not isinstance(measured.get("attempt_id_sha256"), str) or
                    not re.fullmatch(r"[0-9a-f]{64}", measured["attempt_id_sha256"]) or
                    _instant(measured.get("attempt_started_at")) < _instant(assignment.get("product_created_at")) or
                    _instant(measured.get("sampled_at")) <= _instant(measured["attempt_started_at"]) or
                    not isinstance(measured.get("pod_uid"), str) or not UID.fullmatch(measured["pod_uid"]) or
                    not isinstance(measured.get("container_id_sha256"), str) or
                    not re.fullmatch(r"[0-9a-f]{64}", measured["container_id_sha256"]) or
                    type(measured.get("window_seconds")) is not int or not 1 <= measured["window_seconds"] <= 120 or
                    not all(type(measured.get(key)) in (int, float) and 0 <= measured[key] < 10 ** 9
                            for key in ("vcpu", "memory_mib")) or
                    _instant(measured.get("sampled_at")) <= _instant(assignment.get("product_created_at"))):
                raise ValueError("durable worker resource sample differs from assignment")
            return receipt
        except (KeyError, TypeError, UnicodeError, ValueError) as error:
            raise ValueError("durable worker resource sample is invalid") from error

    if store.verify_chain(campaign_id, revision, window - 1) != parent:
        raise ValueError("worker resource sample predecessor changed")
    existing = read()
    if existing is not None:
        observed, digest = product(job["url"], job["authorization"], job["allowed_hosts"])
        measured = existing["sample"]
        if (not isinstance(observed, dict) or observed.get("job_id") != job["job_id"] or
                any(observed.get(key) != job[key] for key in ("tenant_id", "product_id", "project_id")) or
                observed.get("cell_id") != config["cell_id"] or
                observed.get("state") not in ("running", "succeeded") or
                not isinstance(observed.get("attempt_id"), str) or
                hashlib.sha256(observed["attempt_id"].encode()).hexdigest() != measured["attempt_id_sha256"] or
                not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest) or
                _instant(observed.get("created_at")) != _instant(assignment.get("product_created_at")) or
                _instant(observed.get("attempt_started_at")) != _instant(measured["attempt_started_at"])):
            raise ValueError("durable worker sample Product attempt differs")
        if (observed["state"] == "succeeded" and
                _instant(observed.get("completed_at")) < _instant(measured["sampled_at"])):
            raise ValueError("durable worker sample exceeds Product completion")
        return existing["sample"]
    if read_only:
        raise ValueError("selected durable worker resource sample is missing")
    measured = sample(config, assignment, api, product)
    receipt = {**pinned, "sample": measured}
    raw = json.dumps(receipt, sort_keys=True, separators=(",", ":")).encode()
    try:
        store.client.put_object(Bucket=store.config["bucket"],
                                Key=store._key(campaign_id, revision, stage),
                                ExpectedBucketOwner=store.config["bucket_owner"], Body=raw,
                                IfNoneMatch="*", ServerSideEncryption="aws:kms",
                                SSEKMSKeyId=store.config["kms_key_id"])
    except Exception:
        if read() is None:
            raise ValueError("worker resource sample publication is unavailable") from None
    saved = read()
    if saved is None or saved != receipt:
        raise ValueError("worker resource sample lacks attributable readback")
    return saved["sample"]
