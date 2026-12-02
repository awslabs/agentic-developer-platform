"""Owner cancellation of an immutable GitLab root before control registration.

Pending cancellation competes with BootstrapStore.bind on the pending EXEC.
Bound cancellation requires positive exit evidence and competes with live
registration on the active EXEC. Neither asserts Pod absence, queue settlement,
or budget settlement. No worker credential or replacement authority is minted.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from decimal import Decimal
from functools import lru_cache

from boto3.dynamodb.types import TypeDeserializer, TypeSerializer
from botocore.exceptions import BotoCoreError, ClientError
from fastapi import HTTPException
from starlette.concurrency import run_in_threadpool

from src.activity.control_service import ControlError
from src.agentauth.bootstrap import BootstrapRefusedError, envelope_digest
from src.agentauth.human_control import authorize_human_session
from src.agentauth.store import AuthorityStoreError

# These fields would require the existing live/claimed/child recovery paths.
FORBIDDEN = frozenset(
    {
        "workload_binding",
        "pod_name",
        "pod_ip",
        "bootstrap_authority_issued_at",
        "parent_principal",
        "parent_grant_id",
        "parent_grant_epoch",
        "orchestration_node_id",
        "orchestration_node_attempt",
        "domain_operation",
        "work_claim",
        "work_claim_cancellation",
        "chat_delivery",
        "chat_sandbox_creation",
        "campaign_retirement_operation",
        "terminal_outcome",
    }
)
CANCELLATION_FIELDS = frozenset(
    {
        "abort_command_id",
        "abort_body_digest",
        "abort_requested_at",
        "abort_requested_attempt",
        "gitlab_pending_cancellation",
        "gitlab_exited_cancellation",
    }
)


def require(condition):
    if not condition:
        raise BootstrapRefusedError("pending GitLab cancellation binding unavailable")


def unchanged(table, row, *, absent=(), keys=("pk", "sk")):
    """Compare every captured protected attribute and explicit absent fences."""
    names, values, conditions = {}, {}, []
    for i, key in enumerate(sorted(set(row) - set(keys) | set(absent))):
        name = f"#f{i}"
        names[name] = key
        if key in row:
            value = f":f{i}"
            values[value] = row[key]
            conditions.append(f"{name} = {value}")
        else:
            conditions.append(f"attribute_not_exists({name})")
    return {
        "TableName": table,
        "Key": {key: row[key] for key in keys},
        "ConditionExpression": " AND ".join(conditions),
        "ExpressionAttributeNames": names,
        "ExpressionAttributeValues": values,
    }


class GitlabPendingCancellation:
    initial_status = "pending"
    receipt_name = "gitlab_pending_cancellation"
    forbidden = FORBIDDEN
    extra_checks = ()

    def __init__(self, store, events_table):
        self.store, self.events_table = store, events_table

    def capture(self, tenant, invocation, human):
        """Resolve ownership exclusively from protected admission records."""
        try:
            execution = self.store._read(f"TENANT#{tenant}", f"EXEC#{invocation}") or {}
            dispatch = self.store._read(f"INVOCATION#{invocation}", "DISPATCH") or {}
            grant = self.store._read(f"TENANT#{tenant}", f"GRANT#{invocation}#1") or {}
            context = json.loads(execution["gitlab_binding"]["S"])
            require(isinstance(context, dict))
            authority = self.store._read(f"TENANT#{tenant}", f"AUTHORITY#{grant['authority_reference_id']['S']}") or {}
            registration = self.store._read(f"TENANT#{tenant}", f"REG#{invocation}#1")
            if grant.get("authority_human_id") != {"S": human} or context.get("human_id") != human or context.get("tenant_id") != tenant:
                raise ControlError(404, "run not found")
            require(
                execution["invocation_id"] == {"S": invocation}
                and execution["tenant_id"] == {"S": tenant}
                and execution["provider"] == {"S": "gitlab"}
                and execution["status"]["S"] in {self.initial_status, "cancelled"}
                and execution["current_attempt"] == {"N": "1"}
                and execution["current_credential_epoch"] == {"N": "1"}
                and execution["min_acceptable_credential_epoch"] == {"N": "1"}
                and not (self.forbidden & execution.keys())
                and registration is None
                and context["source"] == "gitlab"
                and context["tenant_id"] == tenant
                and context["human_id"] == human
                and "work_claim_version" not in context
                and isinstance(context["subject"], str)
                and context["subject"].isdigit()
                and int(context["subject"]) > 0
                and context["repo"] == execution["repo"]["S"]
                and context["instance"] == execution["provider_instance"]["S"]
                and type(context["project_id"]) is int
                and context["project_id"] > 0
                and execution["provider_repository_id"] == {"N": str(context["project_id"])}
                and type(context["issue"]) is int
                and context["issue"] > 0
                and execution["issue_number"] == {"N": str(context["issue"])}
                and context["persona"] == execution["persona"]["S"]
                and all(isinstance(context[k], str) and context[k] for k in ("product_id", "adp_project_id", "repo", "instance"))
                and grant["authority_kind"] == {"S": "gitlab_event"}
                and grant["authority_reference_id"] == {"S": "gitlab-event:" + execution["envelope_digest"]["S"]}
                and grant["authority_human_id"] == {"S": human}
                and grant["authority_org_id"] == {"S": tenant}
                and grant["tenant_id"] == {"S": tenant}
                and grant["principal"] == {"S": invocation + "#1"}
                and grant["grant_id"] == {"S": "root-" + invocation}
                and grant["flow_id"] == execution["flow_id"] == {"S": invocation}
                and grant["allowed_actions"] == {"SS": ["monitor"]}
                and grant["target_relationships"] == {"SS": ["self"]}
                and grant["repo_scope"] == {"SS": [context["repo"]]}
                and grant["max_dispatch_concurrency"] == grant["max_chain_depth"] == {"N": "0"}
                and grant["revoked"] == {"BOOL": False}
                and grant["revocation_epoch"] == {"N": "1"}
                and authority["human_id"] == {"S": human}
                and authority["actor_kind"] == {"S": "human"}
                and authority["authority_kind"] == {"S": "gitlab_event"}
                and authority["status"] == {"S": "active"}
                and dispatch["tenant_id"] == {"S": tenant}
                and dispatch["envelope_digest"] == execution["envelope_digest"]
                and dispatch["arrived_at"] == execution["arrived_at"]
                and dispatch["grant_digest"] == {"S": envelope_digest(grant)}
            )
            # Expiration does not mint authority; an expired, unchanged admission
            # still proves who may stop it. Malformed dates remain unverifiable.
            for row in (grant, authority):
                require(datetime.fromisoformat(row["expires_at"]["S"].replace("Z", "+00:00")).tzinfo is not None)
            metadata = {key: execution[key] for key in ("gitlab_binding", "provider", "provider_instance", "provider_repository_id", "issue_number")}
            # Admission seals its optional repository snapshot in the same
            # digest. Legacy roots have no snapshot; never synthesize one.
            if "repository_context" in execution:
                metadata["repository_context"] = execution["repository_context"]
            require(dispatch["execution_metadata_digest"] == {"S": envelope_digest(metadata)})
            event = self.store.client.get_item(
                TableName=self.events_table,
                Key={"event_id": {"S": invocation}, "arrived_at": execution["arrived_at"]},
                ConsistentRead=True,
            ).get("Item", {})
            require(
                event.get("event_id") == {"S": invocation}
                and event.get("tenant_id") == {"S": tenant}
                and event.get("channel") == {"S": "gitlab"}
                and event.get("root_human_id") == {"S": human}
                and event.get("user_id") == {"S": human}
                and event.get("actor_user_id") == {"S": human}
                and event.get("actor_kind") == {"S": "human"}
                and event.get("is_human_rooted") == {"BOOL": True}
                and event.get("correlation_id") == {"S": invocation}
                and event.get("product_id") == {"S": context["product_id"]}
                and event.get("project_id") == {"S": context["adp_project_id"]}
                and event.get("repo") == execution["repo"]
                and event.get("issue_number") == execution["issue_number"]
                and event.get("persona") == execution["persona"]
                and not any(k.startswith("control_") or k in {"started_at", "pod_name", "task_id", "run_id"} for k in event)
            )
            receipt = None
            if execution["status"] == {"S": "cancelled"}:
                receipt = TypeDeserializer().deserialize(execution[self.receipt_name])
                receipt = {key: int(value) if isinstance(value, Decimal) else value for key, value in receipt.items()}
                require(event.get("status") == {"S": "aborted"} and event.get("completed_at") == {"S": receipt["completed_at"]})
                require(event.get(self.receipt_name) == execution[self.receipt_name])
                self.verify_receipt(execution, context, receipt)
            else:
                require(
                    event.get("status") == {"S": "queued"}
                    and not (CANCELLATION_FIELDS & execution.keys())
                    and not ({"gitlab_pending_cancellation", "gitlab_exited_cancellation"} & event.keys())
                    and "completed_at" not in event
                )
            return {
                "execution": execution,
                "dispatch": dispatch,
                "grant": grant,
                "authority": authority,
                "context": context,
                "event": event,
                "receipt": receipt,
                **self.capture_binding(execution, receipt),
            }
        except (KeyError, TypeError, ValueError, AttributeError):
            raise BootstrapRefusedError("pending GitLab cancellation binding unavailable") from None
        except (ClientError, BotoCoreError):
            raise AuthorityStoreError("pending GitLab cancellation storage unavailable") from None

    def capture_binding(self, execution, receipt):
        return {}

    def verify_exit(self, execution):
        pass

    def outcome_fields(self, execution):
        return {
            "status": "cancelled_before_bootstrap",
            "bootstrap_fenced": True,
            "runtime_authority_issued": False,
            "queue_settled": False,
            "workload_absence_verified": False,
        }

    def verify_receipt(self, execution, context, receipt):
        expected = {
            "schema_version": "1.0",
            "run_id": execution["invocation_id"]["S"],
            "tenant_id": context["tenant_id"],
            "human_id": context["human_id"],
            "product_id": context["product_id"],
            "project_id": context["adp_project_id"],
            "provider": "gitlab",
            "provider_instance": context["instance"],
            "provider_project_id": context["project_id"],
            "provider_human_id": context["subject"],
            "repo": context["repo"],
            "issue_number": context["issue"],
            "attempt": 1,
            "envelope_digest": execution["envelope_digest"]["S"],
            "arrived_at": execution["arrived_at"]["S"],
            **self.outcome_fields(execution),
            "command_id": execution["abort_command_id"]["S"],
            "body_digest": execution["abort_body_digest"]["S"],
            "completed_at": execution["abort_requested_at"]["S"],
        }
        require(receipt == expected and execution["abort_requested_attempt"] == {"N": "1"})

    def cancel(self, captured, body, *, before_commit):
        execution, context = captured["execution"], captured["context"]
        tenant, invocation, human = context["tenant_id"], execution["invocation_id"]["S"], context["human_id"]
        digest = envelope_digest({"action": "abort", "run_id": invocation, "tenant_id": tenant, "human_id": human, "attempt": 1, "body": body})
        if captured["receipt"] is not None:
            require(captured["receipt"]["command_id"] == body["command_id"] and captured["receipt"]["body_digest"] == digest)
            before_commit()
            require(self.capture(tenant, invocation, human) == captured)
            return captured["receipt"]
        now = datetime.now(UTC).isoformat()
        ended = {
            **execution,
            "abort_command_id": {"S": body["command_id"]},
            "abort_body_digest": {"S": digest},
            "abort_requested_at": {"S": now},
            "abort_requested_attempt": {"N": "1"},
        }
        receipt = {
            "schema_version": "1.0",
            "run_id": invocation,
            "tenant_id": tenant,
            "human_id": human,
            "product_id": context["product_id"],
            "project_id": context["adp_project_id"],
            "provider": "gitlab",
            "provider_instance": context["instance"],
            "provider_project_id": context["project_id"],
            "provider_human_id": context["subject"],
            "repo": context["repo"],
            "issue_number": context["issue"],
            "attempt": 1,
            "envelope_digest": execution["envelope_digest"]["S"],
            "arrived_at": execution["arrived_at"]["S"],
            **self.outcome_fields(execution),
            "command_id": body["command_id"],
            "body_digest": digest,
            "completed_at": now,
        }
        self.verify_receipt(ended, context, receipt)
        encoded = TypeSerializer().serialize(receipt)
        update = unchanged(self.store.table, execution, absent=self.forbidden | CANCELLATION_FIELDS | {"repository_context"})
        update["UpdateExpression"] = (
            "SET #ended = :ended, abort_command_id = :command, abort_body_digest = :digest, "
            f"abort_requested_at = :now, abort_requested_attempt = :attempt, {self.receipt_name} = :receipt"
        )
        update["ExpressionAttributeNames"]["#ended"] = "status"
        update["ExpressionAttributeValues"].update(
            {
                ":ended": {"S": "cancelled"},
                ":command": {"S": body["command_id"]},
                ":digest": {"S": digest},
                ":now": {"S": now},
                ":attempt": {"N": "1"},
                ":receipt": encoded,
            }
        )
        event = unchanged(
            self.events_table,
            captured["event"],
            absent=(
                "completed_at",
                "status_updated_at",
                "gitlab_pending_cancellation",
                "gitlab_exited_cancellation",
                "control_address",
                "control_port",
                "control_generation",
                "control_token",
                "control_token_expires_at",
                "started_at",
                "pod_name",
                "task_id",
                "run_id",
            ),
            keys=("event_id", "arrived_at"),
        )
        event["UpdateExpression"] = f"SET #ended = :ended, completed_at = :now, status_updated_at = :now, {self.receipt_name} = :receipt"
        event["ExpressionAttributeNames"]["#ended"] = "status"
        event["ExpressionAttributeValues"].update({":ended": {"S": "aborted"}, ":now": {"S": now}, ":receipt": encoded})
        transactions = [
            {"Update": update},
            {"Update": event},
            *[{"ConditionCheck": unchanged(self.store.table, captured[k])} for k in ("dispatch", "grant", "authority", *self.extra_checks)],
            {
                "ConditionCheck": {
                    "TableName": self.store.table,
                    "Key": {"pk": {"S": f"TENANT#{tenant}"}, "sk": {"S": f"REG#{invocation}#1"}},
                    "ConditionExpression": "attribute_not_exists(pk)",
                }
            },
        ]
        before_commit()
        self.verify_exit(execution)
        try:
            self.store.client.transact_write_items(TransactItems=transactions)
        except (ClientError, BotoCoreError):
            # A lost response is recoverable only by the same durable operation.
            current = self.capture(tenant, invocation, human)
            if current["receipt"] is None:
                raise AuthorityStoreError("pending cancellation outcome unavailable; reconcile the same command ID") from None
            require(current["receipt"]["command_id"] == body["command_id"] and current["receipt"]["body_digest"] == digest)
            return current["receipt"]
        return receipt


class GitlabExitedCancellation(GitlabPendingCancellation):
    """Stop an owned bound root only after its exact retained Pod has exited.

    Bootstrap can bind a Pod before withholding its response. Neither the
    missing registration nor a missing issuance marker proves that credentials
    were never issued. This is an owner cancellation of a stopped execution,
    preserving its binding and history, not a rollback to pending admission.
    """

    initial_status = "active"
    receipt_name = "gitlab_exited_cancellation"
    forbidden = FORBIDDEN - {"workload_binding", "pod_name", "pod_ip", "bootstrap_authority_issued_at"}
    extra_checks = ("pod_binding",)

    def __init__(self, store, events_table, workloads=None):
        super().__init__(store, events_table)
        self.workloads = workloads

    def capture_binding(self, execution, receipt):
        uid, name = execution.get("workload_binding", {}).get("S"), execution.get("pod_name", {}).get("S")
        require(isinstance(uid, str) and bool(uid) and isinstance(name, str) and bool(name))
        binding = self.store._read(f"POD#{uid}", "BINDING")
        require(
            binding
            == {
                "pk": {"S": f"POD#{uid}"},
                "sk": {"S": "BINDING"},
                "invocation_id": execution["invocation_id"],
                "tenant_id": execution["tenant_id"],
                "attempt": {"N": "1"},
            }
        )
        if receipt is None:
            self.verify_exit(execution)
        return {"pod_binding": binding}

    def verify_exit(self, execution):
        workloads = self.workloads if self.workloads is not None else exited_workload_verifier()
        require(workloads.has_exited(name=execution["pod_name"]["S"], uid=execution["workload_binding"]["S"]) is True)

    def outcome_fields(self, execution):
        return {
            "status": "cancelled_after_workload_exit_before_registration",
            "bootstrap_fenced": True,
            "runtime_authority_issued": None,
            "queue_settled": False,
            "workload_absence_verified": False,
            "workload_exit_verified": True,
            "workload_binding": execution["workload_binding"]["S"],
            "pod_name": execution["pod_name"]["S"],
        }


@lru_cache(maxsize=1)
def exited_workload_verifier():
    from src.agentauth.workload import RetainedWorkerExitObserver

    return RetainedWorkerExitObserver.in_cluster()


def exited_cancellation_service(pending):
    # Only stop/read operations use this verifier; no admission flag, credential
    # key, replacement authority or caller-supplied Pod identity is accepted.
    return GitlabExitedCancellation(pending.store, pending.events_table)


async def authorize_scope(db, actor, session, captured):
    from src.products.budget_routes import accessible_project
    from src.products.models import ProjectRun

    context = captured["context"]
    product, _, _, _ = await accessible_project(db, actor, context["adp_project_id"])
    run = await db.get(ProjectRun, (session.tenant_id, captured["execution"]["invocation_id"]["S"]), populate_existing=True)
    require(
        product.id == context["product_id"]
        and run is not None
        and (run.product_id, run.project_id, run.owner_user_id, run.relationship_revision, run.parent_run_id)
        == (context["product_id"], context["adp_project_id"], session.user_id, context["relationship_revision"], None)
    )


def pending_cancellation_service():
    """Access configured retained state without enabling admission/live control.

    Activation switches may be off precisely because an operator is stopping
    work. This factory cannot discover tables, provision a root, issue a grant,
    sign a command, or reach a worker. Missing storage remains a prerequisite.
    """
    import os

    import boto3

    from src.agentauth.bootstrap import BootstrapStore

    authority, events = os.environ.get("AGENT_AUTHORITY_TABLE", ""), os.environ.get("WEBHOOK_EVENTS_TABLE", "")
    if not authority or not events or authority.strip() != authority or events.strip() != events:
        raise ControlError(503, "pending cancellation storage is not configured")
    try:
        store = BootstrapStore(table_name=authority, dynamodb_client=boto3.client("dynamodb", region_name=os.environ.get("AWS_REGION")))
    except (ClientError, BotoCoreError):
        raise ControlError(503, "pending cancellation storage is unavailable") from None
    return GitlabPendingCancellation(store, events)


async def pending_cancellation_request(invocation, actor, db, *, body=None, command_id=None):
    """Stop/read an existing pending root; activation flags grant no authority."""
    import os

    from anyio import from_thread

    from src.shared.database import get_session_factory

    service = pending_cancellation_service()
    try:
        session = await authorize_human_session(actor, db)
        try:
            captured = await run_in_threadpool(service.capture, session.tenant_id, invocation, session.user_id)
        except BootstrapRefusedError:
            from src.agentauth.workload import WorkloadRefusedError

            try:
                # A distinct path, with a real retained-Pod exit check. Keep the
                # original pending service's unbound-only contract unchanged.
                service = exited_cancellation_service(service)
                captured = await run_in_threadpool(service.capture, session.tenant_id, invocation, session.user_id)
            except (BootstrapRefusedError, WorkloadRefusedError, OSError):
                # Unsupported/claimed/raced executions gain no exception to
                # activation gates and are never auto-forwarded to a worker.
                if any(os.environ.get(flag, "").lower() != "true" for flag in ("FEATURE_AGENT_CONTROL_ENABLED", "AGENT_AUTHORITY_ENABLED")):
                    raise ControlError(503, "execution is not eligible for retained pending cancellation") from None
                raise BootstrapRefusedError("GitLab cancellation binding unavailable") from None
        await authorize_scope(db, actor, session, captured)

        async def reauthorize():
            async with get_session_factory()() as fresh:
                current = await authorize_human_session(actor, fresh)
                require(current == session)
                await authorize_scope(fresh, actor, current, captured)

        if body is None:
            receipt = captured["receipt"]
            require(receipt is not None and receipt["command_id"] == command_id)
            return receipt
        return await run_in_threadpool(service.cancel, captured, body, before_commit=lambda: from_thread.run(reauthorize))
    except BootstrapRefusedError:
        raise ControlError(409, "pending GitLab cancellation refused or protected binding changed") from None
    except (AuthorityStoreError, ClientError, BotoCoreError):
        raise ControlError(503, "pending GitLab cancellation outcome unavailable; reconcile the same command ID") from None
    except HTTPException:
        raise ControlError(404, "run not found") from None
