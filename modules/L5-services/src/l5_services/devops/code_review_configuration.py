"""Validate additive code-review setup without weakening investigation controls."""
from copy import deepcopy

from pydantic import BaseModel, ConfigDict, Field
from typing import Literal

from l5_services.devops.gitlab_provider import target_url
from l5_services.run_input import RecordRef


class CodeReviewSettings(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    repository_ref: RecordRef
    provider: Literal["github", "gitlab"]
    registration_id: str = Field(min_length=1, max_length=255)
    association_id: str = Field(min_length=1, max_length=255)
    native_endpoint: str = Field(min_length=1, max_length=2048)
    automatic_review: Literal[False] = False
    verification_testing: bool
    review_depth: Literal["static-analysis", "verification-testing"]
    change_number: int | None = Field(default=None, ge=1, le=2147483647)


def validate_settings(settings):
    """Return the remaining capability selection for the existing strict validator.

    Native registration/association/depth readbacks remain mandatory at admission.
    Automatic provider reviews need a separate event ownership/budget contract and
    are not enabled by selecting this on-demand capability.
    """
    selected = settings.get("devops") or {}
    configured = selected.get("code_review")
    capabilities = settings.get("capabilities") or []
    if configured is None and "release_readiness" not in capabilities:
        return settings
    if configured is None or capabilities.count("release_readiness") != 1:
        raise ValueError("Code review requires one explicitly selected capability and repository setup")
    review = CodeReviewSettings.model_validate(configured)
    target_url(review.native_endpoint)
    reference = review.repository_ref.model_dump()
    if (reference.get("record_type") != "repository_commit"
            or review.review_depth == "verification-testing" and not review.verification_testing):
        raise ValueError("Code review requires an immutable repository and its selected verification switch")
    sources = settings.get("source_refs") or []
    repository_sources = [item for item in sources if isinstance(item, dict)
                          and item.get("record_type") == "repository_commit"
                          and all(item.get(key) == reference.get(key) for key in
                                  ("tenant_id", "project_id", "source_connection_id", "record_id"))]
    if (len(repository_sources) != 2 or reference not in repository_sources
            or len({item.get("record_revision") for item in repository_sources}) != 2):
        raise ValueError("Code review requires the exact distinct base and candidate source selections")
    triggers = selected.get("trigger_policies") or []
    reviews = [item for item in triggers if item.get("capability") == "release_readiness"]
    if (len(reviews) != 1 or reviews[0].get("kind") != "manual"
            or reviews[0].get("enabled") is not True or reviews[0].get("source_refs") != [reference]
            or not reviews[0].get("binding_id") or not reviews[0].get("trigger_id")):
        raise ValueError("Code review requires one manual trigger for the exact selected repository")
    if any(item.get("kind") in {"github", "gitlab"} for item in selected.get("integrations", [])):
        raise ValueError("Use the verified code-review repository setup rather than a second integration selection")
    projected = deepcopy(settings)
    projected["capabilities"] = [item for item in capabilities if item != "release_readiness"]
    projected["source_refs"] = [item for item in sources if item not in repository_sources]
    projected["devops"].pop("code_review")
    projected["devops"]["trigger_policies"] = [item for item in triggers if item not in reviews]
    return projected
