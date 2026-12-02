"""Independent evidence for the closed historical v4/plain-schema dispatch defect.

No request plaintext was retained. The approved historical TaskModel validated
EVERY v4 request (including mandatory tools), then persisted its exact canonical
manifest before claiming. Its adapter unconditionally selected the plain schema,
which rejects those tools BEFORE obtaining a provider service. The five hashes
below close that invariant over both callers and all relevant schema definitions.
A ValidationError alone, or an absent provider receipt, is never sufficient.
"""

import asyncio
import hashlib
import json
import re
import subprocess
from datetime import datetime, timedelta
from uuid import UUID

from src.agentauth.task_model_input import TASK_MODEL_INPUT_POLICY, TASK_MODEL_INPUT_REQUEST_SHAPE

HISTORICAL_SOURCES = {
    "task_model.py": "c71908614d13ba23a50505f98a497b93387408193bfbece9aa99dd4eddab11bb",
    "task_responses.py": "bd7041c4e592f9ba6da86de490890650e24a2e4842ccf25160cccc51e5105085",
    "task_model_input.py": "f3b7d8338a9dec5cf3a646035048e2fa276d6bc5a16fcd9efb4131ebbdd62d81",
    "task_responses_tools_contract.py": "a8136c49dc1c4f73db3dacf02b29a59c7304c95e28801f2581d75704afb0bcaa",
    "task_responses_contract.py": "0e07860c2777fb0350b9b926f549fd120029395e833c437890fde6e7429eda41",
}
DEFECT = "task-v4-plain-schema-before-send-v1"


def validate_binding(operation, grant):
    manifest = operation.get("model_input_transport") or {}
    binding = grant.get("model_binding") or {}
    harness = grant.get("harness") or {}
    if (
        binding.get("transport") != "openai_responses"
        or binding.get("request_shape_version") != TASK_MODEL_INPUT_REQUEST_SHAPE
        or binding.get("model_id") != operation.get("model_id")
        or harness.get("model_input_transport") != TASK_MODEL_INPUT_POLICY
        or not harness.get("tools")
        or set(manifest) != {"version", "byte_length", "content_sha256"}
        or type(manifest["version"]) is not int
        or manifest["version"] != 1
        or type(manifest["byte_length"]) is not int
        or not 0 < manifest["byte_length"] <= TASK_MODEL_INPUT_POLICY["max_request_bytes"]
        or not re.fullmatch(r"[a-f0-9]{64}", operation.get("request_digest", ""))
        or manifest["content_sha256"] != operation["request_digest"]
    ):
        raise ValueError("Historical v4 input/grant invariant does not apply")


def read_events(logs, group, operation, needle):
    UUID(needle)
    start = datetime.fromisoformat(operation["claimed_at"].replace("Z", "+00:00"))
    found, token = {}, None
    for _ in range(20):
        args = dict(
            logGroupName=group,
            startTime=int((start - timedelta(seconds=30)).timestamp() * 1000),
            endTime=int((start + timedelta(seconds=120)).timestamp() * 1000),
            filterPattern='"' + needle + '"',
            limit=100,
        )
        if token:
            args["nextToken"] = token
        page = logs.filter_log_events(**args)
        for event in page.get("events", []):
            found[event["eventId"]] = event
        following = page.get("nextToken")
        if not following or following == token:
            break
        token = following
    else:
        raise ValueError("Historical log pagination did not complete")
    return list(found.values())


def unpack(event):
    envelope = json.loads(event["message"])
    value = json.loads(envelope["log"])
    if envelope.get("log_processed", value) != value:
        raise ValueError("Historical structured log disagrees with raw log")
    return value, envelope["kubernetes"]


