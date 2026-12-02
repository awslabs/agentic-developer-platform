"""Exercise repository callbacks through the existing protected deployment identity."""

import hashlib
import json
from pathlib import Path
import re
import subprocess
import tempfile

from tests.e2e.product_onboarding.product_v02_record import private_json
from tests.e2e.product_onboarding.product_v10_rollback import (
    ReleaseRollback, cluster_description, deployment_session, execution_identity, observe_runtime,
)

PROBE = Path(__file__).with_name("product_v08_callback_probe.py")
EXPECTED = [
    ("late_callback", 409, "operation_resolved"),
    ("duplicate_callback", 409, "operation_resolved"),
    ("wrong_scope", 409, "callback_scope_mismatch"),
    ("expired_token", 403, "callback_audience_denied"),
    ("fresh_token_control", 409, "operation_resolved"),
]


class CallbackControlError(RuntimeError):
    """A deliberately restricted diagnostic from the in-pod HTTP probe."""


def check_result(value, operation_id):
    if (not isinstance(value, dict) or value.get("operation_id") != operation_id
            or value.get("semantics") != "terminal_repository_rejection"
            or value.get("state_unchanged") is not True
            or not re.fullmatch(r"[a-f0-9]{64}", value.get("before_sha256", ""))
            or value.get("before_sha256") != value.get("after_sha256")
            or value.get("observations") != [{"case": name, "status": status, "code": code} for name, status, code in EXPECTED]):
        raise AssertionError("Repository callback evidence is incomplete or changed state")
    return value


def protected_probe(environment, candidate, intent, *, proof_url, session_factory=deployment_session,
                    observe=observe_runtime, execute=subprocess.run):
    from src.orchestration.deployment_runtime_reader import eks_token

    execution = execution_identity(environment)
    if execution["run_id"] != intent["run_id"]:
        raise ValueError("Callback intent belongs to another Actions execution")
    session = session_factory(environment)
    runtime = observe(session, candidate, True, proof_url)
    description, namespace = cluster_description(session, candidate)
    commands = []
    with tempfile.TemporaryDirectory(prefix="product-callback-kube-") as directory:
        kubeconfig = Path(directory) / "config.json"
        private_json(kubeconfig, {
            "apiVersion": "v1", "kind": "Config", "current-context": "callback",
            "clusters": [{"name": "callback", "cluster": {
                "server": description["endpoint"], "certificate-authority-data": description["certificateAuthority"]["data"]}}],
            "users": [{"name": "callback", "user": {"token": eks_token(session, description["name"])}}],
            "contexts": [{"name": "callback", "context": {"cluster": "callback", "user": "callback"}}],
        })

        def run(arguments, payload=None):
            result = execute(["kubectl", "--kubeconfig", str(kubeconfig), "-n", namespace, *arguments],
                             input=payload, capture_output=True, text=True, timeout=180, check=False)
            commands.append({"arguments": arguments, "returncode": result.returncode,
                             "stdout_sha256": hashlib.sha256(result.stdout.encode()).hexdigest(),
                             "stderr_sha256": hashlib.sha256(result.stderr.encode()).hexdigest()})
            if result.returncode and len(result.stdout) <= 16384:
                try:
                    failure = json.loads(result.stdout.strip().splitlines()[-1])
                except (ValueError, IndexError):
                    failure = {}
                if (isinstance(failure, dict) and failure.get("error") == "callback_control_failed"
                        and failure.get("control") in {item[0] for item in EXPECTED}
                        and type(failure.get("status")) is int and 100 <= failure["status"] <= 599
                        and (failure.get("code") is None or re.fullmatch(r"[a-z_]{1,64}", str(failure["code"])))):
                    raise CallbackControlError(
                        f"Callback {failure['control']} returned HTTP {failure['status']} ({failure.get('code') or 'no error code'})"
                    )
            if result.returncode or len(result.stdout) > 1024 * 1024:
                raise RuntimeError("Protected repository callback probe failed")
            return result.stdout

        listing = json.loads(run(["get", "pods", "-l", "app=bedrockgateway", "-o", "json"]))
        pods = [pod for pod in listing.get("items", []) if pod.get("metadata", {}).get("uid") in runtime["pod_uids"]]
        if listing.get("metadata", {}).get("continue") or not pods:
            raise ValueError("No serving pod matches the signed callback release")
        pod = sorted(pods, key=lambda item: item["metadata"]["name"])[0]
        name, uid = pod["metadata"]["name"], pod["metadata"]["uid"]
        if not re.fullmatch(r"[a-z0-9][a-z0-9.-]{0,252}", name) or pod["metadata"].get("deletionTimestamp"):
            raise ValueError("Callback pod is not a stable serving target")
        # The reviewed probe and exact owned identifiers go over stdin. The
        # process uses the deployed producer and real loopback HTTP endpoint.
        payload = "import io, sys\nsys.stdin = io.StringIO(" + repr(json.dumps(intent)) + ")\n" + PROBE.read_text()
        output = run(["exec", "-i", name, "-c", "bedrockgateway", "--", "python", "-"], payload)
        value = check_result(json.loads(output.strip().splitlines()[-1]), intent["operation_id"])
        current = json.loads(run(["get", "pod", name, "-o", "json"]))
        if current.get("metadata", {}).get("uid") != uid or current["metadata"].get("deletionTimestamp"):
            raise ValueError("Callback pod changed during verification")
    after = observe(session, candidate, True, proof_url)
    if uid not in after["pod_uids"]:
        raise ValueError("Callback pod left the selected release during verification")
    return {**value, "execution": execution, "runtime_before": runtime, "runtime_after": after,
            "pod_uid": uid, "commands": commands, "probe_sha256": hashlib.sha256(PROBE.read_bytes()).hexdigest()}


def repository_callbacks(provider, recovery, environment, directory, *, probe=protected_probe):
    journal = recovery.load()
    if (recovery.case != "repository_recovery" or not journal.get("operation_id")
            or not journal.get("native_id") or journal.get("cleanup_pending") is not True
            or journal["run_id"] != execution_identity(environment)["run_id"]):
        raise ValueError("Callback verification requires its own confirmed repository journal")
    lock, version = provider.state.read(provider.state.lock_key)
    if lock != provider.state.lease or version != provider.state.lock_version:
        raise ValueError("Callback fixture ownership changed")
    before_operation = recovery.resolve()
    before_provider = recovery.observe()
    if len(before_provider["repositories"]) != 1:
        raise AssertionError("Callback fixture has no single protected provider repository")
    reader = ReleaseRollback(provider, environment, directory, read_saved=lambda: None)
    candidate, reference = reader.read_candidate()
    intent = {key: journal[key] for key in (
        "tenant_id", "product_id", "project_id", "session_id", "actor_id", "operation_id", "run_id", "plan", "native_id")}
    try:
        result = probe(environment, candidate, intent, proof_url=provider.binding["internal_invoke_url"])
    except CallbackControlError as error:
        recovery.artifact("repository-callback-failure", {"operation_id": journal["operation_id"], "diagnostic": str(error)})
        raise
    check_result(result, journal["operation_id"])
    after_provider, after_operation = recovery.observe(), recovery.resolve()
    if (after_provider["repositories"] != before_provider["repositories"] or before_operation != after_operation):
        raise AssertionError("Rejected callbacks changed repository or operation readback")
    reference = recovery.artifact("repository-callbacks", {
        **result, "release_ref": reference, "provider_before": before_provider, "provider_after": after_provider,
    })
    return {**result, "provider_unchanged": True, "receipt_ref": reference}
