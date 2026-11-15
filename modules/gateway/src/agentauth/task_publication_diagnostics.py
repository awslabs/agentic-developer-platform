"""Bounded publication diagnostics; never authority or proof that no effect occurred."""

from __future__ import annotations

import re
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from src.agentauth.github_provider import ProviderFailure, ProviderRequestError
from src.agentauth.github_response_diagnostics import GitHubResponseDiagnostic


class PublicationDiagnostic(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)
    stage: Literal[
        "publication",
        "repository_read",
        "ref_read",
        "commit_read",
        "tree_read",
        "comparison_read",
        "pull_request_read",
        "blob_create",
        "tree_create",
        "commit_create",
        "ref_create",
        "ref_update",
        "pull_request_create",
        "pull_request_update",
    ]
    category: Literal[
        "unclassified",
        "timeout",
        "transport_unavailable",
        "not_found",
        "conflict",
        "rate_limited",
        "provider_unavailable",
        "branch_rules_unavailable",
        "workflows_permission_required",
        "authentication_required",
        "refused",
        "unexpected_response",
    ]
    http_status: int | None = Field(default=None, ge=100, le=599)
    response: GitHubResponseDiagnostic | None = Field(default=None, exclude_if=lambda value: value is None)


def provider_stage(method, path, *, repository, branch):
    root = f"/repos/{repository}"
    exact = {
        ("GET", root): "repository_read",
        ("POST", root + "/git/blobs"): "blob_create",
        ("POST", root + "/git/trees"): "tree_create",
        ("POST", root + "/git/commits"): "commit_create",
        ("POST", root + "/git/refs"): "ref_create",
        ("PATCH", root + "/git/refs/heads/" + branch): "ref_update",
        ("POST", root + "/pulls"): "pull_request_create",
    }
    if (method, path) in exact:
        return exact[method, path]
    patterns = (
        ("GET", r"/git/ref/heads/[^?]+", "ref_read"),
        ("GET", r"/git/commits/[a-f0-9]{40}", "commit_read"),
        ("GET", r"/git/trees/[a-f0-9]{40}(?:\?recursive=1)?", "tree_read"),
        ("GET", r"/compare/[a-f0-9]{40}\.\.\.[a-f0-9]{40}", "comparison_read"),
        ("GET", r"/pulls(?:\?[^#]*)?", "pull_request_read"),
        ("GET", r"/pulls/[1-9][0-9]*", "pull_request_read"),
        ("PATCH", r"/pulls/[1-9][0-9]*", "pull_request_update"),
    )
    for expected, pattern, stage in patterns:
        if method == expected and re.fullmatch(re.escape(root) + pattern, path):
            return stage
    return "publication"


def failure_diagnostic(error):
    # Generic exception attributes/text are not trusted diagnostics. Only the
    # provider's typed response classification crosses this boundary, and the
    # output is validated again before persistence and public projection.
    # Scoped source streaming has a separate bounded reader. Its failures, and
    # local authorization/invariant failures, remain unclassified here.
    if isinstance(error, ProviderRequestError) and isinstance(error.failure, ProviderFailure):
        try:
            return PublicationDiagnostic(
                stage=error.publication_stage or "publication",
                category=error.failure.category,
                http_status=error.failure.http_status,
                response=error.failure.response,
            ).model_dump()
        except ValueError:
            pass
    return PublicationDiagnostic(stage="publication", category="unclassified").model_dump()
