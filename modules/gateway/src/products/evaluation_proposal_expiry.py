"""Retire one real financial suggestion in its protected run-owned expiry fixture.

This is a subset of fixture retirement, under the same evaluator authority. The
server chooses the expiry instant; callers cannot edit source values or clocks.
"""

import hashlib
import json
from copy import deepcopy
from datetime import UTC, datetime, timedelta

from sqlalchemy import select

from src.products.models import ProductOnboardingSession, ProductOperation
from src.shared.models.base import new_uuid, utcnow


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def control_request(manifest, product_id, project_id, selection):
    return {
        "run_id": manifest["run_id"],
        "source_revision": manifest["source_revision"],
        "product_id": product_id,
        "project_id": project_id,
        **selection,
    }


def validate_expiry_receipt(operation, manifest, product, project, sessions, require):
    body, receipt = operation.request, operation.receipt
    require(
        isinstance(body, dict)
        and isinstance(receipt, dict)
        and set(body) == {"run_id", "source_revision", "product_id", "project_id", "session_id", "proposal_id", "revision"}
        and body == control_request(manifest, product.id, project.id, {key: body[key] for key in ("session_id", "proposal_id", "revision")})
        and operation.request_hash == digest(body)
        and operation.expected_revision == body["revision"]
        and operation.state == "succeeded"
        and operation.provider_operation_id is None
        and operation.binding_id is None
        and operation.actor_id == manifest["actor_id"]
        and len(sessions) == 1
        and operation.session_id == sessions[0].id == body["session_id"],
        "Proposal retirement differs from its original owned request",
    )
    candidates = [item for item in sessions[0].proposals if isinstance(item, dict) and item.get("id") == body["proposal_id"]]
    require(len(candidates) == 1, "Retired suggestion no longer matches its owned session")
    candidate = candidates[0]
    require(
        set(receipt)
        == {
            "status",
            "operation_id",
            "tenant_id",
            "product_id",
            "project_id",
            "session_id",
            "proposal_id",
            "revision",
            "run_id",
            "source_revision",
            "original_expires_at",
            "expires_at",
            "proposal_before",
            "proposal_after",
        }
        and receipt["status"] == "expired"
        and receipt["operation_id"] == operation.id
        and receipt["tenant_id"] == manifest["tenant_id"]
        and all(receipt.get(key) == value for key, value in body.items())
        and receipt["proposal_after"] == digest(candidate)
        and candidate.get("expires_at") == receipt["expires_at"]
        and receipt["proposal_before"] == digest({**candidate, "expires_at": receipt["original_expires_at"]}),
        "Retired suggestion or its expiry receipt changed",
    )
    try:
        original, expired = (datetime.fromisoformat(receipt[key].replace("Z", "+00:00")) for key in ("original_expires_at", "expires_at"))
        valid = original.tzinfo is not None and expired.tzinfo is not None and expired < original and expired <= utcnow()
    except (TypeError, ValueError, AttributeError):
        valid = False
    require(valid, "Proposal retirement did not record a real earlier expiry")


async def expire_owned_proposal(db, manifest, selection):
    from src.product_onboarding.guidance import financial_proposal_refs
    from src.products.evaluation_cleanup import require, retire_run_product

    owned = await retire_run_product(db, manifest, validate_financial_expiry=True)
    require(
        set(selection) == {"session_id", "proposal_id", "revision"}
        and selection["session_id"] == owned["session_id"]
        and selection["revision"] == owned["revision"],
        "Proposal retirement requires the current owned session and revision",
    )
    session = await db.get(ProductOnboardingSession, (manifest["tenant_id"], owned["session_id"]))
    body = control_request(manifest, owned["product_id"], owned["project_id"], selection)
    key_hash = digest({"create_operation_id": owned["create_operation_id"], "session_id": session.id, "proposal_id": selection["proposal_id"]})
    existing = await db.scalar(
        select(ProductOperation).where(
            ProductOperation.tenant_id == manifest["tenant_id"],
            ProductOperation.actor_id == manifest["actor_id"],
            ProductOperation.operation == "expireFixtureProposal",
            ProductOperation.key_hash == key_hash,
        )
    )
    if existing is not None:
        require(existing.request == body and existing.request_hash == digest(body), "Proposal retirement conflicts with its original receipt")
        return dict(existing.receipt)
    candidates = [item for item in session.proposals if isinstance(item, dict) and item.get("id") == selection["proposal_id"]]
    now = utcnow()
    require(len(candidates) == len(session.proposals) == 1, "Proposal retirement requires its single imported suggestion")
    candidate = candidates[0]
    refs = financial_proposal_refs(candidate, now)
    require(refs is not None, "Proposal retirement requires a genuine unexpired financial suggestion")
    imports = (
        await db.scalars(
            select(ProductOperation).where(
                ProductOperation.tenant_id == manifest["tenant_id"],
                ProductOperation.product_id == owned["product_id"],
                ProductOperation.project_id == owned["project_id"],
                ProductOperation.session_id == session.id,
                ProductOperation.actor_id == manifest["actor_id"],
                ProductOperation.operation == "guideOnboarding",
            )
        )
    ).all()
    require(
        len(imports) == 1
        and imports[0].request.get("mode") == "financial"
        and imports[0].receipt.get("proposal_ids") == [candidate["id"]]
        and all(proof.get("authority_mapping_ref", {}).get("record_id") == owned["source_binding_id"] for proof in candidate["provenance"]),
        "Proposal retirement requires its original document import receipt",
    )
    updated = {**deepcopy(candidate), "expires_at": now.astimezone(UTC).isoformat().replace("+00:00", "Z")}
    operation_id = new_uuid()
    receipt = {
        **body,
        "tenant_id": manifest["tenant_id"],
        "status": "expired",
        "operation_id": operation_id,
        "original_expires_at": candidate["expires_at"],
        "expires_at": updated["expires_at"],
        "proposal_before": digest(candidate),
        "proposal_after": digest(updated),
    }
    session.proposals = [updated]
    session.updated_at = now
    db.add(
        ProductOperation(
            tenant_id=manifest["tenant_id"],
            id=operation_id,
            product_id=owned["product_id"],
            project_id=owned["project_id"],
            session_id=session.id,
            actor_id=manifest["actor_id"],
            operation="expireFixtureProposal",
            state="succeeded",
            key_hash=key_hash,
            request_hash=digest(body),
            request=body,
            receipt=receipt,
            expected_revision=owned["revision"],
            expires_at=now + timedelta(days=90),
            completed_at=now,
        )
    )
    await db.flush()
    return receipt
