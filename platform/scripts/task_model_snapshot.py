"""Read-only gateway payload for canonical supervisor model readiness.

The installer sends this source to the pinned gateway, so this module must not
import gateway packages before snapshot(). It never claims a slot or writes
invocability evidence, model choices, destinations or budget configuration.
"""

import asyncio
import json
import logging
import sys
from datetime import UTC, datetime

PERSONA = "agent-task-flow-supervisor"
MAX_KEYS = 100


async def snapshot(account, region):
    from sqlalchemy import func, select, text
    from src.admin.persona_models.probe_destination import is_dedicated_probe_destination, is_pending_probe_destination
    from src.internal.persona_model_probe_service import _configuration_reason, _cycle_key, _probe_profiles
    from src.shared.config import get_settings
    from src.shared.database import get_session_factory
    from src.shared.models.bedrock_routing import BedrockDestinationRegistry
    from src.shared.models.persona_model_catalogue import ModelInvocabilityEvidence, ModelProbeCycle, ModelProbeSlot
    from src.shared.models.persona_models import PersonaModelPreference, PersonaPlatformDefault
    from src.tasks.personas import TASK_PERSONAS

    settings, now = get_settings(), datetime.now(UTC)
    if settings.platform_bedrock_account_id != account or settings.aws_region != region:
        raise ValueError("supervisor_model_gateway_target_mismatch")
    profile = TASK_PERSONAS[PERSONA]
    async with get_session_factory()() as db:
        await db.execute(text("SET TRANSACTION READ ONLY"))
        await db.execute(text("SET LOCAL statement_timeout = '10s'"))
        default = await db.get(PersonaPlatformDefault, PERSONA)
        models = set(
            await db.scalars(
                select(PersonaModelPreference.canonical_model_id)
                .where(PersonaModelPreference.persona_key == PERSONA, PersonaModelPreference.principal_kind == "human")
                .distinct()
                .limit(MAX_KEYS + 1)
            )
        )
        if default and default.canonical_model_id:
            models.add(default.canonical_model_id)
        destinations = (
            await db.scalars(
                select(BedrockDestinationRegistry)
                .where(
                    BedrockDestinationRegistry.account_id == account,
                    BedrockDestinationRegistry.is_platform_registered.is_(True),
                    BedrockDestinationRegistry.owner_org_id.is_(None),
                    BedrockDestinationRegistry.credential_id.is_(None),
                )
                .limit(MAX_KEYS + 1)
            )
        ).all()
        eligible = []
        for item in destinations:
            dedicated = is_dedicated_probe_destination(item)
            if dedicated and item.region not in {"us-east-1", "us-east-2", "us-west-2"}:
                continue
            if item.is_usable_for_routing or (dedicated and is_pending_probe_destination(item)):
                eligible.append(
                    {
                        "id": item.id,
                        "account_id": item.account_id,
                        "region": item.region,
                        "dedicated": dedicated,
                        "routing_ready": item.is_usable_for_routing,
                    }
                )
        # The platform fallback serves a new install even before any mapping is
        # configured. Existing explicit platform destinations retain their regions.
        regions = sorted({region, *(d["region"] for d in eligible)})
        if len(destinations) > MAX_KEYS or len(models) * len(regions) > MAX_KEYS:
            raise ValueError("supervisor_model_inventory_unavailable")
        rows = (
            await db.scalars(
                select(ModelInvocabilityEvidence)
                .where(
                    ModelInvocabilityEvidence.account_id == account,
                    ModelInvocabilityEvidence.region.in_(regions),
                    ModelInvocabilityEvidence.canonical_model_id.in_(models),
                    ModelInvocabilityEvidence.compatibility_class == profile.compatibility_class,
                    ModelInvocabilityEvidence.harness_contract_revision == profile.harness_contract_revision,
                    ModelInvocabilityEvidence.request_shape_sha256 == profile.request_shape_sha256,
                )
                .limit(MAX_KEYS + 1)
            )
        ).all()
        evidence = [
            {
                "account_id": r.account_id,
                "region": r.region,
                "model_id": r.canonical_model_id,
                "compatibility_class": r.compatibility_class,
                "harness_contract_revision": r.harness_contract_revision,
                "request_shape_sha256": r.request_shape_sha256,
                "outcome": r.outcome,
                "provider_request_id_present": bool(r.provider_request_id),
                "verified_at": r.verified_at_utc.isoformat(),
                "expires_at": r.expires_at_utc.isoformat(),
            }
            for r in rows
        ]
        cycle = await db.scalar(select(ModelProbeCycle).where(ModelProbeCycle.cycle_key == _cycle_key(now)))
        cycle_info = None
        if cycle:
            statuses = dict(
                (
                    await db.execute(
                        select(ModelProbeSlot.status, func.count()).where(ModelProbeSlot.cycle_id == cycle.id).group_by(ModelProbeSlot.status)
                    )
                ).all()
            )
            cycle_info = {
                "id": cycle.id,
                "status": cycle.status,
                "expires_at": cycle.expires_at,
                "max_slots": cycle.max_slots,
                "budget_usd": str(cycle.budget_usd),
                "reserved_usd": str(cycle.reserved_usd),
                "started_usd": str(cycle.started_usd),
                "slot_status_counts": statuses,
            }
        contract = {
            "persona": PERSONA,
            "compatibility_class": profile.compatibility_class,
            "harness_contract_revision": profile.harness_contract_revision,
            "request_shape_sha256": profile.request_shape_sha256,
        }
        out = {
            "observed_at": now.isoformat(),
            "read_only": True,
            "account": account,
            "region": region,
            "contract": contract,
            "default_model": default.canonical_model_id if default else None,
            "selected_models": sorted(models),
            "registered_models": sorted(p.canonical_model_id for p in _probe_profiles(PERSONA)),
            "destinations": eligible,
            "required_keys": [{"account_id": account, "region": r, "model_id": m} for r in regions for m in sorted(models)],
            "evidence": evidence,
            "probe_config": {
                "reason": _configuration_reason(settings),
                "enabled": settings.model_probe_enabled,
                "max_slots": settings.model_probe_max_slots_per_cycle,
                "budget_usd": str(settings.model_probe_budget_usd_per_cycle),
                "attempt_budget_usd": str(settings.model_probe_max_budget_usd_per_attempt),
                "model_allowlist": settings.model_probe_model_allowlist,
                "evidence_ttl_hours": settings.model_probe_evidence_ttl_hours,
            },
            "cycle": cycle_info,
        }
        await db.rollback()
        return out


if __name__ == "__main__":
    logging.disable(logging.CRITICAL)
    try:
        print(json.dumps(asyncio.run(snapshot(*sys.argv[1:])), default=str))
    except Exception as exc:
        reason = str(exc) if type(exc) is ValueError and str(exc).startswith("supervisor_model_") else "supervisor_model_snapshot_unavailable"
        print(json.dumps({"error": reason}))
        raise SystemExit(1)
