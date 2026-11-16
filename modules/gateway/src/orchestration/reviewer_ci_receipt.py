"""Server-authored pre-merge CI evidence consumed after reviewer delivery."""

import hashlib
import json
from dataclasses import asdict
from datetime import datetime

from sqlalchemy import select

from .models import OrchestrationAction
from .repository_connection import artifact_scope
from .run_reports import RunReportError

KIND = "reviewer_merge_ci"


async def record(session, *, execution, identity, binding, run_id, review, observation, eligibility, checks):
    detail = {
        "version": 1,
        "binding_id": binding.id,
        "binding_revision": binding.revision,
        "run_id": run_id,
        "identity": asdict(identity),
        "provider": list(artifact_scope(binding)),
        "repository_id": binding.provider_repository_id,
        "pr_node_id": binding.provider_pr_node_id,
        "head_sha": observation.head_sha,
        "base_sha": observation.base_sha,
        "base_ref": observation.base_ref,
        "review_ref": review.artifact_ref,
        "eligible": eligibility.eligible and observation.open and not observation.merged,
        "observed_at": observation.observed_at.isoformat(),
        "check_requirements": asdict(observation.requirements),
        "checks": [asdict(check) for check in checks],
        "check_sources": [
            {"kind": source.kind, "digest": source.payload_sha256, "semantic_digest": source.semantic_sha256} for source in observation.sources
        ],
    }
    encoded = json.dumps(detail, sort_keys=True, separators=(",", ":"))
    if len(encoded.encode()) > 65536:
        raise RunReportError("review_ci_evidence_bound_exceeded")
    digest = hashlib.sha256(encoded.encode()).hexdigest()
    key = f"reviewer-ci:{digest}"
    existing = await session.scalar(
        select(OrchestrationAction).where(
            OrchestrationAction.org_id == binding.org_id,
            OrchestrationAction.execution_id == execution.id,
            OrchestrationAction.operation_key == key,
        )
    )
    if existing is None:
        session.add(
            OrchestrationAction(
                org_id=binding.org_id,
                execution_id=execution.id,
                operation_key=key,
                kind=KIND,
                status="succeeded",
                detail=detail,
                observed_at=observation.observed_at,
            )
        )
        await session.flush()
    return digest


async def accepted(session, *, context, binding, run_id, review, state):
    # Use the latest observation, including a failed one. Never resurrect an old
    # green result after a rerun, repair, reassignment or changed requirement.
    action = await session.scalar(
        select(OrchestrationAction)
        .where(
            OrchestrationAction.org_id == binding.org_id,
            OrchestrationAction.execution_id == context.execution.id,
            OrchestrationAction.kind == KIND,
        )
        .order_by(OrchestrationAction.created_at.desc(), OrchestrationAction.id.desc())
        .limit(1)
    )
    if action is None or action.status != "succeeded":
        return None
    detail = action.detail or {}
    expected = {
        "version": 1,
        "binding_id": binding.id,
        "binding_revision": binding.revision,
        "run_id": run_id,
        "identity": asdict(context.identity),
        "provider": list(artifact_scope(binding)),
        "repository_id": binding.provider_repository_id,
        "pr_node_id": binding.provider_pr_node_id,
        "head_sha": state.head_sha,
        "base_ref": state.base_ref,
        "review_ref": review.artifact_ref,
        "eligible": True,
    }
    if any(detail.get(key) != value for key, value in expected.items()):
        return None
    encoded = json.dumps(detail, sort_keys=True, separators=(",", ":"))
    if action.operation_key != "reviewer-ci:" + hashlib.sha256(encoded.encode()).hexdigest():
        return None
    try:
        observed = datetime.fromisoformat(detail["observed_at"])
        merged = datetime.fromisoformat(state.merged_at.replace("Z", "+00:00"))
        if observed.tzinfo is None or merged.tzinfo is None or observed > merged:
            return None
    except (KeyError, ValueError, TypeError):
        return None
    return detail
