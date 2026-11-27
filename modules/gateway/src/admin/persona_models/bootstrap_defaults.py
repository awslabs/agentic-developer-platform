"""Initialize an install-selected persona default without a human sign-in.

This local installer entrypoint configures a genuinely absent default. It does
not promote an administrator's choice, mint SDK evidence, change runtime policy
or make model calls. The installer verifies runtime readiness separately.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import re
from uuid import UUID, uuid4

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from src.shared.config import get_settings
from src.shared.database import get_session_factory
from src.shared.models.audit import AuditLog
from src.shared.models.base import utcnow
from src.shared.models.persona_models import PersonaModelPolicySetting, PersonaPlatformDefault

from .catalogue import catalogue_lookup, persona_harness_contract_revision, recommended_model_id
from .catalogue_service import model_for_persona
from .default_routes import _promotion_evidence, refused
from .persona_default_routes import _persona
from .posture_service import PLATFORM_AUDIT_ORG


async def initialize_default(
    db,
    *,
    persona_key: str,
    canonical_model_id: str | None,
    installer_arn: str,
    expected_account: str,
    region: str,
    operation_id: UUID,
    check: bool = False,
) -> dict:
    """Insert once, preserving every existing persona or class-level choice.

    The class lock serializes against class-default changes. An absent persona
    row is protected by its primary key, so an administrator creating it at the
    same time wins or gets the ordinary revision conflict; no value is replaced.
    """
    settings = get_settings()
    if not re.fullmatch(r"[0-9]{12}", expected_account) or (
        settings.platform_bedrock_account_id != expected_account or settings.aws_region != region
    ):
        raise refused("installer_target_mismatch")
    if len(installer_arn) > 2048 or not re.fullmatch(
        rf"arn:[a-z0-9-]+:(?:sts::{expected_account}:assumed-role/[^\s]+/[^\s]+|iam::{expected_account}:user/[^\s]+)", installer_arn
    ):
        raise refused("installer_identity_invalid")
    persona = _persona(persona_key)
    compatibility = persona["compatibility_class"]
    policy = await db.scalar(
        select(PersonaModelPolicySetting).where(PersonaModelPolicySetting.compatibility_class == compatibility).with_for_update()
    )
    if policy is None:
        raise refused("runtime_posture_unavailable")
    existing = await db.get(PersonaPlatformDefault, persona_key)
    result = {"persona_key": persona_key, "compatibility_class": compatibility, "runtime_verified": False}
    if existing is not None:
        # A NULL row is an explicit administrator clear, not an unset default.
        effective = existing.canonical_model_id or policy.active_default_model_id
        return dict(
            result,
            status="preserved",
            configured=bool(effective),
            canonical_model_id=effective,
            reason="existing_persona_default",
            revision=existing.revision,
        )
    if (
        policy.active_default_model_id is not None
        or policy.candidate_default_model_id is not None
        or policy.revision != 1
        or policy.updated_by is not None
        or policy.harness_contract_revision is not None
    ):
        return dict(
            result,
            status="preserved",
            configured=bool(policy.active_default_model_id),
            canonical_model_id=policy.active_default_model_id,
            reason="existing_class_configuration",
            revision=policy.revision,
        )

    selected = canonical_model_id or recommended_model_id(persona_key)
    model = catalogue_lookup(selected) if selected else None
    if model is None or model.canonical_model_id != selected:
        raise refused("unknown_model")
    model = model_for_persona(model, persona_key)
    revision = persona_harness_contract_revision(persona_key)
    if model.lifecycle != "active":
        raise refused("retired")
    if model.compatibility_class != compatibility or model.harness_contract_revision != revision:
        raise refused("harness_incompatible")

    # Existing exact proof is useful evidence, never a prerequisite for writing
    # shipped configuration. A direct model call must never be relabelled SDK proof.
    proof = None
    try:
        _, _, account, proof_region, shape, evidence = await _promotion_evidence(db, compatibility, selected, persona_key=persona_key)
        proof = {
            "account_id": account,
            "region": proof_region,
            "canonical_model_id": selected,
            "compatibility_class": compatibility,
            "harness_contract_revision": revision,
            "request_shape_sha256": shape,
            "provider_request_id": evidence.provider_request_id,
            "verified_at": evidence.verified_at_utc.isoformat(),
            "expires_at": evidence.expires_at_utc.isoformat(),
        }
        evidence_status = "fresh_sdk_proof"
    except HTTPException as exc:
        evidence_status = exc.detail["reason"]
    result.update(configured=True, canonical_model_id=selected, evidence_status=evidence_status, sdk_evidence=proof)
    if check:
        return dict(result, status="would_initialize")
    try:
        db.add(
            PersonaPlatformDefault(
                persona_key=persona_key,
                canonical_model_id=selected,
                compatibility_class=compatibility,
                harness_contract_revision=revision,
                revision=1,
                updated_by=None,
                updated_at=utcnow(),
            )
        )
        db.add(
            AuditLog(
                org_id=PLATFORM_AUDIT_ORG,
                event_type="persona_default_install_initialized",
                actor_id=None,
                details={
                    "persona_key": persona_key,
                    "after_model": selected,
                    "before_model": None,
                    "compatibility_class": compatibility,
                    "harness_contract_revision": revision,
                    "installer_principal_arn": installer_arn,
                    "installer_account_id": expected_account,
                    "installer_region": region,
                    "operation_id": str(operation_id),
                    "revision": 1,
                    "selection_source": "installer_override" if canonical_model_id else "shipped_recommendation",
                    "evidence_status": evidence_status,
                    "sdk_evidence": proof,
                },
            )
        )
        await db.commit()
    except IntegrityError:
        await db.rollback()
        raise refused("default_revision_conflict", 409) from None
    except Exception:
        await db.rollback()
        raise
    return dict(result, status="initialized", revision=1)


def parser():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--persona", default="agent-codex-developer")
    p.add_argument("--model")
    p.add_argument("--installer-arn", required=True)
    p.add_argument("--expected-account", required=True)
    p.add_argument("--region", required=True)
    p.add_argument("--operation-id", type=UUID, default=None)
    p.add_argument("--check", action="store_true")
    return p


async def run(args):
    async with get_session_factory()() as db:
        try:
            result = await initialize_default(
                db,
                persona_key=args.persona,
                canonical_model_id=args.model,
                installer_arn=args.installer_arn,
                expected_account=args.expected_account,
                region=args.region,
                operation_id=args.operation_id or uuid4(),
                check=args.check,
            )
        except HTTPException as exc:
            result = {"status": "incomplete", "configured": False, "reason": exc.detail["reason"]}
    print(json.dumps(result))
    return 0 if result["configured"] else 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(run(parser().parse_args())))
