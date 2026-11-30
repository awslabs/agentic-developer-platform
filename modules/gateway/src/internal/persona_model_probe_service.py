"""Durable, at-most-once admission for paid persona-model probes."""

from __future__ import annotations

import hashlib
import hmac
import json
import re
import secrets
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Literal

from sqlalchemy import func, or_, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from src.admin.bedrock_routing import revisions as routing_revisions
from src.admin.persona_models.catalogue import PLATFORM_MODEL_CATALOGUE
from src.admin.persona_models.native_probe_contract import NATIVE_PROBE_PERSONAS, NATIVE_PROBE_REVISION, native_request_shape
from src.admin.persona_models.probe_destination import (
    bootstrap_probe_credentials,
    is_claude_probe_slot,
    is_dedicated_probe_destination,
    is_pending_probe_destination,
    is_supervisor_probe_slot,
)
from src.admin.persona_models.request_shape_manifest import expected_request_shape, request_shape_manifest
from src.proxy.bedrock_routing import BedrockTarget
from src.proxy.bedrock_signing import DestinationCredentials, bedrock_destination_signer
from src.shared.config import Settings, get_settings
from src.shared.models.bedrock_routing import BedrockDestinationRegistry
from src.shared.models.persona_model_catalogue import (
    ModelInvocabilityEvidence,
    ModelProbeCycle,
    ModelProbeSlot,
)
from src.tasks.personas import TASK_PERSONAS

Trigger = Literal["scheduled", "manual", "change"]
Outcome = Literal["proven", "refused", "error"]


class ProbeConflictError(Exception):
    """The requested transition is stale, invalid, or a conflicting replay."""

    def __init__(self, reason: str, message: str) -> None:
        self.reason = reason
        self.message = message
        super().__init__(message)


@dataclass(frozen=True)
class ClaimResult:
    claimed: bool
    reason: str | None = None
    slot: ModelProbeSlot | None = None
    lease_token: str | None = None


@dataclass(frozen=True)
class StartedProbe:
    slot: ModelProbeSlot
    credentials: DestinationCredentials


@dataclass(frozen=True)
class CompletionResult:
    slot: ModelProbeSlot
    evidence_recorded: bool


def _utc(value: datetime) -> datetime:
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def _lease_token_sha256(lease_token: str) -> str:
    return hashlib.sha256(lease_token.encode()).hexdigest()


def _verify_lease_token(slot: ModelProbeSlot, lease_token: str) -> None:
    # Compare fixed-length digests so verification remains constant-time even
    # when the attacker supplies a token with a different length.
    if not hmac.compare_digest(slot.lease_token_sha256, _lease_token_sha256(lease_token)):
        raise ProbeConflictError("invalid_lease_token", "Probe lease token is invalid")


def _configuration_reason(settings: Settings) -> str | None:
    if not settings.model_probe_enabled:
        return "disabled"
    if settings.model_probe_max_slots_per_cycle <= 0:
        return "zero_slots"
    if settings.model_probe_budget_usd_per_cycle <= 0 or settings.model_probe_max_budget_usd_per_attempt <= 0:
        return "zero_budget"
    if not re.fullmatch(r"[0-9]{12}", settings.platform_bedrock_account_id):
        return "platform_account_unconfigured"
    return None


def _adopt_raised_ceiling(cycle: ModelProbeCycle, settings: Settings, now: datetime) -> None:
    """Let an active cycle follow a *raised* operator ceiling (#7975).

    The row froze ``max_slots``/``budget_usd`` when the day's first claim created
    it, so a budget raised mid-day (BG_MODEL_PROBE_* come from the rendered
    ConfigMap, never from a caller) had no effect until the next UTC date. Only
    raise: existing reservations stay valid, and callers still cannot manufacture
    envelopes because the values are Settings, not request input.
    """
    changed = False
    if settings.model_probe_max_slots_per_cycle > cycle.max_slots:
        cycle.max_slots = settings.model_probe_max_slots_per_cycle
        changed = True
    if settings.model_probe_budget_usd_per_cycle > cycle.budget_usd:
        cycle.budget_usd = settings.model_probe_budget_usd_per_cycle
        changed = True
    if changed:
        cycle.updated_at = now


