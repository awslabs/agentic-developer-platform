"""Explicit named-branch selection and immutable initial-scan target proof."""

import re
from copy import deepcopy

from pydantic import BaseModel, ConfigDict, Field


class ContinuumTarget(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    target_id: str = Field(pattern=r"^[a-f0-9]{8}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{12}$")
    target_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")


def valid_branch(name):
    return bool(isinstance(name, str) and re.fullmatch(r"[!-~]{1,255}", name)
                and not re.search(r"[~^:?*\[\\]", name)
                and not any(part in name for part in ("..", "@{", "//"))
                and not name.startswith(("/", ".")) and not name.endswith(("/", ".", ".lock"))
                and not any(part.startswith(".") or part.endswith(".lock") for part in name.split("/"))
                and name.lower() not in {"head", "latest", "null", "@"})


BRANCH_SELECTORS = {
    "vulnerability_remediation": "continuum_branch_selector",
    "code_review": "code_review_branch_selector",
}


def target_capability(target):
    """Targets created before code scanning support were Continuum-only."""
    value = target.get("capability", "vulnerability_remediation")
    if not isinstance(value, str) or value not in BRANCH_SELECTORS:
        raise ValueError("unsupported Security branch capability")
    return value


def branch_selection(settings, tenant_id, project_id, capability="vulnerability_remediation"):
    """Missing is deliberately legacy fixed-commit authority, never a default."""
    from l5_services.run_input import RecordRef

    if not isinstance(capability, str) or capability not in BRANCH_SELECTORS:
        raise ValueError("unsupported Security branch capability")
    field = BRANCH_SELECTORS[capability]
    if field not in settings:
        return None
    selector = RecordRef.model_validate(settings[field]).model_dump()
    sources = [source for source in settings.get("source_refs", [])
               if isinstance(source, dict) and source.get("record_type") == "repository_commit"
               and all(source.get(k) == selector[k] for k in ("tenant_id", "project_id", "source_connection_id", "record_id"))]
    if (selector["record_type"] != "repository_branch" or not valid_branch(selector["record_revision"])
            or selector["tenant_id"] != tenant_id or selector["project_id"] != project_id
            or settings.get("service_id", "security") != "security"
            or capability not in settings.get("capabilities", []) or len(sources) != 1):
        raise ValueError("Security branch must select one configured repository")
    return {"selector": selector, "original_source_ref": deepcopy(sources[0])}


def target_detail(target):
    return {**{key: deepcopy(target[key]) for key in ("target_id", "selector", "source_ref", "configuration_revision", "binding_id")},
            "capability": target_capability(target)}
