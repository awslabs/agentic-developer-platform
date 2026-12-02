"""Refuse missing native model setup before GitLab creates work or Activity."""

from datetime import UTC, datetime, timedelta

from src.admin.persona_models import catalogue_service, service
from src.admin.persona_models.catalogue_routes import resolve_effective_destination
from src.agentauth.model_policy import NATIVE_CODEX_EXECUTION_PERSONAS, ModelPolicyError, _resolve_active_allowlist_policy


async def require_gitlab_model_ready(session, *, tenant_id: str, human_id: str, persona: str) -> None:
    explanation = await service.build_explain(
        session,
        org_id=tenant_id,
        principal_kind="human",
        principal_id=human_id,
        persona_key=persona,
    )
    model = explanation.get("effective_model_id")
    if not model or explanation.get("effective_is_candidate"):
        raise ModelPolicyError("class_default_unavailable")
    policy = await _resolve_active_allowlist_policy(
        session,
        tenant_id=tenant_id,
        principal_kind="human",
        principal_id=human_id,
        expires_at=datetime.now(UTC) + timedelta(minutes=15),
    )
    account, region = await resolve_effective_destination(session, policy.context, routing_user_id=policy.routing_user_id)
    require_evidence = persona not in NATIVE_CODEX_EXECUTION_PERSONAS
    if not require_evidence and (not isinstance(account, str) or len(account) != 12 or not account.isdecimal() or not region):
        raise ModelPolicyError("destination_unavailable")
    rows = await catalogue_service.build_model_catalogue(
        session,
        persona_key=persona,
        account_id=account,
        region=region,
        principal_kind="human",
        canonical_principal_id=human_id,
        service_restriction_pattern_sets=policy.service_restriction_pattern_sets,
        policy_unavailable_reason=policy.service_policy_unavailable_reason,
        tenant_allowed_patterns=policy.tenant_patterns,
        require_evidence=require_evidence,
    )
    row = next((item for item in rows if item.canonical_model_id == model), None)
    if row is None or not row.selectable or (require_evidence and row.invocable is not True):
        raise ModelPolicyError(row.reason if row is not None and row.reason else "model_unavailable")
