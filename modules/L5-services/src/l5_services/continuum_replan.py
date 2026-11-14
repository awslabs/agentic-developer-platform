"""Explicit scope amendments on an immutable repair journal; no effects here."""

from copy import deepcopy
import re

from fastapi import HTTPException

from l5_services.continuum_source_paths import ContinuumSourcePaths
from l5_services.source_manifest import SourceIntegrityError


def invalid():
    return HTTPException(422, detail={"code": "validation_error"})


def paths(value, *, empty=False, maximum=1000):
    if (not isinstance(value, list) or not (0 if empty else 1) <= len(value) <= maximum
            or any(not isinstance(path, str) or len(path) > 512
                   or re.fullmatch(r"[A-Za-z0-9_.\-/]+", path) is None
                   or any(part in {"", ".", ".."} or part.casefold() == ".git" for part in path.split("/"))
                   for path in value)
            or len(set(value)) != len(value)):
        raise invalid()
    return sorted(value)


def validate(body):
    fields = {"expected_predecessor_task_id", "reason", "repository_alias", "supplemental_paths",
              "additional_acceptance_criteria", "additional_review_constraints", "rescan_exclusions"}
    if set(body) != fields or not isinstance(body["repository_alias"], str) or not re.fullmatch(r"[a-z][a-z0-9_-]{0,63}", body["repository_alias"]):
        raise invalid()
    if not isinstance(body["reason"], str) or len(body["reason"]) > 1000:
        raise invalid()
    paths(body["supplemental_paths"])
    paths(body["rescan_exclusions"], empty=True, maximum=512)
    for name, count, length in (("additional_acceptance_criteria", 10, 1000), ("additional_review_constraints", 20, 2000)):
        value = body[name]
        if (not isinstance(value, list) or len(value) > count
                or any(not isinstance(item, str) or not 1 <= len(item.strip()) <= length or len(item) > length for item in value)
                or len(set(value)) != len(value)):
            raise invalid()


def covered(path, prefixes):
    return any(path == prefix or path.startswith(prefix + "/") for prefix in prefixes)


def coverage(run, receipt):
    """Return only a sealed amendment, otherwise retain the original scan rule."""
    from l5_services.continuum_attempts import conflict, digest

    request = receipt.get("task_request", {})
    payload = request.get("inputs", {}).get("continuum_remediation", {})
    amendment = payload.get("scope_amendment")
    if amendment is None:
        if receipt.get("scope_amendment_sha256") is not None:
            raise conflict("remediation_replan_scope_unconfirmed")
        return None
    try:
        result = amendment["rescan_coverage"]
        if (digest(amendment) != receipt.get("scope_amendment_sha256")
                or amendment["acceptance_criteria_sha256"] != digest(request["acceptance_criteria"])
                or amendment["repository_alias"] != request["inputs"]["repository_binding"]
                or amendment["repository_policy"]["repository_binding_sha256"] != request["inputs"]["expected_repository_binding_sha256"]
                or amendment["original_review_context_sha256"] != payload["review_context_sha256"]
                or result["source_ref"] != run.input["sources"][0]
                or result["original_paths"] != sorted(ContinuumSourcePaths(run).files)
                or result["original_exclusions"] != run.admission.get("exclusions", [])
                or not set(result["original_paths"]).issubset(result["required_paths"])):
            raise ValueError()
        return deepcopy(result)
    except (KeyError, TypeError, ValueError, SourceIntegrityError):
        raise conflict("remediation_replan_scope_unconfirmed") from None


async def amend(store, run, root, predecessor, request, body):
    from l5_services.continuum_attempts import conflict, digest

    prior = request["inputs"]["continuum_remediation"].get("scope_amendment") or {}
    previous = coverage(run, predecessor.receipt)
    original_paths = sorted(ContinuumSourcePaths(run).files)
    required = sorted(set((previous or {}).get("required_paths", original_paths)) | set(body["supplemental_paths"]))
    exclusions = paths(body["rescan_exclusions"], empty=True, maximum=512)
    if not original_paths or any(covered(path, exclusions) for path in required):
        raise conflict("remediation_replan_coverage_incomplete")
    # Existing positions form part of the detached requirement IDs, including
    # repeated wording. Only deduplicate newly appended criteria.
    criteria = list(request["acceptance_criteria"])
    criteria.extend(item for item in body["additional_acceptance_criteria"] if item not in criteria)
    additions = list(dict.fromkeys([*prior.get("additional_review_constraints", []), *body["additional_review_constraints"]]))
    if len(criteria) > 10 or len(additions) > 20 or len(required) > 1000:
        raise invalid()
    reader = getattr(store, "security_remediation_replan_policy", None)
    if not callable(reader):
        raise conflict("remediation_policy_unavailable")
    proof = await reader(run, body["repository_alias"], required, criteria, exclusions,
                         predecessor.receipt.get("delivery_mode", "pull_request"))
    if not isinstance(proof, dict) or not re.fullmatch(r"[a-f0-9]{64}", str(proof.get("repository_binding_sha256", ""))):
        raise conflict("remediation_policy_unavailable")
    amendment = {
        "schema_version": "1.0", "reason": body["reason"],
        "root_receipt_sha256": digest(root.receipt), "predecessor_receipt_sha256": digest(predecessor.receipt),
        "repository_alias": body["repository_alias"], "repository_policy": proof,
        "acceptance_criteria_sha256": digest(criteria),
        "original_review_context_sha256": request["inputs"]["continuum_remediation"]["review_context_sha256"],
        "additional_review_constraints": additions,
        "rescan_coverage": {
            "source_ref": deepcopy(run.input["sources"][0]), "original_paths": original_paths,
            "original_exclusions": deepcopy(run.admission.get("exclusions", [])),
            "required_paths": required, "exclusions": exclusions,
        },
    }
    request["inputs"]["repository_binding"] = body["repository_alias"]
    request["inputs"]["expected_repository_binding_sha256"] = proof["repository_binding_sha256"]
    request["inputs"]["continuum_remediation"]["scope_amendment"] = amendment
    request["acceptance_criteria"] = criteria
    return request, amendment


def instructions(request):
    if request["inputs"]["continuum_remediation"].get("scope_amendment"):
        request["instructions"] = request["instructions"].replace(
            "Keep changes within the frozen source_path_mapping and repository scope.",
            "Use the original source_path_mapping for native evidence and the sealed amendment for expanded repository scope.")
        request["instructions"] += (
            " The owner has explicitly amended source scope in scope_amendment. Original finding and patch paths still use "
            "the unchanged source_path_mapping; added paths are repository-relative and were not part of the original scan. "
            "The enrolled repository policy bounds all reads and changes. Preserve the original finding evidence, constraints "
            "and acceptance checks, and apply the additional_review_constraints. The only source-scope expansion is the "
            "sealed amendment; it grants no new tools, merge permission or extra scans. A clean verification scan must retain "
            "every original path and cover every required_path under the sealed exclusions."
        )
