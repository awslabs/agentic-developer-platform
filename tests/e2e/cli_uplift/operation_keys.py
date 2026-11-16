"""Stable retry identity for one action in one run-owned Project."""

from hashlib import sha256
import json


def project_operation_key(run_id, project_id, action):
    if not all(
        isinstance(value, str) and value for value in (run_id, project_id, action)
    ):
        raise ValueError(
            "A retry key requires its workflow, Project and original action"
        )
    return (
        "product_"
        + sha256(
            json.dumps([run_id, project_id, action], separators=(",", ":")).encode()
        ).hexdigest()
    )
