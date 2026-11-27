"""Protected pending dispatch and immutable pod-to-invocation bootstrap."""

from __future__ import annotations

import hashlib
import json
import logging
import re
from datetime import UTC, datetime, timedelta

from botocore.exceptions import BotoCoreError, ClientError

from src.agentauth.execution import ExecutionRecord, ExecutionStatus
from src.agentauth.grants import AUTHORITY_PAID_DOMAIN_OPERATION, AgentAction, DelegatedGrant, GrantRefusedError, TargetRelationship
from src.agentauth.run_credential import mint_credential
from src.agentauth.store import AgentAuthorityStore, AuthorityStoreError, _deserialize_grant
from src.agentauth.workload import VerifiedPod

logger = logging.getLogger(__name__)


def envelope_digest(envelope: dict) -> str:
    return hashlib.sha256(json.dumps(envelope, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode()).hexdigest()


def _iso(now: datetime) -> str:
    return now.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _key(pk: str, sk: str) -> dict:
    return {"pk": {"S": pk}, "sk": {"S": sk}}


class BootstrapRefusedError(Exception):
    """A verified pod could not claim the requested protected dispatch."""


class BootstrapStore:
    def __init__(self, *, table_name: str, dynamodb_client) -> None:
        if not table_name:
            raise AuthorityStoreError("authority table is required")
        self.table = table_name
        self.client = dynamodb_client
        self.authority = AgentAuthorityStore(table_name=table_name, dynamodb_client=dynamodb_client)

    def _read(self, pk: str, sk: str) -> dict | None:
        try:
            return self.client.get_item(TableName=self.table, Key=_key(pk, sk), ConsistentRead=True).get("Item")
        except (ClientError, BotoCoreError):
            raise AuthorityStoreError("authority store unavailable") from None

    def _put(self, item: dict) -> dict:
        return {"Put": {"TableName": self.table, "Item": item, "ConditionExpression": "attribute_not_exists(pk)"}}

    def claim_policy_budget_initialization(self, *, tenant_id: str, flow_id: str, allow_create: bool) -> bool:
        """Persist the one-time accumulator initialization before writing Redis.

        This marker has no TTL. Redis loss must never authorize a fresh allowance
        for a flow that has already spent. A crash after claiming initialization
        leaves the flow unavailable until its usage is explicitly reconciled.
        """
        pk, sk = f"TENANT#{tenant_id}", f"POLICY_BUDGET#{flow_id}"
        if allow_create:
            try:
                self.client.put_item(
                    TableName=self.table,
                    Item={**_key(pk, sk), "flow_id": {"S": flow_id}, "kind": {"S": "policy_budget_initializer"}},
                    ConditionExpression="attribute_not_exists(pk)",
                )
                return True
            except ClientError as exc:
                if exc.response.get("Error", {}).get("Code") != "ConditionalCheckFailedException":
                    raise AuthorityStoreError("policy budget initialization unavailable") from None
            except BotoCoreError:
                raise AuthorityStoreError("policy budget initialization unavailable") from None
        marker = self._read(pk, sk)
        if not marker or marker.get("flow_id") != {"S": flow_id} or marker.get("kind") != {"S": "policy_budget_initializer"}:
            raise AuthorityStoreError("policy budget requires explicit reconciliation")
        return False

    def provision_pending(
        self,
        *,
        envelope: dict,
        grant: DelegatedGrant,
        now: datetime,
        execution_metadata: dict | None = None,
        grant_metadata: dict | None = None,
        events_table: str | None = None,
        event_item: dict | None = None,
        retained_chat_input: tuple[str, dict] | None = None,
        additional_transaction: tuple[dict, ...] = (),
        authority_item: dict | None = None,
    ) -> None:
        """Called only after the trusted ingress validates the human event.

        The authority row is provisioned by that validator, never by bootstrap.
        Repeating an identical committed dispatch is safe; a different envelope
        or grant cannot replace it. Publication happens only after this returns.
        """
        invocation_id = envelope["message_id"]
        tenant_id = envelope["tenant_id"]
        repo = envelope["source_ref"]["repo"]
        arrived_at = envelope["arrived_at"]
        if (
            not all(isinstance(v, str) and v for v in (invocation_id, tenant_id, repo, arrived_at))
            or grant.tenant_id != tenant_id
            or grant.principal != f"{invocation_id}#1"
            or repo not in grant.repo_scope
            or grant.expires_at is None
            or not grant.is_live(now)
            or grant.authority.org_id != tenant_id
        ):
            raise BootstrapRefusedError("invalid protected dispatch")
        digest = envelope_digest(envelope)
        pk = f"TENANT#{tenant_id}"
        execution = {
            **_key(pk, f"EXEC#{invocation_id}"),
            "invocation_id": {"S": invocation_id},
            "tenant_id": {"S": tenant_id},
            "current_attempt": {"N": "1"},
            "status": {"S": "pending"},
            "current_credential_epoch": {"N": "1"},
            "min_acceptable_credential_epoch": {"N": "1"},
            "repo": {"S": repo},
            "arrived_at": {"S": arrived_at},
            "persona": {"S": envelope["persona"]},
            "envelope_digest": {"S": digest},
        }
        if grant.flow_id:
            execution["flow_id"] = {"S": grant.flow_id}
        # A one-run override is protected execution metadata for this invocation
        # only.  It is deliberately outside the root policy snapshot and is not
        # copied by child dispatch, so descendants resolve their own personas.
        direct_requested = envelope.get("model_requested")
        if isinstance(direct_requested, str) and direct_requested:
            execution["direct_model_requested"] = {"S": direct_requested}
        direct_override = envelope.get("model_resolved")
        if isinstance(direct_override, str) and direct_override:
            execution["direct_model_override"] = {"S": direct_override}
        parent = envelope.get("correlation", {}).get("parent_principal")
        if parent:
            execution["parent_principal"] = {"S": parent}
        grant_item = self._grant_item(grant)
        execution_metadata = execution_metadata or {}
        grant_metadata = grant_metadata or {}
        if set(execution_metadata) - {
            "gitlab_binding",
            "provider",
            "provider_instance",
            "repository_context",
            "chat_user_turn",
            "chat_delivery",
            "issue_number",
            "installation_id",
            "chain_depth",
            "orchestration_node_id",
            "orchestration_node_attempt",
            "provider_repository_id",
            "source_revision",
            "definition_revision",
            "default_branch",
            # Issue #4529: the amendment request an AI-DLC authoring run answers.
            # Server-written by `engine.provision_authoring` and re-read on every call
            # by `validate_authoring_authority`, which is what stops an authoring run
            # re-pointing itself at a different assignment. Additive: the gate-rooted
            # dispatch path never sets it.
            "orchestration_amendment_request_id",
            "orchestration_continuation_receipt",
            "orchestration_continuation_action",
            "orchestration_review_repairs",
            "orchestration_correction_receipt",
            "parent_grant_id",
            "parent_grant_epoch",
            "domain_operation",
            "domain_observation_continuation",
        }:
            raise BootstrapRefusedError("invalid dispatch metadata")
        if set(grant_metadata) - {"dispatch_personas", "max_total_dispatches", "work_item_issue"}:
            raise BootstrapRefusedError("invalid grant metadata")
        execution.update(execution_metadata)
        grant_item.update(grant_metadata)
        lookup = {
            **_key(f"INVOCATION#{invocation_id}", "DISPATCH"),
            "tenant_id": {"S": tenant_id},
            "envelope_digest": {"S": digest},
            "grant_digest": {"S": envelope_digest(grant_item)},
            "arrived_at": {"S": arrived_at},
            "execution_metadata_digest": {"S": envelope_digest(execution_metadata)},
        }
        authority_check = self._authority_check(grant)
        if authority_item is not None:
            # Only a trusted closed domain observation may issue fresh authority
            # in the same transaction as its immutable receipt and retirement.
            # This replaces the check: DynamoDB forbids two actions on one key.
            receipt = execution_metadata.get("domain_observation_continuation", {}).get("S")
            try:
                domain = json.loads(execution_metadata.get("domain_operation", {}).get("S", "null"))
            except (TypeError, ValueError):
                domain = None
            expected_authority = {
                **_key(pk, "AUTHORITY#" + grant.authority.reference_id),
                "authority_kind": {"S": AUTHORITY_PAID_DOMAIN_OPERATION},
                "human_id": {"S": grant.authority.human_id},
                "actor_kind": {"S": "human"},
                "status": {"S": "active"},
                "expires_at": {"S": _iso(grant.expires_at)},
            }
            if (
                grant.authority.kind != AUTHORITY_PAID_DOMAIN_OPERATION
                or not isinstance(receipt, str)
                or re.fullmatch(r"[a-f0-9]{64}", receipt) is None
                or grant.authority.reference_id != "paid-domain-observation:" + receipt
                or authority_item != expected_authority
                or not isinstance(domain, dict)
                or domain.get("mode") != "recovery"
                or domain != envelope.get("domain_operation")
                or grant.allowed_actions != frozenset({AgentAction.MONITOR})
                or grant.target_relationships != frozenset({TargetRelationship.SELF})
                or grant.repo_scope != frozenset({repo})
                or grant.delegable_actions
                or grant.target_run_ids
                or grant.flow_id
                or grant.max_dispatch_concurrency != 0
                or grant.max_chain_depth != 0
                or grant.expires_at > now + timedelta(seconds=3600)
            ):
                raise BootstrapRefusedError("invalid closed observation authority")
            authority_check = self._put(authority_item)
        transaction = [self._put(execution), self._put(grant_item), self._put(lookup), authority_check]
        # Trusted native continuation callers bind predecessor retirement and
        # their immutable receipt to this same pending-execution transaction.
        transaction.extend(additional_transaction)
        if "chat_delivery" in execution_metadata:
            from src.agentauth.chat_delivery import delivery_lookup_item

            transaction.append(self._put(delivery_lookup_item(execution_metadata, envelope, grant.authority.human_id)))
        if retained_chat_input is not None:
            input_table, input_item = retained_chat_input
            if not input_table or "chat_user_turn" not in execution_metadata:
                raise BootstrapRefusedError("invalid retained chat input")
            transaction.append({"Put": {"TableName": input_table, "Item": input_item, "ConditionExpression": "attribute_not_exists(PK)"}})
        if events_table or event_item:
            if (
                not events_table
                or not event_item
                or event_item.get("event_id") != {"S": invocation_id}
                or event_item.get("arrived_at") != {"S": arrived_at}
            ):
                raise BootstrapRefusedError("invalid dispatch event")
            transaction.append({"Put": {"TableName": events_table, "Item": event_item, "ConditionExpression": "attribute_not_exists(event_id)"}})
        try:
            self.client.transact_write_items(TransactItems=transaction)
        except (ClientError, BotoCoreError):
            existing = self._read(f"INVOCATION#{invocation_id}", "DISPATCH")
            if existing != lookup:
                raise BootstrapRefusedError("dispatch conflict or unavailable") from None
            execution = self._read(f"TENANT#{tenant_id}", f"EXEC#{invocation_id}") or {}
            if execution.get("status", {}).get("S") not in {"pending", "active"} or "abort_command_id" in execution:
                raise BootstrapRefusedError("dispatch cancelled or already terminal") from None
            # A committed retry must still have live authority before publishing.
            self.live_grant(invocation_id=invocation_id, tenant_id=tenant_id, attempt=1, now=now)

    @staticmethod
    def _grant_item(grant: DelegatedGrant) -> dict:
        item = {
            **_key(f"TENANT#{grant.tenant_id}", f"GRANT#{grant.principal}"),
            "grant_id": {"S": grant.grant_id},
            "tenant_id": {"S": grant.tenant_id},
            "principal": {"S": grant.principal},
            "authority_kind": {"S": grant.authority.kind},
            "authority_reference_id": {"S": grant.authority.reference_id},
            "authority_human_id": {"S": grant.authority.human_id},
            "authority_org_id": {"S": grant.authority.org_id},
            "revocation_epoch": {"N": str(grant.revocation_epoch)},
            "revoked": {"BOOL": grant.revoked},
            "max_dispatch_concurrency": {"N": str(grant.max_dispatch_concurrency)},
            "max_chain_depth": {"N": str(grant.max_chain_depth)},
        }
        for name in ("allowed_actions", "target_run_ids", "target_relationships", "repo_scope", "delegable_actions"):
            values = sorted(str(v) for v in getattr(grant, name))
            if values:
                item[name] = {"SS": values}
        if grant.flow_id:
            item["flow_id"] = {"S": grant.flow_id}
        if grant.expires_at is not None:
            item["expires_at"] = {"S": _iso(grant.expires_at)}
        return item

    def _authority_check(self, grant: DelegatedGrant) -> dict:
        return {
            "ConditionCheck": {
                "TableName": self.table,
                "Key": _key(f"TENANT#{grant.tenant_id}", f"AUTHORITY#{grant.authority.reference_id}"),
                "ConditionExpression": (
                    "#st = :active AND human_id = :human AND authority_kind = :kind AND (attribute_not_exists(expires_at) OR expires_at > :now)"
                ),
                "ExpressionAttributeNames": {"#st": "status"},
                "ExpressionAttributeValues": {
                    ":active": {"S": "active"},
                    ":human": {"S": grant.authority.human_id},
                    ":kind": {"S": grant.authority.kind},
                    ":now": {"S": _iso(datetime.now(UTC))},
                },
            }
        }

    def _grant_check(self, grant: DelegatedGrant, now: datetime) -> dict:
        return {
            "ConditionCheck": {
                "TableName": self.table,
                "Key": _key(f"TENANT#{grant.tenant_id}", f"GRANT#{grant.principal}"),
                "ConditionExpression": "revoked = :false AND revocation_epoch = :epoch AND expires_at > :now",
                "ExpressionAttributeValues": {":false": {"BOOL": False}, ":epoch": {"N": str(grant.revocation_epoch)}, ":now": {"S": _iso(now)}},
            }
        }

    def live_grant(
        self, *, invocation_id: str, tenant_id: str, attempt: int, now: datetime, _ancestors: frozenset[str] = frozenset()
    ) -> DelegatedGrant:
        if invocation_id in _ancestors or len(_ancestors) > 8:
            raise BootstrapRefusedError("delegation lineage refused")
        grant = self.authority.load_grant(principal=f"{invocation_id}#{attempt}", tenant_id=tenant_id)
        if (
            grant is None
            or grant.expires_at is None
            or not grant.is_live(now)
            or grant.tenant_id != tenant_id
            or grant.principal != f"{invocation_id}#{attempt}"
            or grant.authority.org_id != tenant_id
        ):
            # TEMPORARY diagnostic (2026-11-16): all four conditions below collapse
            # to the same "authority refused" message, which blocked root-causing a
            # fresh, uncontested operation's acquire->bootstrap 403 (widened from
            # domain_operation_routes.py in a prior pass, which only showed this was
            # BootstrapRefusedError("authority refused") without saying which check
            # tripped). Remove once root-caused.
            logger.warning(
                "live_grant refused (grant lookup): has_grant=%s expires_at_is_none=%s "
                "is_live=%s tenant_match=%s principal_match=%s org_match=%s "
                "looked_up_principal=%s",
                bool(grant),
                grant.expires_at is None if grant else None,
                grant.is_live(now) if grant else None,
                (grant.tenant_id == tenant_id) if grant else None,
                (grant.principal == f"{invocation_id}#{attempt}") if grant else None,
                (grant.authority.org_id == tenant_id) if grant else None,
                f"{invocation_id}#{attempt}",
            )
            raise BootstrapRefusedError("authority refused")
        authority = self._read(f"TENANT#{tenant_id}", f"AUTHORITY#{grant.authority.reference_id}")
        if (
            authority is None
            or authority.get("status") != {"S": "active"}
            or authority.get("human_id") != {"S": grant.authority.human_id}
            or authority.get("authority_kind") != {"S": grant.authority.kind}
        ):
            logger.warning(
                "live_grant refused (authority record): has_authority=%s status_active=%s human_match=%s kind_match=%s reference_id=%s",
                bool(authority),
                (authority.get("status") == {"S": "active"}) if authority else None,
                (authority.get("human_id") == {"S": grant.authority.human_id}) if authority else None,
                (authority.get("authority_kind") == {"S": grant.authority.kind}) if authority else None,
                grant.authority.reference_id,
            )
            raise BootstrapRefusedError("authority refused")
        if "expires_at" in authority:
            try:
                expires = datetime.strptime(authority["expires_at"]["S"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)
            except (KeyError, TypeError, ValueError):
                logger.warning("live_grant refused (unparseable authority expiry): raw=%s", authority.get("expires_at"))
                raise BootstrapRefusedError("authority refused") from None
            if expires <= now:
                logger.warning("live_grant refused (authority expired): expires_at=%s now=%s", expires.isoformat(), now.isoformat())
                raise BootstrapRefusedError("authority refused")
        raw_grant = self._read(f"TENANT#{tenant_id}", f"GRANT#{grant.principal}") or {}
        try:
            reread_grant = _deserialize_grant(raw_grant)
            if reread_grant != grant:
                # TEMPORARY diagnostic (2026-11-19): this re-read exists to catch a
                # grant that was revoked/superseded between the lookup above and
                # here, but it has no way to say WHAT changed -- "authority changed
                # during validation" is as uninformative as the "authority refused"
                # messages this file's other checks already stopped being. Both
                # reads use ConsistentRead=True (see store.py's _get and this
                # file's _read), so a genuine data difference between the two --
                # not eventual-consistency lag -- means something else (a retry's
                # fresh grant, a revocation) landed in the gap between them. Log
                # the exact fields that differ so a live occurrence is diagnosable
                # instead of reproduced by guesswork. Remove once root-caused.
                logger.warning(
                    "live_grant refused (authority changed during validation): "
                    "principal=%s revoked: %s->%s revocation_epoch: %s->%s "
                    "expires_at: %s->%s allowed_actions: %s->%s "
                    "delegable_actions: %s->%s target_relationships: %s->%s "
                    "repo_scope: %s->%s flow_id: %s->%s target_run_ids: %s->%s",
                    grant.principal,
                    grant.revoked,
                    reread_grant.revoked,
                    grant.revocation_epoch,
                    reread_grant.revocation_epoch,
                    grant.expires_at.isoformat() if grant.expires_at else None,
                    reread_grant.expires_at.isoformat() if reread_grant.expires_at else None,
                    sorted(grant.allowed_actions),
                    sorted(reread_grant.allowed_actions),
                    sorted(grant.delegable_actions),
                    sorted(reread_grant.delegable_actions),
                    sorted(grant.target_relationships),
                    sorted(reread_grant.target_relationships),
                    sorted(grant.repo_scope),
                    sorted(reread_grant.repo_scope),
                    grant.flow_id,
                    reread_grant.flow_id,
                    sorted(grant.target_run_ids),
                    sorted(reread_grant.target_run_ids),
                )
                raise BootstrapRefusedError("authority changed during validation")
        except (GrantRefusedError, KeyError, TypeError, ValueError) as exc:
            logger.warning(
                "live_grant refused (authority unavailable): principal=%s reread_raw_present=%s reason=%s",
                grant.principal,
                bool(raw_grant),
                repr(exc),
            )
            raise BootstrapRefusedError("authority unavailable") from None
        if "launch_authority_reference_id" in raw_grant:
            try:
                launch = self._read(f"TENANT#{tenant_id}", f"AUTHORITY#{raw_grant['launch_authority_reference_id']['S']}")
                if (
                    not launch
                    or launch.get("status") != {"S": "active"}
                    or launch.get("human_id") != raw_grant["launch_authority_human_id"]
                    or launch.get("authority_kind") != raw_grant["launch_authority_kind"]
                ):
                    logger.warning(
                        "live_grant refused (coordinator launch revoked): principal=%s has_launch=%s status_active=%s",
                        grant.principal,
                        bool(launch),
                        (launch.get("status") == {"S": "active"}) if launch else None,
                    )
                    raise BootstrapRefusedError("coordinator launch revoked")
                if "expires_at" in launch:
                    launch_expiry = datetime.strptime(launch["expires_at"]["S"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)
                    if launch_expiry <= now:
                        logger.warning(
                            "live_grant refused (coordinator launch expired): principal=%s expires_at=%s now=%s",
                            grant.principal,
                            launch_expiry.isoformat(),
                            now.isoformat(),
                        )
                        raise BootstrapRefusedError("coordinator launch expired")
            except (KeyError, TypeError, ValueError) as exc:
                logger.warning(
                    "live_grant refused (coordinator launch unavailable): principal=%s reason=%s",
                    grant.principal,
                    repr(exc),
                )
                raise BootstrapRefusedError("coordinator launch unavailable") from None
        execution = self._read(f"TENANT#{tenant_id}", f"EXEC#{invocation_id}")
        if execution and "parent_grant_id" in execution:
            try:
                parent_id, parent_attempt = execution["parent_principal"]["S"].rsplit("#", 1)
                parent = self._read(f"TENANT#{tenant_id}", f"EXEC#{parent_id}")
                if not parent or parent.get("status", {}).get("S") in {"cancelled", "revoked"} or parent.get("campaign_retirement_operation"):
                    logger.warning(
                        "live_grant refused (parent delegation refused): principal=%s parent_id=%s has_parent=%s parent_status=%s",
                        grant.principal,
                        parent_id,
                        bool(parent),
                        parent.get("status", {}).get("S") if parent else None,
                    )
                    raise BootstrapRefusedError("parent delegation refused")
                parent_grant = self.live_grant(
                    invocation_id=parent_id,
                    tenant_id=tenant_id,
                    attempt=int(parent_attempt),
                    now=now,
                    _ancestors=_ancestors | {invocation_id},
                )
                if (
                    parent_grant.grant_id != execution["parent_grant_id"]["S"]
                    or parent_grant.revocation_epoch != int(execution["parent_grant_epoch"]["N"])
                    or parent_grant.authority != grant.authority
                    or not grant.allowed_actions <= parent_grant.delegable_actions
                ):
                    logger.warning(
                        "live_grant refused (parent delegation changed): principal=%s parent_id=%s "
                        "grant_id_match=%s epoch_match=%s authority_match=%s actions_subset=%s",
                        grant.principal,
                        parent_id,
                        parent_grant.grant_id == execution["parent_grant_id"]["S"],
                        parent_grant.revocation_epoch == int(execution["parent_grant_epoch"]["N"]),
                        parent_grant.authority == grant.authority,
                        grant.allowed_actions <= parent_grant.delegable_actions,
                    )
                    raise BootstrapRefusedError("parent delegation changed")
            except (KeyError, TypeError, ValueError) as exc:
                logger.warning(
                    "live_grant refused (parent delegation unavailable): principal=%s reason=%s",
                    grant.principal,
                    repr(exc),
                )
                raise BootstrapRefusedError("parent delegation unavailable") from None
        return grant

    def bind(self, *, invocation_id: str, digest: str, pod: VerifiedPod, now: datetime) -> ExecutionRecord:
        # TEMPORARY diagnostic (2026-11-19): every refusal below used to raise the
        # same "bootstrap refused" with no context, and the route-level guarded()
        # wrapper collapses that into one generic 403 -- so a live paid-worker
        # bootstrap failure was indistinguishable across seven different causes
        # (missing/mismatched dispatch, missing execution, pod rebinding, wrong
        # execution state, a cancelled transaction, a failed post-write reread).
        # Each now logs which check failed and the specific values involved before
        # raising the unchanged exception. Remove once root-caused.
        lookup = self._read(f"INVOCATION#{invocation_id}", "DISPATCH")
        if lookup is None or lookup.get("envelope_digest") != {"S": digest}:
            logger.warning(
                "bind refused (dispatch lookup): invocation_id=%s has_lookup=%s digest_match=%s",
                invocation_id,
                lookup is not None,
                (lookup.get("envelope_digest") == {"S": digest}) if lookup else None,
            )
            raise BootstrapRefusedError("bootstrap refused")
        tenant_id = lookup["tenant_id"]["S"]
        record = self.authority.load_execution(invocation_id=invocation_id, tenant_id=tenant_id)
        if record is None:
            logger.warning(
                "bind refused (no execution record): invocation_id=%s tenant_id=%s",
                invocation_id,
                tenant_id,
            )
            raise BootstrapRefusedError("bootstrap refused")

        grant = self.live_grant(invocation_id=invocation_id, tenant_id=tenant_id, attempt=record.current_attempt, now=now)
        pod_item = {
            **_key(f"POD#{pod.uid}", "BINDING"),
            "invocation_id": {"S": invocation_id},
            "tenant_id": {"S": tenant_id},
            "attempt": {"N": str(record.current_attempt)},
        }
        existing = self._read(f"POD#{pod.uid}", "BINDING")
        if existing is not None:
            if existing != pod_item or record.workload_binding != pod.uid or record.status != ExecutionStatus.ACTIVE:
                logger.warning(
                    "bind refused (existing pod binding mismatch): invocation_id=%s pod_uid=%s "
                    "binding_item_match=%s workload_binding_match=%s status=%s existing_invocation=%s "
                    "existing_attempt=%s current_attempt=%s",
                    invocation_id,
                    pod.uid,
                    existing == pod_item,
                    record.workload_binding == pod.uid,
                    record.status.value,
                    existing.get("invocation_id", {}).get("S"),
                    existing.get("attempt", {}).get("N"),
                    record.current_attempt,
                )
                raise BootstrapRefusedError("bootstrap refused")
            return record

        if record.status != ExecutionStatus.PENDING or record.workload_binding is not None:
            logger.warning(
                "bind refused (execution not pending/unbound): invocation_id=%s status=%s workload_binding=%s pod_uid=%s",
                invocation_id,
                record.status.value,
                record.workload_binding,
                pod.uid,
            )
            raise BootstrapRefusedError("bootstrap refused")
        try:
            self.client.transact_write_items(
                TransactItems=[
                    self._put(pod_item),
                    {
                        "Update": {
                            "TableName": self.table,
                            "Key": _key(f"TENANT#{tenant_id}", f"EXEC#{invocation_id}"),
                            "UpdateExpression": "SET #st = :active, workload_binding = :pod, pod_name = :name, pod_ip = :ip",
                            "ConditionExpression": (
                                "#st = :pending AND current_attempt = :attempt "
                                "AND attribute_not_exists(workload_binding) AND envelope_digest = :digest AND attribute_not_exists(abort_command_id)"
                                " AND (attribute_not_exists(chat_sandbox_creation) OR pod_name = :name)"
                            ),
                            "ExpressionAttributeNames": {"#st": "status"},
                            "ExpressionAttributeValues": {
                                ":active": {"S": "active"},
                                ":pending": {"S": "pending"},
                                ":attempt": {"N": str(record.current_attempt)},
                                ":pod": {"S": pod.uid},
                                ":name": {"S": pod.name},
                                ":ip": {"S": pod.ip},
                                ":digest": {"S": digest},
                            },
                        }
                    },
                    self._grant_check(grant, now),
                    self._authority_check(grant),
                ]
            )
        except (ClientError, BotoCoreError) as exc:
            # Recover an ambiguous commit only if both sides of the immutable
            # binding match. Never reset a pod binding or supersede an attempt.
            reread = self._read(f"POD#{pod.uid}", "BINDING")
            if reread != pod_item:
                logger.warning(
                    "bind refused (transact_write_items failed, binding did not "
                    "recover): invocation_id=%s pod_uid=%s aws_error=%s "
                    "error_code=%s has_reread_binding=%s",
                    invocation_id,
                    pod.uid,
                    repr(exc),
                    getattr(exc, "response", {}).get("Error", {}).get("Code") if isinstance(exc, ClientError) else None,
                    reread is not None,
                )
                raise BootstrapRefusedError("bootstrap conflict or unavailable") from None
        expected_attempt = record.current_attempt
        record = self.authority.load_execution(invocation_id=invocation_id, tenant_id=tenant_id)
        if (
            record is None
            or record.status != ExecutionStatus.ACTIVE
            or record.workload_binding != pod.uid
            or record.current_attempt != expected_attempt
        ):
            logger.warning(
                "bind refused (post-write reread mismatch): invocation_id=%s pod_uid=%s "
                "has_record=%s status=%s workload_binding=%s current_attempt=%s expected_attempt=%s",
                invocation_id,
                pod.uid,
                record is not None,
                record.status.value if record else None,
                record.workload_binding if record else None,
                record.current_attempt if record else None,
                expected_attempt,
            )
            raise BootstrapRefusedError("bootstrap refused")
        self.live_grant(invocation_id=invocation_id, tenant_id=tenant_id, attempt=record.current_attempt, now=now)
        return record


def issue_bound_credential(record: ExecutionRecord, *, now: datetime, env: dict[str, str] | None = None) -> dict:
    token = mint_credential(
        invocation_id=record.invocation_id,
        tenant_id=record.tenant_id,
        attempt=record.current_attempt,
        credential_epoch=record.current_credential_epoch,
        flow_id=record.flow_id,
        now=now,
        env=env,
    )
    return {
        "credential": token,
        "invocation_id": record.invocation_id,
        "attempt": record.current_attempt,
        "credential_epoch": record.current_credential_epoch,
        "expires_in": 900,
    }
