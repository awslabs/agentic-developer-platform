"""Bind an externally retained request volume without owning its deletion."""

import re

from .config import require


def validate(env):
    selected = env.get("skypilot_request_state")
    if selected is None:
        return
    require(
        isinstance(selected, dict) and set(selected) == {"claim", "uid"},
        "Request state requires an exact claim and UID",
    )
    require(
        isinstance(selected["claim"], str)
        and re.fullmatch(r"[a-z0-9](?:[a-z0-9.-]{0,251}[a-z0-9])?", selected["claim"]),
        "Invalid request-state claim name",
    )
    require(
        isinstance(selected["uid"], str)
        and re.fullmatch(
            r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", selected["uid"]
        ),
        "Invalid request-state claim UID",
    )


def preflight(installer):
    selected = installer.env["skypilot_request_state"]
    namespace = installer.env["skypilot_namespace"]
    claim = installer.json(
        installer.kube(
            "get",
            "persistentvolumeclaim",
            selected["claim"],
            "-n",
            namespace,
            "-o",
            "json",
        )
    )
    metadata, spec = claim.get("metadata", {}), claim.get("spec", {})
    require(
        metadata.get("name") == selected["claim"]
        and metadata.get("namespace") == namespace
        and metadata.get("uid") == selected["uid"]
        and not metadata.get("deletionTimestamp"),
        "Request-state claim identity changed",
    )
    require(
        claim.get("status", {}).get("phase") == "Bound"
        and spec.get("volumeName")
        and spec.get("volumeMode", "Filesystem") == "Filesystem"
        and spec.get("accessModes") in (["ReadWriteOnce"], ["ReadWriteOncePod"]),
        "Request state needs a bound single-writer filesystem claim",
    )
    return {
        "claim": selected["claim"],
        "uid": selected["uid"],
        "volume": spec["volumeName"],
        "retention": "external-owner",
    }
