"""Metadata-only compute identity sealed into an approved operation request."""

import json
import re

from fastapi import HTTPException


def validate_descriptor(value):
    fields = {
        "provider": r"nebius",
        "credential_id": r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}",
        "tenant_id": r"tenant-[a-zA-Z0-9]{8,64}",
        "project_id": r"project-[a-zA-Z0-9]{8,64}",
    }
    if (
        not isinstance(value, dict)
        or set(value) != set(fields)
        or any(
            not isinstance(value[key], str) or not re.fullmatch(pattern, value[key])
            for key, pattern in fields.items()
        )
    ):
        raise HTTPException(403, "approved compute connection is invalid")
    return dict(value)


def from_operation(operation):
    encoded = operation.parameters.get("registered_compute_connection")
    if encoded is None:
        return None
    try:
        descriptor = validate_descriptor(json.loads(encoded))
        if (
            operation.parameters.get("registered_execution_mode") != "issue-agent"
            or json.dumps(descriptor, sort_keys=True, separators=(",", ":")) != encoded
        ):
            raise ValueError("noncanonical compute identity")
        return descriptor
    except (TypeError, ValueError):
        raise HTTPException(403, "approved compute connection is invalid") from None


async def require_current_consent(request, db, operation):
    descriptor = from_operation(operation)
    if descriptor is not None:
        from app.services.issue_admission import candidate

        await candidate(request, db, compute_connection=descriptor)
