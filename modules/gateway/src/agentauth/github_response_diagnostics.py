"""Allowlisted response hints, never response bodies or credential authority.

Header semantics and exact resource-access messages are documented at
https://docs.github.com/rest/using-the-rest-api/troubleshooting-the-rest-api#resource-not-accessible
"""

from __future__ import annotations

import re
from typing import Literal

import httpx
from pydantic import BaseModel, ConfigDict, Field, field_validator

_REQUEST_ID = r"[A-F0-9]{4}(?::[A-F0-9]{1,8}){4}"
_PERMISSION = r"(?:contents|pull_requests|metadata|workflows|administration|checks|statuses|issues|actions)=(?:read|write)"
_MAX_PERMISSION_HEADER = 512
_MAX_MESSAGE_BODY = 16384


def _permissions(value: str) -> str | None:
    # GitHub uses commas for AND and semicolons for alternative permission
    # sets. Preserve that distinction, admitting only known repository names.
    # This describes an endpoint's requirements, not the token's permissions.
    if not value or len(value) > _MAX_PERMISSION_HEADER:
        return None
    alternatives = value.split(";")
    if len(alternatives) > 4:
        return None
    result = []
    for alternative in alternatives:
        entries = [entry.strip(" \t") for entry in alternative.split(",")]
        if not 1 <= len(entries) <= 8 or any(not re.fullmatch(_PERMISSION, entry) for entry in entries):
            return None
        if len({entry.split("=")[0] for entry in entries}) != len(entries):
            return None
        result.append(",".join(sorted(entries)))
    return ";".join(sorted(set(result)))


class GitHubResponseDiagnostic(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True, revalidate_instances="always")

    request_id: str | None = Field(default=None, max_length=40, exclude_if=lambda value: value is None)
    accepted_permissions: str | None = Field(default=None, max_length=_MAX_PERMISSION_HEADER, exclude_if=lambda value: value is None)
    reason: Literal["resource_not_accessible_by_integration", "resource_not_accessible_by_personal_access_token"] | None = Field(
        default=None, exclude_if=lambda value: value is None
    )

    @field_validator("request_id")
    @classmethod
    def request_id_shape(cls, value):
        if value is not None and not re.fullmatch(_REQUEST_ID, value):
            raise ValueError("invalid GitHub request ID")
        return value

    @field_validator("accepted_permissions")
    @classmethod
    def permission_shape(cls, value):
        if value is not None and _permissions(value) != value:
            raise ValueError("invalid GitHub permission hint")
        return value


def response_diagnostic(response: httpx.Response) -> GitHubResponseDiagnostic | None:
    request_id = response.headers.get("x-github-request-id", "")
    request_id = request_id if re.fullmatch(_REQUEST_ID, request_id) else None
    permissions = _permissions(response.headers.get("x-accepted-github-permissions", ""))
    reason = None
    if response.status_code == 403 and len(response.content) <= _MAX_MESSAGE_BODY:
        try:
            payload = response.json()
        except (ValueError, RecursionError):
            payload = None
        message = payload.get("message") if isinstance(payload, dict) else None
        # Exact official messages only; never keep echoed values, URLs, error
        # details or message fragments. These hints do not change retry policy.
        if isinstance(message, str):
            reason = {
                "Resource not accessible by integration": "resource_not_accessible_by_integration",
                "Resource not accessible by personal access token": "resource_not_accessible_by_personal_access_token",
            }.get(message)
    if request_id is None and permissions is None and reason is None:
        return None
    return GitHubResponseDiagnostic(request_id=request_id, accepted_permissions=permissions, reason=reason)
