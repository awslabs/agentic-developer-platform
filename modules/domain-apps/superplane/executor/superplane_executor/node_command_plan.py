"""Closed opt-in native bootstrap transport, bound by the original approval."""

import hashlib
import json
import re

from harness_jobs.identity import MAX_PARAMETER_VALUE_LENGTH, OperationRefused

PARAMETER = "controller_node_bootstrap"
KINDS = {"run-node-bootstrap": "node-bootstrap", "run-node-probe": "node-api-dns-tls"}
DOCUMENTS = {
    "node-bootstrap": (
        "SuperplaneNativeBootstrapV1",
        "713251aa8f03460574adb4b714ffad49257647ba9f8f4a5a64d20c7ace2103c5",
        "bootstrap",
        360,
    ),
    "node-api-dns-tls": (
        "SuperplaneNodeProbeV1",
        "f2ac395dc4b1d64cf3b4b52a829a4f68dc1f6c58909028d1e08e1e62ad8cd3fe",
        "probe",
        120,
    ),
    "hybrid-bootstrap": (
        "SuperplaneHybridBootstrapV2",
        "36a0e401175a04a25458adba47c9c58bf7d3359b00e1859ce38465406704136e",
        "hybrid-bootstrap",
        360,
    ),
}


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)


def digest(value):
    return hashlib.sha256(canonical(value).encode()).hexdigest()


def validate(value):
    from .node_runner import HYBRID_NODEADM_COMMIT, validate_runtime_manifest

    if (
        not isinstance(value, dict)
        or set(value)
        not in (
            {
                "version",
                "runtime_manifest",
                "bootstrap_wrapper_sha256",
                "probe_wrapper_sha256",
            },
            {
                "version",
                "runtime_manifest",
                "bootstrap_wrapper_sha256",
                "probe_wrapper_sha256",
                "hybrid",
            },
        )
        or type(value["version"]) is not int
        or value["version"] != 1
        or len(canonical(value)) > MAX_PARAMETER_VALUE_LENGTH
    ):
        raise ValueError("closed native bootstrap descriptor required")
    validate_runtime_manifest(value["runtime_manifest"])
    for field in ("bootstrap_wrapper_sha256", "probe_wrapper_sha256"):
        if not isinstance(value[field], str) or not re.fullmatch(
            r"[a-f0-9]{64}", value[field]
        ):
            raise ValueError("native wrapper provenance required")
    if "hybrid" in value:
        hybrid = value["hybrid"]
        if (
            not isinstance(hybrid, dict)
            or set(hybrid)
            not in (
                {"role_arn", "role_id", "trust_sha256"},
                {
                    "role_arn",
                    "role_id",
                    "trust_sha256",
                    "wrapper_sha256",
                    "secret_key_arn",
                },
                {
                    "role_arn",
                    "role_id",
                    "trust_sha256",
                    "wrapper_sha256",
                    "secret_key_arn",
                    "nodeadm_commit",
                    "nodeadm_sha256",
                },
            )
            or not isinstance(hybrid["role_arn"], str)
            or not re.fullmatch(
                r"arn:aws:iam::[0-9]{12}:role/[A-Za-z0-9+=,.@_-]{1,64}",
                hybrid["role_arn"],
            )
            or not isinstance(hybrid["role_id"], str)
            or not re.fullmatch(r"AROA[A-Z0-9]{16}", hybrid["role_id"])
            or not isinstance(hybrid["trust_sha256"], str)
            or not re.fullmatch(r"[a-f0-9]{64}", hybrid["trust_sha256"])
        ):
            raise ValueError("approved hybrid activation role binding required")
        if "wrapper_sha256" in hybrid and (
            not isinstance(hybrid["wrapper_sha256"], str)
            or not re.fullmatch(r"[a-f0-9]{64}", hybrid["wrapper_sha256"])
            or not isinstance(hybrid["secret_key_arn"], str)
            or not re.fullmatch(
                r"arn:aws:kms:[a-z]{2}(?:-gov)?-[a-z]+-[0-9]:[0-9]{12}:key/[a-f0-9-]{36}",
                hybrid["secret_key_arn"],
            )
        ):
            raise ValueError("approved hybrid secret and wrapper provenance required")
        if "nodeadm_commit" in hybrid and (
            hybrid["nodeadm_commit"] != HYBRID_NODEADM_COMMIT
            or not isinstance(hybrid["nodeadm_sha256"], str)
            or not re.fullmatch(r"[a-f0-9]{64}", hybrid["nodeadm_sha256"])
            or hybrid["nodeadm_sha256"] == "0" * 64
        ):
            raise ValueError("approved hybrid binary provenance required")
    return value


def read(parameters, data, target):
    if PARAMETER not in parameters:
        return None
    try:
        from .workspace import Workspace

        Workspace.require_dedicated_node_authority(target)
        if data["version"] != 4 or "controller_network_cluster" not in parameters:
            raise ValueError("native bootstrap requires approved regional network")
        raw = parameters[PARAMETER]
        value = validate(json.loads(raw))
        if raw != canonical(value):
            raise ValueError("noncanonical native bootstrap descriptor")
        return value
    except (KeyError, TypeError, ValueError):
        raise OperationRefused("approved native bootstrap descriptor invalid") from None


def actions(action, enabled, *, cleanup=False):
    if action == "teardown":
        return ["delete_cluster"]
    if enabled:
        sequence = [
            "launch",
            "run-node-bootstrap",
            "status",
            "run-node-probe",
            "deploy",
            "status",
        ]
    else:
        sequence = ["launch", "status", "deploy", "status"]
    return sequence + (["delete_cluster"] if cleanup else [])


def reference(operation_id, org_id, workspace_id, allocation_id, instance_id, purpose):
    return "superplane-node-command:" + digest(
        [org_id, workspace_id, allocation_id, operation_id, instance_id, purpose]
    )