def _cycle_key(now: datetime) -> str:
    # All trigger types share the same daily spend envelope. Otherwise repeated
    # `manual` claims could manufacture new cycles and bypass the ceiling.
    manifest_fingerprint = hashlib.sha256(json.dumps(request_shape_manifest(), sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    return f"{now.date().isoformat()}:{manifest_fingerprint}"


async def _lock_cycle_namespace(db: AsyncSession, cycle_key: str) -> None:
    """Serialize absent-row creation on Postgres; row locks handle later claims."""
    bind = db.get_bind()
    if bind.dialect.name == "postgresql":
        await db.execute(text("SELECT pg_advisory_xact_lock(hashtext(:key))"), {"key": cycle_key})


async def _expire_leases(db: AsyncSession, now: datetime) -> None:
    rows = (
        await db.scalars(
            select(ModelProbeSlot)
            .where(
                ModelProbeSlot.status.in_(("reserved", "started")),
                ModelProbeSlot.lease_expires_at <= now,
            )
            .with_for_update()
        )
    ).all()
    for slot in rows:
        if slot.status == "started":
            # Never return a started target to the candidate pool: provider spend
            # may have happened even when the worker died before completion.
            slot.status = "indeterminate"
            slot.indeterminate_reason = "started_slot_lease_expired"
        else:
            slot.status = "expired"
            slot_cycle = await db.get(ModelProbeCycle, slot.cycle_id)
            if slot_cycle is not None:
                slot_cycle.reserved_usd -= slot.reserved_budget_usd
                slot_cycle.updated_at = now
        slot.updated_at = now


@dataclass(frozen=True)
class ProbeProfile:
    canonical_model_id: str
    compatibility_class: str
    harness_contract_revision: str
    digest: str | None


def _probe_profiles(task_persona: str | None, native_persona: str | None = None, task_input_transport: str | None = None):
    if native_persona is not None:
        return tuple(
            ProbeProfile(model.canonical_model_id, "codex-sdk", NATIVE_PROBE_REVISION, digest)
            for model in PLATFORM_MODEL_CATALOGUE
            if model.compatibility_class == "codex-sdk" and (digest := native_request_shape(native_persona, model.canonical_model_id))
        )
    if task_persona is not None:
        profile = TASK_PERSONAS[task_persona]
        if task_input_transport:
            from src.agentauth.task_model_input import TASK_MODEL_INPUT_REQUEST_SHAPE, TASK_MODEL_INPUT_REVISION

            return tuple(
                ProbeProfile(model.canonical_model_id, "codex-sdk", TASK_MODEL_INPUT_REVISION, TASK_MODEL_INPUT_REQUEST_SHAPE)
                for model in PLATFORM_MODEL_CATALOGUE
                if model.compatibility_class == "codex-sdk"
            )
        return tuple(
            ProbeProfile(model.canonical_model_id, profile.compatibility_class, profile.harness_contract_revision, profile.request_shape_sha256)
            for model in PLATFORM_MODEL_CATALOGUE
            if model.compatibility_class == ("codex-sdk" if profile.compatibility_class == "codex-sdk" else "claude-agent-sdk")
        )
    return tuple(
        ProbeProfile(
            model.canonical_model_id, model.compatibility_class, model.harness_contract_revision, expected_request_shape(model.canonical_model_id)
        )
        for model in PLATFORM_MODEL_CATALOGUE
    )


async def supervisor_model_ids(db: AsyncSession) -> set[str]:
    """Default and active flow-owner choices, rechecked before credentials."""
    from src.orchestration.models import OrchestrationFlow
    from src.orchestration.supervisor_models import FlowSupervisor
    from src.shared.models.persona_models import PersonaModelPreference, PersonaPlatformDefault

    default = await db.get(PersonaPlatformDefault, "agent-task-flow-supervisor")
    selected = set(
        await db.scalars(
            select(PersonaModelPreference.canonical_model_id)
            .join(
                FlowSupervisor,
                (FlowSupervisor.org_id == PersonaModelPreference.org_id) & (FlowSupervisor.owner_id == PersonaModelPreference.principal_id),
            )
            .join(
                OrchestrationFlow,
                (OrchestrationFlow.id == FlowSupervisor.flow_id) & (OrchestrationFlow.org_id == FlowSupervisor.org_id),
            )
            .where(
                PersonaModelPreference.persona_key == "agent-task-flow-supervisor",
                PersonaModelPreference.principal_kind == "human",
                FlowSupervisor.enabled.is_(True),
                OrchestrationFlow.execution_paused.is_(False),
                OrchestrationFlow.archived_at.is_(None),
            )
            .distinct()
        )
    )
    if default and default.canonical_model_id:
        selected.add(default.canonical_model_id)
    return selected


async def claim_probe(
    db: AsyncSession,
    *,
    trigger: Trigger = "scheduled",
    task_persona: str | None = None,
    native_persona: str | None = None,
    native_model: str | None = None,
    claude_model: str | None = None,
    task_input_transport: str | None = None,
) -> ClaimResult:
    """Atomically reserve a Gateway-selected destination/model and worst-case spend."""
    if claude_model is not None and (
        native_persona is not None
        or native_model is not None
        or task_persona is not None
        or task_input_transport is not None
        or expected_request_shape(claude_model) is None
    ):
        raise ProbeConflictError("unknown_claude_model", "Choose one registered Claude SDK model without another probe profile")
    if task_persona is not None and task_persona not in TASK_PERSONAS:
        raise ProbeConflictError("unknown_task_persona", "Unknown Task probe profile")
    if task_persona is not None and TASK_PERSONAS[task_persona].compatibility_class not in {"anthropic_messages", "codex-sdk"}:
        raise ProbeConflictError("unsupported_task_probe_transport", "Task probe worker does not support this transport")
    if native_persona is not None and (native_persona not in NATIVE_PROBE_PERSONAS or task_persona is not None):
        raise ProbeConflictError("unknown_native_persona", "Choose one registered native probe profile")
    if native_model is not None and (native_persona is None or native_request_shape(native_persona, native_model) is None):
        raise ProbeConflictError("unknown_native_model", "Choose one registered model for the native persona")
    if task_input_transport is not None and (
        task_input_transport != "chunked-v1" or task_persona is None or TASK_PERSONAS[task_persona].compatibility_class != "codex-sdk"
    ):
        raise ProbeConflictError("unsupported_task_input_transport", "Chunked input requires a registered Codex Task persona")
    settings = get_settings()
    if reason := _configuration_reason(settings):
        return ClaimResult(claimed=False, reason=reason)

    now = datetime.now(UTC)
    cycle_key = _cycle_key(now)
    await _lock_cycle_namespace(db, cycle_key)
    cycle = await db.scalar(select(ModelProbeCycle).where(ModelProbeCycle.cycle_key == cycle_key).with_for_update())
    if cycle is None:
        cycle = ModelProbeCycle(
            id=str(uuid.uuid4()),
            cycle_key=cycle_key,
            trigger=trigger,
            status="active",
            max_slots=settings.model_probe_max_slots_per_cycle,
            budget_usd=settings.model_probe_budget_usd_per_cycle,
            reserved_usd=Decimal("0"),
            started_usd=Decimal("0"),
            created_at=now,
            expires_at=now + timedelta(hours=settings.model_probe_cycle_ttl_hours),
            updated_at=now,
        )
        db.add(cycle)
        await db.flush()
    elif cycle.status != "active" or _utc(cycle.expires_at) <= now:
        if cycle.status == "active":
            cycle.status = "expired"
            cycle.updated_at = now
        await db.commit()
        return ClaimResult(claimed=False, reason="cycle_budget_exhausted")
    else:
        _adopt_raised_ceiling(cycle, settings, now)

    await _expire_leases(db, now)
    slot_count = await db.scalar(
        select(func.count())
        .select_from(ModelProbeSlot)
        .where(
            ModelProbeSlot.cycle_id == cycle.id,
            ModelProbeSlot.status.in_(("reserved", "started", "completed", "indeterminate")),
        )
    )
    attempt_budget = settings.model_probe_max_budget_usd_per_attempt
    if (slot_count or 0) >= cycle.max_slots or cycle.reserved_usd + attempt_budget > cycle.budget_usd:
        await db.commit()
        return ClaimResult(claimed=False, reason="cycle_budget_exhausted")

    destinations = (
        await db.scalars(
            select(BedrockDestinationRegistry)
            .where(
                # Customer probing needs its own consent contract. This rollout
                # may qualify only the operator's configured platform account.
                BedrockDestinationRegistry.account_id == settings.platform_bedrock_account_id,
                BedrockDestinationRegistry.is_platform_registered.is_(True),
                BedrockDestinationRegistry.owner_org_id.is_(None),
                BedrockDestinationRegistry.credential_id.is_(None),
            )
            .order_by(BedrockDestinationRegistry.account_id, BedrockDestinationRegistry.region, BedrockDestinationRegistry.id)
        )
    ).all()

    profiles = _probe_profiles(task_persona, native_persona, task_input_transport)
    if task_persona == "agent-task-flow-supervisor":
        from src.shared.models.persona_models import PersonaPlatformDefault

        # Qualify configured supervisor choices, not every compatible catalogue
        # model. Unused preferences must not consume the bounded shared cycle.
        selected = await supervisor_model_ids(db)
        profiles = tuple(model for model in profiles if model.canonical_model_id in selected)
        default = await db.get(PersonaPlatformDefault, task_persona)
        default_model = default.canonical_model_id if default else None

    candidates = [(destination, model) for destination in destinations for model in profiles]
    if task_persona == "agent-task-flow-supervisor":
        # The initial bounded installer slot must prove the platform default in
        # its configured region before servicing other active owner choices.
        candidates.sort(key=lambda pair: (pair[1].canonical_model_id != default_model, pair[0].region != settings.aws_region))

    candidate: tuple[BedrockDestinationRegistry, object] | None = None
    for destination, model in candidates:
        dedicated = is_dedicated_probe_destination(destination)
        supervisor_profile = task_persona == "agent-task-flow-supervisor"
        explicit_profile = native_persona is not None or claude_model is not None or supervisor_profile
        if dedicated and supervisor_profile and destination.region not in {"us-east-1", "us-east-2", "us-west-2"}:
            continue
        if dedicated and not explicit_profile:
            continue
        if not destination.is_usable_for_routing and not (explicit_profile and is_pending_probe_destination(destination)):
            continue
        if not destination.is_usable_for_routing and destination.region not in {"us-east-1", "us-east-2", "us-west-2"}:
            continue
        if claude_model is not None and model.canonical_model_id != claude_model:
            continue
        if native_model is not None and model.canonical_model_id != native_model:
            continue
        if dedicated and claude_model is None and not supervisor_profile and not model.canonical_model_id.startswith("openai.gpt-6-"):
            continue
        if settings.model_probe_model_allowlist and model.canonical_model_id not in settings.model_probe_model_allowlist:
            continue
        expected_digest = model.digest
        if expected_digest is None:
            continue
        paid_or_live_attempt = await db.scalar(
            select(ModelProbeSlot.id).where(
                ModelProbeSlot.destination_id == destination.id,
                ModelProbeSlot.canonical_model_id == model.canonical_model_id,
                ModelProbeSlot.compatibility_class == model.compatibility_class,
                ModelProbeSlot.harness_contract_revision == model.harness_contract_revision,
                ModelProbeSlot.expected_request_shape_sha256 == expected_digest,
                or_(
                    ModelProbeSlot.status.in_(("started", "indeterminate")),
                    ((ModelProbeSlot.status == "reserved") & (ModelProbeSlot.lease_expires_at > now)),
                ),
            )
        )
        if paid_or_live_attempt:
            continue
        already_slotted = await db.scalar(
            select(ModelProbeSlot.id).where(
                ModelProbeSlot.cycle_id == cycle.id,
                ModelProbeSlot.destination_id == destination.id,
                ModelProbeSlot.canonical_model_id == model.canonical_model_id,
                ModelProbeSlot.compatibility_class == model.compatibility_class,
                ModelProbeSlot.harness_contract_revision == model.harness_contract_revision,
                ModelProbeSlot.expected_request_shape_sha256 == expected_digest,
            )
        )
        if already_slotted:
            continue
        evidence = await db.get(
            ModelInvocabilityEvidence,
            (
                destination.account_id,
                destination.region,
                model.canonical_model_id,
                model.compatibility_class,
                model.harness_contract_revision,
                expected_digest,
            ),
        )
        if evidence is not None:
            # Renew proven evidence ahead of expiry. The 30-hour cap also
            # covers daily schedules with a configured 48-hour proof TTL.
            # Failed evidence retains its existing retry cooldown. Admission
            # still requires unexpired proof; this only schedules real probes.
            renew_ahead = timedelta(hours=min(30, settings.model_probe_evidence_ttl_hours * 0.75))
            due_at = _utc(evidence.expires_at) - (renew_ahead if evidence.outcome == "proven" else timedelta())
            if due_at > now:
                continue
        candidate = (destination, model)
        break

    if candidate is None:
        await db.commit()
        return ClaimResult(claimed=False, reason="no_candidates")

    destination, model = candidate
    expected_digest = model.digest
    if expected_digest is None:  # guarded in the candidate loop; fail closed if the manifest changes mid-call
        await db.rollback()
        return ClaimResult(claimed=False, reason="no_candidates")
    lease_token = secrets.token_urlsafe(32)
    slot = ModelProbeSlot(
        id=str(uuid.uuid4()),
        cycle_id=cycle.id,
        destination_id=destination.id,
        account_id=destination.account_id,
        region=destination.region,
        canonical_model_id=model.canonical_model_id,
        compatibility_class=model.compatibility_class,
        harness_contract_revision=model.harness_contract_revision,
        expected_request_shape_sha256=expected_digest,
        reserved_budget_usd=attempt_budget,
        status="reserved",
        reserved_at=now,
        lease_expires_at=now + timedelta(seconds=max(settings.model_probe_slot_ttl_seconds, settings.model_probe_timeout_seconds + 30)),
        lease_token_sha256=_lease_token_sha256(lease_token),
        paid_attempt_started_at=None,
        completed_at=None,
        outcome=None,
        observed_request_shape_sha256=None,
        provider_request_id=None,
        error_code=None,
        completion_fingerprint=None,
        indeterminate_reason=None,
        updated_at=now,
    )
    db.add(slot)
    cycle.reserved_usd += attempt_budget
    cycle.updated_at = now
    await db.commit()
    return ClaimResult(claimed=True, slot=slot, lease_token=lease_token)


async def start_probe(
    db: AsyncSession,
    *,
    slot_id: str,
    lease_token: str,
    request_shape_sha256: str,
) -> StartedProbe:
    """Durably mark the paid attempt before releasing destination credentials."""
    now = datetime.now(UTC)
    slot = await db.scalar(select(ModelProbeSlot).where(ModelProbeSlot.id == slot_id).with_for_update())
    if slot is None:
        raise ProbeConflictError("slot_not_found", "Probe slot does not exist")
    _verify_lease_token(slot, lease_token)
    if slot.status != "reserved":
        raise ProbeConflictError("slot_not_reserved", f"Probe slot is {slot.status}, not reserved")
    settings = get_settings()
    if reason := _configuration_reason(settings):
        raise ProbeConflictError(reason, "Probe admission is currently unavailable")
    if settings.model_probe_model_allowlist and slot.canonical_model_id not in settings.model_probe_model_allowlist:
        raise ProbeConflictError("probe_model_not_permitted", "Probe model is outside the configured qualification scope")
    await routing_revisions.serialize_writes(db)
    destination = await db.scalar(
        select(BedrockDestinationRegistry)
        .where(
            BedrockDestinationRegistry.id == slot.destination_id,
        )
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    dedicated_native = (
        destination is not None
        and is_dedicated_probe_destination(destination)
        and slot.region in {"us-east-1", "us-east-2", "us-west-2"}
        and slot.compatibility_class == "codex-sdk"
        and slot.harness_contract_revision == NATIVE_PROBE_REVISION
        and slot.canonical_model_id.startswith("openai.gpt-6-")
        and any(native_request_shape(persona, slot.canonical_model_id) == slot.expected_request_shape_sha256 for persona in NATIVE_PROBE_PERSONAS)
    )
    dedicated_claude = (
        destination is not None
        and is_dedicated_probe_destination(destination)
        and slot.region in {"us-east-1", "us-east-2", "us-west-2"}
        and is_claude_probe_slot(slot)
    )
    dedicated_supervisor = (
        destination is not None
        and is_dedicated_probe_destination(destination)
        and slot.region in {"us-east-1", "us-east-2", "us-west-2"}
        and is_supervisor_probe_slot(slot)
        and slot.canonical_model_id in await supervisor_model_ids(db)
    )
    dedicated_profile = dedicated_native or dedicated_claude or dedicated_supervisor
    if (
        destination is None
        or slot.account_id != settings.platform_bedrock_account_id
        or destination.account_id != slot.account_id
        or destination.region != slot.region
        or not destination.is_platform_registered
        or destination.owner_org_id is not None
        or destination.credential_id is not None
        or (is_dedicated_probe_destination(destination) and not dedicated_profile)
        or (not destination.is_usable_for_routing and not (dedicated_profile and is_pending_probe_destination(destination)))
    ):
        raise ProbeConflictError("probe_destination_not_permitted", "Probe destination is not an admitted platform destination")
    if not re.fullmatch(r"[a-z0-9-]+", slot.region):
        raise ProbeConflictError("probe_region_invalid", "Probe region is malformed")
    if _utc(slot.lease_expires_at) <= now:
        slot.status = "expired"
        slot.updated_at = now
        cycle = await db.get(ModelProbeCycle, slot.cycle_id)
        if cycle is not None:
            cycle.reserved_usd -= slot.reserved_budget_usd
            cycle.updated_at = now
        await db.commit()
        raise ProbeConflictError("slot_expired", "Probe slot lease expired before start")
    if request_shape_sha256 != slot.expected_request_shape_sha256:
        raise ProbeConflictError("request_shape_mismatch", "Worker manifest does not match the admitted request shape")

    slot.status = "started"
    slot.paid_attempt_started_at = now
    slot.updated_at = now
    cycle = await db.scalar(select(ModelProbeCycle).where(ModelProbeCycle.id == slot.cycle_id).with_for_update())
    if cycle is None:
        raise ProbeConflictError("cycle_not_found", "Probe cycle no longer exists")
    cycle.started_usd += slot.reserved_budget_usd
    cycle.updated_at = now
    # This commit is deliberately before credential minting. Once credentials
    # can leave the Gateway, a crash must be treated as potentially paid.
    await db.commit()

    if dedicated_profile:
        credentials = await bootstrap_probe_credentials(destination, slot)
        return StartedProbe(slot=slot, credentials=credentials)
    credentials = await bedrock_destination_signer.get_credentials(
        db,
        BedrockTarget(
            account_id=slot.account_id,
            rung="org",
            destination_id=slot.destination_id,
            region=slot.region,
        ),
        user_id="model-invocability-probe",
    )
    return StartedProbe(slot=slot, credentials=credentials)


def _completion_fingerprint(*, outcome: Outcome, request_shape_sha256: str, provider_request_id: str | None, error_code: str | None) -> str:
    payload = json.dumps(
        {
            "error_code": error_code,
            "outcome": outcome,
            "provider_request_id": provider_request_id,
            "request_shape_sha256": request_shape_sha256,
        },
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(payload.encode()).hexdigest()


async def complete_probe(
    db: AsyncSession,
    *,
    slot_id: str,
    lease_token: str,
    outcome: Outcome,
    request_shape_sha256: str,
    provider_request_id: str | None,
    error_code: str | None,
) -> CompletionResult:
    """Complete a started slot and upsert evidence using its immutable exact key."""
    now = datetime.now(UTC)
    fingerprint = _completion_fingerprint(
        outcome=outcome,
        request_shape_sha256=request_shape_sha256,
        provider_request_id=provider_request_id,
        error_code=error_code,
    )
    slot = await db.scalar(select(ModelProbeSlot).where(ModelProbeSlot.id == slot_id).with_for_update())
    if slot is None:
        raise ProbeConflictError("slot_not_found", "Probe slot does not exist")
    _verify_lease_token(slot, lease_token)
    if slot.status == "completed":
        if slot.completion_fingerprint != fingerprint:
            raise ProbeConflictError("conflicting_completion", "Slot was already completed with different evidence")
        return CompletionResult(
            slot=slot,
            evidence_recorded=not (slot.error_code or "").startswith("no_request_emitted"),
        )
    if slot.status != "started":
        raise ProbeConflictError("slot_not_started", f"Probe slot is {slot.status}, not started")
    if _utc(slot.lease_expires_at) <= now:
        slot.status = "indeterminate"
        slot.indeterminate_reason = "started_slot_lease_expired"
        slot.updated_at = now
        await db.commit()
        raise ProbeConflictError("slot_indeterminate", "Started slot expired; it will not be retried automatically")
    if outcome == "proven" and not provider_request_id:
        raise ProbeConflictError("provider_request_id_required", "Proven evidence requires a provider request ID")
    if request_shape_sha256 != slot.expected_request_shape_sha256 and outcome != "error":
        raise ProbeConflictError("request_shape_mismatch", "A shape mismatch can only be recorded as an error")

    no_request_emitted = outcome == "error" and bool(error_code) and error_code.startswith("no_request_emitted")
    if no_request_emitted:
        # The SDK never reached the capture proxy. The supplied digest is only
        # the manifest expectation, not an observation, so it must not become
        # invocability evidence of any outcome.
        slot.status = "completed"
        slot.completed_at = now
        slot.outcome = outcome
        slot.observed_request_shape_sha256 = None
        slot.provider_request_id = None
        slot.error_code = error_code
        slot.completion_fingerprint = fingerprint
        slot.updated_at = now
        await db.commit()
        return CompletionResult(slot=slot, evidence_recorded=False)

    key = (
        slot.account_id,
        slot.region,
        slot.canonical_model_id,
        slot.compatibility_class,
        slot.harness_contract_revision,
        request_shape_sha256,
    )
    evidence = await db.get(ModelInvocabilityEvidence, key)
    if outcome == "proven":
        await routing_revisions.serialize_writes(db)
        destination = await db.scalar(
            select(BedrockDestinationRegistry)
            .where(
                BedrockDestinationRegistry.id == slot.destination_id,
            )
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if (
            destination is None
            or destination.account_id != slot.account_id
            or destination.region != slot.region
            or slot.account_id != get_settings().platform_bedrock_account_id
            or not destination.is_platform_registered
            or destination.owner_org_id is not None
            or destination.credential_id is not None
            or slot.paid_attempt_started_at is None
            or _utc(destination.updated_at) > _utc(slot.paid_attempt_started_at)
        ):
            raise ProbeConflictError("probe_destination_changed", "Destination changed during qualification; paid spend remains reserved")
        if is_pending_probe_destination(destination):
            destination.routing_capable = True
            destination.verified_at = now
            destination.updated_at = now
    expires_at = now + timedelta(hours=get_settings().model_probe_evidence_ttl_hours)
    if evidence is None:
        evidence = ModelInvocabilityEvidence(
            account_id=slot.account_id,
            region=slot.region,
            canonical_model_id=slot.canonical_model_id,
            compatibility_class=slot.compatibility_class,
            harness_contract_revision=slot.harness_contract_revision,
            request_shape_sha256=request_shape_sha256,
            outcome=outcome,
            error_code=error_code,
            provider_request_id=provider_request_id,
            verified_at=now,
            expires_at=expires_at,
            updated_at=now,
        )
        db.add(evidence)
    else:
        evidence.outcome = outcome
        evidence.error_code = error_code
        evidence.provider_request_id = provider_request_id
        evidence.verified_at = now
        evidence.expires_at = expires_at
        evidence.updated_at = now

    slot.status = "completed"
    slot.completed_at = now
    slot.outcome = outcome
    slot.observed_request_shape_sha256 = request_shape_sha256
    slot.provider_request_id = provider_request_id
    slot.error_code = error_code
    slot.completion_fingerprint = fingerprint
    slot.updated_at = now
    await db.commit()
    return CompletionResult(slot=slot, evidence_recorded=True)
