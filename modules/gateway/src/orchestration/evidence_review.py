"""Append scoped human evidence reviews without granting execution authority."""

from __future__ import annotations

import hashlib
import json
from typing import Annotated, Literal
from urllib.parse import urlsplit
from uuid import NAMESPACE_URL, UUID, uuid5

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import select

from .models import OrchestrationDecision, OrchestrationFlow
from .repository import OrchestrationRepository
from .shared_budget import accepted_document_hash
from .state import ActorKind

CONTRACT = "scoped-evidence-review/v1"
KIND = "scoped_evidence_reviewed"
Sha = Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")]


def reference(value: str) -> str:
    parsed = urlsplit(value)
    if (
        parsed.scheme not in {"https", "s3"}
        or not parsed.hostname
        or not parsed.path
        or parsed.username
        or parsed.password
        or parsed.query
        or any(c.isspace() or ord(c) < 32 or ord(c) == 127 for c in value)
    ):
        raise ValueError("Evidence references require absolute HTTPS or S3 locations without credentials or query strings")
    return value


Reference = Annotated[str, Field(min_length=1, max_length=2048), AfterValidator(reference)]
CriterionId = Annotated[str, Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")]


class ReviewModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ReviewSubject(ReviewModel):
    reference: Reference
    requirements_sha256: Sha
    criterion_ids: list[CriterionId] = Field(min_length=1, max_length=128)


class CriterionReview(ReviewModel):
    subject_reference: Reference
    criterion_id: CriterionId
    result: Literal["passed", "failed", "blocked", "not_run"]
    evidence_refs: list[Reference] = Field(min_length=1, max_length=16)


class EvidenceReviewRequest(ReviewModel):
    request_id: UUID
    expected_plan_version: int = Field(strict=True, gt=0)
    expected_plan_hash: Sha
    subjects: list[ReviewSubject] = Field(min_length=1, max_length=32)
    packet_ref: Reference
    packet_sha256: Sha
    criteria: list[CriterionReview] = Field(min_length=1, max_length=256)
    outcome: Literal["accepted", "changes_requested"]
    reason: str = Field(min_length=20, max_length=4000)
    delegation_note: str | None = Field(default=None, min_length=20, max_length=2000)
    expected_snapshot: Sha | None = None

    @model_validator(mode="after")
    def complete_scope(self):
        subjects = [subject.reference for subject in self.subjects]
        declared = [(s.reference, c) for s in self.subjects for c in s.criterion_ids]
        reviewed = [(c.subject_reference, c.criterion_id) for c in self.criteria]
        if len(subjects) != len(set(subjects)) or len(declared) != len(set(declared)) or len(reviewed) != len(set(reviewed)):
            raise ValueError("Review subjects and criterion identities must be unique")
        if set(declared) != set(reviewed):
            raise ValueError("Every declared criterion needs exactly one review result")
        if self.outcome == "accepted" and any(c.result != "passed" for c in self.criteria):
            raise ValueError("Acceptance requires every declared criterion to pass")
        if len(self.model_dump_json().encode()) > 131072:
            raise ValueError("A scoped review cannot exceed 128 KiB")
        return self


class EvidenceReviewError(ValueError):
    pass


def require(condition, code):
    if not condition:
        raise EvidenceReviewError(code)


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()).hexdigest()


def response(row, *, created):
    return {
        "decision_id": row.id,
        "created": created,
        "contract": CONTRACT,
        "review": json.loads(row.reason),
        "execution_changed": False,
        "evidence_verification": "human_review",
    }


async def record_review(session, *, flow_id, actor, request, accept=False):
    require(
        actor.actor_kind == ActorKind.HUMAN and actor.actor_id and actor.actor_role in {"owner", "org_admin", "platform_admin"},
        "human_plan_approver_required",
    )
    query = select(OrchestrationFlow).where(OrchestrationFlow.id == flow_id, OrchestrationFlow.org_id == actor.org_id)
    flow = await session.scalar(query.with_for_update() if accept else query)
    require(flow is not None and flow.archived_at is None, "flow_not_found")
    body = request.model_dump(mode="json", exclude={"expected_snapshot"})
    identity = str(uuid5(NAMESPACE_URL, f"{CONTRACT}:{actor.org_id}:{flow_id}:{actor.actor_id}:{request.request_id}"))
    prior = await session.get(OrchestrationDecision, identity)
    if prior is not None:
        saved = json.loads(prior.reason or "{}")
        require(
            prior.org_id == actor.org_id
            and prior.flow_id == flow_id
            and prior.kind == KIND
            and prior.actor_id == actor.actor_id
            and prior.actor_kind == ActorKind.HUMAN.value
            and saved.get("request") == body,
            "review_request_changed",
        )
        return response(prior, created=False)
    plan = await OrchestrationRepository(session).get_accepted_plan(org_id=actor.org_id, flow_id=flow_id)
    require(
        plan is not None and (plan.version, plan.plan_hash) == (request.expected_plan_version, request.expected_plan_hash), "accepted_plan_changed"
    )
    try:
        document_hash = accepted_document_hash(plan.plan_document)
    except ValueError:
        raise EvidenceReviewError("accepted_document_hash_changed") from None
    require(document_hash == plan.plan_hash, "accepted_document_hash_changed")
    document = {
        "contract": CONTRACT,
        "flow_id": flow_id,
        "plan_id": plan.id,
        "request": body,
        "reviewer": {"actor_id": actor.actor_id, "actor_kind": ActorKind.HUMAN.value, "actor_role": actor.actor_role},
        "evidence_verification": "human_review",
        "execution_changed": False,
    }
    snapshot = digest(document)
    if not accept:
        return {"wrote_nothing": True, "snapshot": snapshot, "review": document, "execution_changed": False}
    require(request.expected_snapshot == snapshot, "review_snapshot_changed")
    # This record has neither a node nor a transition. No plan, policy, claim,
    # accounting gap, meter or evaluation result is changed by accepting it.
    row = await OrchestrationRepository(session).append_decision(
        org_id=actor.org_id,
        flow_id=flow_id,
        kind=KIND,
        actor_id=actor.actor_id,
        actor_kind=ActorKind.HUMAN.value,
        actor_role=actor.actor_role,
        decision_id=identity,
        reason=json.dumps(document, sort_keys=True),
    )
    return response(row, created=True)


async def read_review(session, *, org_id, flow_id, decision_id):
    row = await session.scalar(
        select(OrchestrationDecision).where(
            OrchestrationDecision.org_id == org_id,
            OrchestrationDecision.flow_id == flow_id,
            OrchestrationDecision.id == decision_id,
            OrchestrationDecision.kind == KIND,
        )
    )
    require(row is not None, "review_not_found")
    return response(row, created=False)