def verify_events(events, *, operation, account, region, namespace):
    matches = [(event, *unpack(event)) for event in events]
    failures = [(event, value, pod) for event, value, pod in matches if value.get("message") == "Task model operation interrupted"]
    if len(failures) != 1:
        raise ValueError("Exactly one correlated historical failure is required")
    event, failure, pod = failures[0]
    if (
        failure.get("task_id") != operation["task_id"]
        or failure.get("turn_id") != operation["turn_id"]
        or failure.get("exception_type") != "ValidationError"
        or failure.get("provider_may_have_started") is not True
        or failure.get("module") != "src.agentauth.task_model"
        or pod.get("namespace_name") != namespace
        or pod.get("container_name") != "bedrockgateway"
        or not pod.get("pod_id")
        or not pod.get("docker_id")
        or not re.fullmatch(
            re.escape(f"{account}.dkr.ecr.{region}.amazonaws.com/adp-gateway@sha256:") + r"[a-f0-9]{64}", pod.get("container_hash", "")
        )
    ):
        raise ValueError("Historical failure identity or cause differs")
    UUID(failure["request_id"])
    associated = [(e, v, p) for e, v, p in matches if v.get("request_id") == failure["request_id"]]
    starts = [(e, v, p) for e, v, p in associated if v.get("event") == "request_start"]
    ends = [(e, v, p) for e, v, p in associated if v.get("event") == "request_end"]
    if len(starts) != 1 or len(ends) != 1:
        raise ValueError("Complete historical HTTP correlation is required")
    for _, value, metadata in associated:
        if metadata != pod:
            raise ValueError("Historical request spans different containers")
    for _, value, _ in starts + ends:
        if value.get("path") != "/internal/v1/agent/task/model" or value.get("method") != "POST":
            raise ValueError("Historical request route differs")
    if not starts[0][0]["timestamp"] <= event["timestamp"] <= ends[0][0]["timestamp"] or ends[0][1].get("status_code") != 200:
        raise ValueError("Historical request did not complete in order")
    return {
        "defect": DEFECT,
        "request_id": failure["request_id"],
        "gateway": pod,
        "events": [
            {"id": e["eventId"], "stream": e["logStreamName"], "sha256": hashlib.sha256(e["message"].encode()).hexdigest()}
            for e, _, _ in sorted(associated, key=lambda x: x[0]["eventId"])
        ],
    }


class HistoricalV4Evidence:
    def __init__(self, *, aws, account, region, log_group, kubeconfig, namespace, source_pod):
        self.aws, self.account, self.region, self.group = aws, account, region, log_group
        self.base = ["kubectl", "--kubeconfig", kubeconfig, "--namespace", namespace]
        self.namespace, self.source_pod = namespace, source_pod

    def _kubectl(self, *args):
        response = subprocess.run([*self.base, *args], capture_output=True, timeout=45, check=True)
        if len(response.stdout) > 1048576:
            raise ValueError("Historical source read exceeds bound")
        return response.stdout.decode()

    def _read(self, operation, grant):
        validate_binding(operation, grant)
        if self.aws.client("sts").get_caller_identity()["Account"] != self.account:
            raise ValueError("AWS account differs from selected target")
        logs = self.aws.client("logs", region_name=self.region)
        initial = read_events(logs, self.group, operation, operation["turn_id"])
        failures = [unpack(e)[0] for e in initial if unpack(e)[0].get("message") == "Task model operation interrupted"]
        if len(failures) != 1:
            raise ValueError("Exactly one historical model failure is required")
        events = read_events(logs, self.group, operation, failures[0]["request_id"])
        proof = verify_events(events, operation=operation, account=self.account, region=self.region, namespace=self.namespace)
        # The original Pod may be removed by HPA. A Ready main Gateway Pod with
        # the identical immutable image verifies the source in that image.
        pod = json.loads(self._kubectl("get", "pod", self.source_pod, "-o", "json"))
        spec, status = pod["spec"], pod["status"]
        containers = [c for c in spec["containers"] if c["name"] == "bedrockgateway"]
        states = [c for c in status.get("containerStatuses", []) if c["name"] == "bedrockgateway"]
        if (
            len(containers) != 1
            or len(states) != 1
            or not states[0].get("ready")
            or states[0].get("imageID") != proof["gateway"]["container_hash"]
            or containers[0]["image"] != proof["gateway"]["container_hash"]
            or pod["metadata"].get("deletionTimestamp")
            or pod["metadata"].get("labels", {}).get("app") != "bedrockgateway"
            or not any(o.get("kind") == "ReplicaSet" and o.get("controller") for o in pod["metadata"].get("ownerReferences", []))
            or any("/app".startswith(m["mountPath"].rstrip("/")) or m["mountPath"].startswith("/app/") for m in containers[0].get("volumeMounts", []))
        ):
            raise ValueError("Ready historical Gateway source image is unavailable")
        output = self._kubectl(
            "exec", self.source_pod, "-c", "bedrockgateway", "--", "sha256sum", *["/app/src/agentauth/" + name for name in HISTORICAL_SOURCES]
        )
        sources = {line.split()[1].rsplit("/", 1)[-1]: line.split()[0] for line in output.splitlines()}
        if sources != HISTORICAL_SOURCES:
            raise ValueError("Historical source hashes differ from reviewed defect")
        after = json.loads(self._kubectl("get", "pod", self.source_pod, "-o", "json"))
        if pod["metadata"]["uid"] != after["metadata"]["uid"] or states != [
            c for c in after["status"].get("containerStatuses", []) if c["name"] == "bedrockgateway"
        ]:
            raise ValueError("Historical source container changed during verification")
        # Source-verifier Pod identity is not part of the immutable proof: HPA
        # may select a different Pod carrying the exact same approved image.
        return {**proof, "log_group": self.group, "sources": sources, "input_manifest": operation["model_input_transport"]}

    async def read(self, operation, grant):
        return await asyncio.to_thread(self._read, operation, grant)
