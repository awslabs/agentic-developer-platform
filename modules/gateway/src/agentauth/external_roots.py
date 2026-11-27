"""Protected model-policy roots from explicitly registered ingress identities.

Workers cannot call this surface. A producer's STS proof covers the entire
request digest, and deployment-owned bindings restrict the producer to a source
and tenant. Human ownership is resolved in the tenant's canonical directory:
chat subjects through the same current tenant-membership rule chat authorization
uses, GitLab subjects through the Product home and current team membership. The returned
envelope is final: its digest is persisted before publication.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
from datetime import UTC, datetime, timedelta
from typing import Literal

from botocore.exceptions import BotoCoreError, ClientError
from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.concurrency import run_in_threadpool

from src.agentauth.bootstrap import BootstrapRefusedError, BootstrapStore, envelope_digest
from src.agentauth.chat_authority import tenant_member_principal, tenant_member_user
from src.agentauth.chat_capability import ChatAuthorizationRefusedError
from src.agentauth.grants import AgentAction, AuthorityReference, DelegatedGrant, TargetRelationship
from src.agentauth.model_policy import ModelPolicyError, canonical_json, ensure_snapshot_report_only, registered_compatibility_class
from src.agentauth.root_bindings import RootBinding, root_bindings
from src.agentauth.store import AuthorityStoreError
from src.agentauth.work_routes import PROOF_HEADER, verify_producer
from src.shared.database import get_db
from src.shared.identity.workspaces import primary_team_for_workspace

logger = logging.getLogger("bedrockgateway.agentauth.external_roots")


class RootAdmission(BaseModel):
    model_config = ConfigDict(extra="forbid")
    source: Literal["chat", "gitlab"]
    envelope: dict
    # Chat supplies its authenticated subject, GitLab its immutable numeric ID.
    subject: str = Field(min_length=1, max_length=255)
    instance: str = ""
    project_id: int = Field(default=0, ge=0)


def root_store() -> BootstrapStore:
    import boto3

    table = os.environ.get("AGENT_AUTHORITY_TABLE")
    if not table:
        raise HTTPException(503, "model root registration unavailable")
    return BootstrapStore(table_name=table, dynamodb_client=boto3.client("dynamodb"))


async def canonical_human(session: AsyncSession, binding: RootBinding, subject: str) -> str:
    if binding.source == "chat":
        # WebSocket/Slack ingestion already authenticated and resolved this
        # subject (the token's Cognito sub). There is no username or arbitrary
        # external-ID fallback. The tenant is the chat workspace claim, which a
        # GitHub-login human holds through tenant membership rather than their own
        # users.org_id. The Cognito-index canonical row is a login identity, not a
        # tenant principal: for a person with several users rows (#8011) it is the
        # home-org row with no team in this tenant, so the launch binds the
        # tenant's member row for the same person instead (one rule, shared by the
        # delivery, the snapshot, the owner ledger and the hierarchy lookup).
        try:
            member = await tenant_member_principal(session, binding.tenant_id, subject)
        except ChatAuthorizationRefusedError as refusal:
            logger.warning("Chat root principal refused", extra={"tenant_id": binding.tenant_id, "subject": subject, "reason": str(refusal)})
            raise HTTPException(403, str(refusal)) from None
        if member.id != subject and member.cognito_sub != subject:
            logger.info(
                "Chat root bound to the tenant member row",
                extra={"tenant_id": binding.tenant_id, "subject": subject, "member_id": member.id},
            )
        return member.id
    raise HTTPException(403, "GitLab roots require Product admission")


async def canonical_team(session: AsyncSession, binding: RootBinding, human_id: str) -> str:
    """The team the chat launch will carry, derived exactly as ``admit_chat`` does.

    The intake envelope's ``team_id`` belongs to the session principal's user row,
    which for a human with duplicate rows is not the canonical member; registering
    it would refuse every invoke and finalize against the admitted launch.
    """
    user = await tenant_member_user(session, binding.tenant_id, human_id)
    if user is None:
        raise HTTPException(403, "model root refused")
    team = await primary_team_for_workspace(session, user, binding.tenant_id)
    return team.id if team else ""


def restore_repository_context(envelope, execution):
    """Use the first sealed advisory snapshot; old dispatches had no field."""
    encoded = execution.get("repository_context", {}).get("S")
    envelope.pop("repository_context", None)
    if encoded is not None:
        if not isinstance(encoded, str) or len(encoded.encode()) > 16384:
            raise BootstrapRefusedError("repository context snapshot invalid")
        context = json.loads(encoded)
        if not isinstance(context, dict) or context.get("schema_version") != 1:
            raise BootstrapRefusedError("repository context snapshot invalid")
        if context.get("status") == "resolved" and (
            context.get("product", {}).get("id") != envelope.get("product_id") or context.get("project", {}).get("id") != envelope.get("project_id")
        ):
            raise BootstrapRefusedError("repository context attribution changed")
        envelope["repository_context"] = context


async def enrich_gitlab_context(envelope, context, store):
    """Optional metadata read after Product admission, before protected sealing."""
    from src.agentauth.repository_context_routes import planning_context

    envelope.pop("repository_context", None)
    original = await run_in_threadpool(store._read, f"TENANT#{envelope['tenant_id']}", f"EXEC#{envelope['message_id']}")
    if original is not None:
        restore_repository_context(envelope, original)
        return
    source = {
        "provider": "gitlab",
        "instance": context["instance"],
        "repository_id": context["project_id"],
        "repository": context["repo"],
        "issue": context["issue"],
    }
    try:
        # The protected GitLab transport allows 12s. Keep this optional read
        # within 4s, with its own database session so failures cannot poison the
        # required admission/attribution transaction.
        async with asyncio.timeout(4):
            result = await planning_context(
                tenant_id=envelope["tenant_id"],
                human_id=context["human_id"],
                source=source,
                admitted_project={
                    "product_id": context["product_id"],
                    "project_id": context["adp_project_id"],
                    "relationship_revision": context["relationship_revision"],
                },
            )
    except Exception:
        result = {"schema_version": 1, "status": "unavailable", "source": source, "choices": []}
    envelope["repository_context"] = result


def provision_root(
    store: BootstrapStore,
    envelope: dict,
    *,
    source: str,
    human_id: str,
    team_id: str,
    now: datetime,
    service_identity: str | None = None,
    gitlab_context: dict | None = None,
    _context_retry: bool = True,
) -> None:
    """Model authority, with bounded child dispatch only for registered GitLab PM.

    ``human_id`` and ``team_id`` are the canonical owner tuple admission will bind
    (``tenant_member_user`` + ``primary_team_for_workspace``), never the intake
    principal's own row or team from the envelope.
    """
    invocation, tenant = envelope["message_id"], envelope["tenant_id"]
    if source == "gitlab":
        original = store._read(f"TENANT#{tenant}", f"EXEC#{invocation}")
        if original is not None:
            restore_repository_context(envelope, original)
    repo = envelope["source_ref"]["repo"]
    created = datetime.fromisoformat(envelope["arrived_at"].replace("Z", "+00:00"))
    if created.tzinfo is None or created > now + timedelta(seconds=30):
        raise BootstrapRefusedError("stale root event")
    if created < now - timedelta(minutes=15):
        from src.agentauth.chat_pending_registration import retained_registration_matches

        if source != "chat" or not retained_registration_matches(envelope, human_id, created, now):
            raise BootstrapRefusedError("stale root event")
    expiry = created + timedelta(hours=2)
    reference = f"{source}-event:{envelope_digest(envelope)}"
    kind = "service_policy" if service_identity else f"{source}_event"
    authority = {
        "pk": {"S": f"TENANT#{tenant}"},
        "sk": {"S": f"AUTHORITY#{reference}"},
        "authority_kind": {"S": kind},
        "human_id": {"S": human_id},
        "actor_kind": {"S": "human"},
        "status": {"S": "active"},
        "expires_at": {"S": expiry.strftime("%Y-%m-%dT%H:%M:%SZ")},
    }
    if service_identity:
        authority["service_identity"] = {"S": service_identity}
    try:
        store.client.put_item(TableName=store.table, Item=authority, ConditionExpression="attribute_not_exists(pk)")
    except (ClientError, BotoCoreError):
        if store._read(f"TENANT#{tenant}", f"AUTHORITY#{reference}") != authority:
            raise BootstrapRefusedError("root authority unavailable") from None
    gitlab_pm = source == "gitlab" and gitlab_context is not None and envelope["persona"] == "agent-codex-pm"
    grant = DelegatedGrant(
        grant_id=f"root-{invocation}",
        tenant_id=tenant,
        principal=f"{invocation}#1",
        authority=AuthorityReference(kind, reference, human_id, tenant),
        allowed_actions=frozenset({AgentAction.MONITOR, AgentAction.DISPATCH} if gitlab_pm else {AgentAction.MONITOR}),
        target_relationships=frozenset({TargetRelationship.SELF, TargetRelationship.DESCENDANT} if gitlab_pm else {TargetRelationship.SELF}),
        delegable_actions=frozenset({AgentAction.MONITOR}) if gitlab_pm else frozenset(),
        max_dispatch_concurrency=2 if gitlab_pm else 0,
        max_chain_depth=1 if gitlab_pm else 0,
        repo_scope=frozenset({repo}),
        flow_id=invocation,
        expires_at=expiry,
    )
    metadata = {}
    retained_chat_input = None
    if source == "chat" and "message" in envelope and os.environ.get("ADP_CHAT_DATA_ENABLED") == "true":
        from src.agentauth.chat_admission import retention_seconds
        from src.agentauth.chat_capability import ChatAuthorizationUnavailableError
        from src.agentauth.chat_delivery import protected_delivery
        from src.agentauth.chat_user_turn import protected_user_turn
        from src.orchestration.intake_wiring import _get_context_table

        input_table = _get_context_table()
        try:
            input_expiry = min(int(expiry.timestamp()), int(created.timestamp()) + retention_seconds())
        except ChatAuthorizationUnavailableError:
            raise BootstrapRefusedError("retained chat input unavailable") from None
        if input_table is None or (input_expiry <= int(now.timestamp()) and store._read(f"INVOCATION#{invocation}", "DISPATCH") is None):
            raise BootstrapRefusedError("retained chat input unavailable")
        metadata["chat_user_turn"], input_item = protected_user_turn(envelope, human_id=human_id, expires_at=input_expiry)
        delivery = protected_delivery(envelope, human_id, team_id)
        if delivery is not None:
            metadata["chat_delivery"] = delivery
        retained_chat_input = (input_table.name, input_item)
    event_table, event_item = None, None
    if gitlab_context is not None:
        from boto3.dynamodb.types import TypeSerializer

        metadata["gitlab_binding"] = {"S": canonical_json(gitlab_context).decode()}
        metadata["provider"] = {"S": "gitlab"}
        metadata["provider_instance"] = {"S": gitlab_context["instance"]}
        metadata["provider_repository_id"] = {"N": str(gitlab_context["project_id"])}
        metadata["issue_number"] = {"N": str(gitlab_context["issue"])}
        if "repository_context" in envelope:
            metadata["repository_context"] = {"S": canonical_json(envelope["repository_context"]).decode()}
        event_table = os.environ.get("WEBHOOK_EVENTS_TABLE")
        if not event_table:
            raise BootstrapRefusedError("GitLab Activity storage unavailable")
        target_kind = "merge_requests" if gitlab_context.get("target_kind") == "merge_request" else "issues"
        event = {
            "event_id": invocation,
            "arrived_at": envelope["arrived_at"],
            "tenant_id": tenant,
            "user_id": human_id,
            "actor_user_id": human_id,
            "actor_kind": "human",
            "channel": "gitlab",
            "status": "queued",
            "persona": envelope["persona"],
            "repo": repo,
            "issue_number": gitlab_context["issue"],
            "topic": f"{repo}#{gitlab_context['issue']}",
            "source_url": f"{gitlab_context['instance']}/{repo}/-/{target_kind}/{gitlab_context['issue']}",
            "correlation_id": invocation,
            "root_human_id": human_id,
            "is_human_rooted": True,
            "product_id": gitlab_context["product_id"],
            "project_id": gitlab_context["adp_project_id"],
            "ttl": int((created + timedelta(days=90)).timestamp()),
        }
        serializer = TypeSerializer()
        event_item = {key: serializer.serialize(value) for key, value in event.items()}
    try:
        store.provision_pending(
            envelope=envelope,
            grant=grant,
            now=now,
            execution_metadata=metadata,
            grant_metadata={
                "dispatch_personas": {"SS": ["agent-codex-developer"]},
                "max_total_dispatches": {"N": "4"},
                "work_item_issue": {"N": str(gitlab_context["issue"])},
            }
            if gitlab_pm
            else None,
            retained_chat_input=retained_chat_input,
            events_table=event_table,
            event_item=event_item,
        )
    except BootstrapRefusedError:
        # A concurrent first delivery may have won with another optional lookup
        # outcome. Retry only with its sealed context; every original digest,
        # grant and live-authority check still executes in provision_pending.
        original = store._read(f"TENANT#{tenant}", f"EXEC#{invocation}") if source == "gitlab" and _context_retry else None
        if original is None:
            raise
        before = envelope.get("repository_context")
        restore_repository_context(envelope, original)
        if before == envelope.get("repository_context"):
            raise
        provision_root(
            store,
            envelope,
            source=source,
            human_id=human_id,
            team_id=team_id,
            now=now,
            service_identity=service_identity,
            gitlab_context=gitlab_context,
            _context_retry=False,
        )


router = APIRouter(prefix="/internal/v1/agent/roots", tags=["agent-authority"])


@router.post("/admit")
async def admit_root(
    body: RootAdmission,
    request: Request,
    session: AsyncSession = Depends(get_db),
    store: BootstrapStore = Depends(root_store),
):
    if len(await request.body()) > 65536:
        raise HTTPException(413, "root request too large")
    bindings = root_bindings()
    role = await verify_producer(
        request.headers.get(PROOF_HEADER, ""),
        envelope_digest(body.model_dump(mode="json")),
        allowed_roles={binding.producer_role for binding in bindings},
    )
    envelope = dict(body.envelope)
    persona = envelope.get("persona") or envelope.get("agent_type")
    candidates = [
        binding
        for binding in bindings
        if binding.source == body.source
        and binding.producer_role == role
        and binding.instance == body.instance
        and binding.project_id == body.project_id
        and (body.source != "chat" or binding.tenant_id == envelope.get("tenant_id"))
        and persona in binding.personas
    ]
    if len(candidates) != 1:
        raise HTTPException(403, "model root refused")
    binding = candidates[0]
    try:
        compatibility = registered_compatibility_class(persona)
        if body.source == "chat" and compatibility != "claude-agent-sdk":
            raise ModelPolicyError("persona_incompatible")
        gitlab_context = None
        if body.source == "gitlab":
            from src.agentauth.gitlab_execution import admit_product

            human_id, gitlab_context = await admit_product(session, binding, body.subject, envelope)
            from src.agentauth.gitlab_model_readiness import require_gitlab_model_ready

            try:
                await require_gitlab_model_ready(session, tenant_id=binding.tenant_id, human_id=human_id, persona=persona)
            except ModelPolicyError as exc:
                raise HTTPException(
                    409, {"error": "gitlab_agent_model_unavailable", "reason": exc.reason, "setup_path": "/settings/agent-models"}
                ) from None
        else:
            human_id = await canonical_human(session, binding, body.subject)
        team_id = await canonical_team(session, binding, human_id) if body.source == "chat" else ""
        invocation = envelope["message_id"]
        if not isinstance(invocation, str) or not 1 <= len(invocation) <= 128:
            raise ValueError()
        if body.source == "chat":
            from src.agentauth.chat_user_turn import UserTurn

            UserTurn.model_validate({"message": envelope["message"], "attachments": envelope.get("attachments", [])})
            session_id = envelope["session_id"]
            if not isinstance(session_id, str) or not 1 <= len(session_id) <= 128:
                raise ValueError()
            repo = f"chat/{session_id}"
        else:
            repo = binding.repo
            if not repo:
                raise ValueError()
        envelope.update(tenant_id=binding.tenant_id, persona=persona)
        envelope["source_ref"] = {**envelope.get("source_ref", {}), "repo": repo}
        envelope["correlation"] = {"correlation_id": invocation, "root_human_id": human_id, "is_human_rooted": True}
        if body.source == "gitlab":
            envelope["channel"] = "gitlab"
            envelope["payload"] = {
                **envelope.get("payload", {}),
                "provider": "gitlab",
                "source": {
                    "instance": binding.instance,
                    "project_id": binding.project_id,
                    "project_path": binding.repo,
                    "issue_iid": gitlab_context["issue"],
                },
            }
            envelope["actor"] = {**envelope.get("actor", {}), "user_id": human_id, "org_id": binding.tenant_id, "is_bot": False}
        # A root cannot claim to inherit somebody else's snapshot or authority.
        envelope.pop("parent_principal", None)
        if body.source == "chat":
            envelope.pop("session_mode", None)
            envelope.pop("executor", None)
        mailbox = None
        owner = None
        selected_mode = "ephemeral"
        if body.source == "chat" and os.environ.get("ADP_CHAT_DATA_ENABLED") == "true":
            from src.agentauth.chat_authority import current_chat_member
            from src.agentauth.chat_capability import ChatAuthorizationRefusedError, ChatAuthorizationUnavailableError
            from src.agentauth.chat_session_mailbox import AcceptedTurn, ChatSessionMailbox
            from src.orchestration.intake_wiring import _get_context_table

            table = _get_context_table()
            if table is not None:
                mailbox = ChatSessionMailbox(table)
                owner = (binding.tenant_id, envelope.get("team_id", ""), human_id)
                try:
                    selected = await run_in_threadpool(mailbox.state, session_id=session_id, owner=owner, now=int(datetime.now(UTC).timestamp()))
                    selected_mode = selected["mode"]
                    if selected_mode == "persistent" and not await current_chat_member(session, binding.tenant_id, human_id, owner[1]):
                        raise ChatAuthorizationRefusedError("chat membership refused")
                except ChatAuthorizationRefusedError:
                    raise HTTPException(403, "chat session refused") from None
                except (ChatAuthorizationUnavailableError, BotoCoreError, ClientError):
                    raise HTTPException(503, "chat mailbox unavailable") from None
                envelope["session_mode"] = selected_mode
                # The session's executor choice rides on the persistent turn so the supervisor's
                # assignment names it ahead of the deployment default (#8115); the client cannot
                # supply one (popped above) and ephemeral envelopes stay byte-identical.
                if selected_mode == "persistent" and selected.get("executor") is not None:
                    envelope["executor"] = selected["executor"]
        if gitlab_context is not None:
            await enrich_gitlab_context(envelope, gitlab_context, store)
        await run_in_threadpool(
            provision_root,
            store,
            envelope,
            source=body.source,
            human_id=human_id,
            team_id=team_id,
            now=datetime.now(UTC),
            gitlab_context=gitlab_context,
        )
        if gitlab_context is not None:
            from src.orchestration.work_admission import admit_pending
            from src.orchestration.work_claims import WorkClaimError

            try:
                await admit_pending(store, invocation, session=session)
                await session.commit()
            except WorkClaimError as exc:
                raise HTTPException(409, exc.code) from None
        snapshot = await ensure_snapshot_report_only(session, store=store, invocation_id=invocation)
        if mailbox is not None and selected_mode == "persistent":
            try:
                await run_in_threadpool(
                    mailbox.accept,
                    session_id=session_id,
                    owner=owner,
                    turn=AcceptedTurn(turn_id=invocation, message=envelope["message"]),
                    now=int(datetime.now(UTC).timestamp()),
                    expected_mode="persistent",
                )
            except ChatAuthorizationRefusedError:
                raise HTTPException(403, "chat session refused") from None
            except (ChatAuthorizationUnavailableError, BotoCoreError, ClientError):
                raise HTTPException(503, "chat mailbox unavailable") from None
        # TS consumers hash these exact canonical bytes; reparsing arbitrary
        # metadata would lose distinctions such as Python's 1.0 spelling.
        from starlette.responses import JSONResponse

        return JSONResponse(
            {"envelope": envelope, "envelope_json": canonical_json(envelope).decode(), "model_policy_snapshot": snapshot},
            headers={"Cache-Control": "no-store"},
        )
    except HTTPException:
        raise
    except (BootstrapRefusedError, AuthorityStoreError, ModelPolicyError, ValueError, KeyError, TypeError):
        raise HTTPException(403, "model root refused") from None
