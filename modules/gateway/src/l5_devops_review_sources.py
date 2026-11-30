"""Authorize a comparison base only from the exact current merge request."""

import re

from l5_services.devops.code_review_configuration import CodeReviewSettings, validate_settings

from src.l5_devops_gitlab_setup import InspectChange, inspect_change
from src.l5_devops_reads import unavailable


async def add_review_sources(backend, product_id, project_id, previous, available, changes):
    settings = {**previous.settings, **(changes or {})}
    configured = (settings.get("devops") or {}).get("code_review")
    if configured is None:
        return
    try:
        selected = CodeReviewSettings.model_validate(configured)
        validate_settings(settings)
    except ValueError:
        raise unavailable("code_review_selection_invalid", "Select one merge request with its exact base and candidate commits.") from None
    head = selected.repository_ref.model_dump()
    sources = [
        ref
        for ref in settings.get("source_refs", [])
        if isinstance(ref, dict)
        and ref.get("record_type") == "repository_commit"
        and all(ref.get(key) == head.get(key) for key in ("tenant_id", "project_id", "source_connection_id", "record_id"))
    ]
    saved = (previous.settings.get("devops") or {}).get("code_review")
    saved_sources = [ref for ref in previous.settings.get("source_refs", []) if ref in sources]
    unchanged = configured == saved and saved_sources == sources
    items = [
        item
        for item in available.get("items", [])
        if item.get("connection_ref", {}).get("id") == head["source_connection_id"] and (unchanged or head in item.get("resources", []))
    ]
    if available.get("coverage") != "complete" or available.get("next_cursor") is not None or len(items) != 1:
        raise unavailable("code_review_candidate_not_selected", "Verify this candidate commit in the Product repository, then refresh setup.")
    if unchanged:
        # Preserve exact existing comparisons (including legacy selections) for
        # unrelated edits and pauses, even if their MR has since closed. This
        # cannot change a pin; new run admission independently verifies the MR.
        if (
            head["tenant_id"] != backend.actor.org_id
            or head["project_id"] != project_id
            or (head["source_connection_id"], head["record_id"]) not in await backend.source_rights(project_id)
        ):
            raise unavailable("code_review_source_access_denied", "Restore current Product repository access before changing setup.")
        base = next(ref for ref in sources if ref != head)
    else:
        if selected.change_number is None:
            raise unavailable("code_review_change_selection_required", "Check and save the merge request number before changing its comparison.")
        if selected.provider != "gitlab":
            raise unavailable("code_review_provider_unqualified", "This setup currently verifies Product GitLab merge requests.")
        trigger = next(item for item in settings["devops"]["trigger_policies"] if item.get("capability") == "release_readiness")
        inspected = await inspect_change(
            backend,
            product_id,
            project_id,
            trigger["binding_id"],
            InspectChange(configuration_revision=previous.revision, repository_ref=head, change_number=selected.change_number),
        )
        base = {**head, "record_revision": inspected["base_revision"]}
        if (
            inspected["repository_ref"] != head
            or inspected["head_revision"] != head["record_revision"]
            or inspected["change_number"] != selected.change_number
            or inspected["review_depth"] != selected.review_depth
            or base not in sources
        ):
            raise unavailable(
                "code_review_comparison_changed", "The merge request comparison or target policy changed. Check it again before saving."
            )
    if any(re.fullmatch(r"[a-f0-9]{40}", ref["record_revision"]) is None for ref in (base, head)):
        raise unavailable("code_review_selection_invalid", "Select immutable base and candidate commits.")
    for reference in (base, head):
        if reference not in items[0]["resources"]:
            items[0]["resources"].append(reference)
