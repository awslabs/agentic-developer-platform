"""Native audit admission, immutable originals, and adversarial successor fences."""

import copy
import hashlib
import importlib.util
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID

import boto3
import pytest
import rfc8785
from moto import mock_aws

from src.agentauth.task_budget import TaskBudget, TaskBudgetError
from src.agentauth.task_publication_recovery import AUDIT_KEY, CLASSIFICATION, CONTRACT, MODE, SOURCE_HASHES, _basis, _read, reconcile_publication
from src.agentauth.task_publication_visibility import CONTRACT as VISIBILITY_CONTRACT
from src.agentauth.task_recovery_eligibility import inspect_recovery
from src.agentauth.task_repository_publication import task_publication_branch
from src.agentauth.task_tool_policy import codex_tool_name
from src.tasks.records import event_sort_key, payload_digest, task_artifact_partition, task_events_partition, task_ops_partition, task_partition
from src.tasks.store import TaskStore, _deserialize, _protected_grant_digest, _serialize, _serialize_authority

TASK = "tsk_10000000-0000-4000-8000-000000000001"


def uid(number):
    return str(UUID(f"10000000-0000-4000-8000-{number:012d}"))


def visibility(basis):
    binding = basis["publication"]["binding"]["repository_binding"]["binding"]
    return {
        "contract": VISIBILITY_CONTRACT,
        "provider": "github",
        "repository": binding["repository"],
        "repository_id": binding["repository_id"],
        "base_branch": binding["base_branch"],
        "source_revision": binding["source_revision"],
        "branch": task_publication_branch(TASK),
        "branch_http_status": 404,
        "pull_request_state": "all",
        "pull_request_count": 0,
        "pagination_complete": True,
        "pages": 1,
    }


def proof(basis):
    return {
        "contract": CONTRACT,
        "mode": MODE,
        "classification": CLASSIFICATION,
        "basis_sha256": payload_digest(basis),
        "sources": SOURCE_HASHES,
        "provider_http_status": None,
        "no_effect_proven": False,
        "replay_permitted": False,
        "output": "unavailable",
        "image_provenance": {"sources": SOURCE_HASHES, "manifest_sha256": "sha256:" + "b" * 64},
        "manifest_sha256": basis["publication"]["binding"]["artifact_digest"],
        "publisher": {
            "operation_key": "publication:" + basis["publication"]["request_digest"],
            "exception_type": "OperationRefusedError",
            "stopped_at": "2026-01-01T10:00:07.123456Z",
        },
    }


@pytest.fixture
def recovery():
    with mock_aws():
        client = boto3.client("dynamodb", region_name="us-east-1")
        for table, keys in (("requests", ("event_id", "arrived_at")), ("validation", ("event_id", "arrived_at")), ("authority", ("pk", "sk"))):
            client.create_table(
                TableName=table,
                BillingMode="PAY_PER_REQUEST",
                KeySchema=[{"AttributeName": keys[0], "KeyType": "HASH"}, {"AttributeName": keys[1], "KeyType": "RANGE"}],
                AttributeDefinitions=[{"AttributeName": key, "AttributeType": "S"} for key in keys],
            )
        repo = TaskStore(table_name="requests", authority_table_name="authority", dynamodb_client=client)
        scope = {"tenant": "fixture", "canonical_principal": "human:owner"}
        identity = {"task_id": TASK, "invocation_id": uid(2), "generation": 1, "runtime_attempt_id": uid(3), "scope": scope}
        tools = ["repository.read", "repository.write", "validation.run", "change.create"]
        task = {
            **identity,
            "event_id": task_partition(TASK),
            "arrived_at": "META",
            "state": "failed",
            "version": 11,
            "child_exit": {"confirmed": True, "stopped_at": "2026-01-01T10:00:09Z"},
            "queue_ack_status": "confirmed",
            "recovery_required": False,
            "terminal_event_id": TASK + ":1",
            "finalize_digest": "a" * 64,
            "event_sequence": 1,
            "budget_reservation": {"reservation_id": "admission", "targets": []},
            "tool_grants": tools,
            "committed_result_refs": [],
        }
        binding = {
            "provider": "github",
            "repository": "example/project",
            "repository_id": "123",
            "connection_id": "installation:1234",
            "base_branch": "repair-base",
            "source_revision": "a" * 40,
            "path_prefixes": ["src"],
        }
        grant = {
            **identity,
            **scope,
            "pk": "TENANT#fixture",
            "sk": "TASK_RUN#" + uid(2) + "#GEN#0000000001",
            "execution_capacity_released": True,
            "limits": {"max_usd": "20"},
            "tool_grants": tools,
            "harness": {"tools": [{"permission": "change.create", "definition": {"name": codex_tool_name("change.create")}}]},
            "workload_uid": uid(5),
            "workload_name": "worker-pod",
            "workload_namespace": "workers",
            "repository_binding": {"alias": "source", "binding": binding},
            "request_digest": "f" * 64,
            "persona": "developer",
            "input": {},
            "model_binding": {},
            "capabilities": [],
        }
        task["grant_digest"] = _protected_grant_digest(grant)
        arguments = {"body": "Reviewed repair", "commit": "b" * 40, "title": "Repair"}
        call = {
            "type": "function_call",
            "call_id": "call_unknown",
            "namespace": "mcp__adp",
            "name": codex_tool_name("change.create"),
            "arguments": rfc8785.dumps(arguments).decode(),
        }
        model = {
            **identity,
            "event_id": task_ops_partition(TASK),
            "arrived_at": "MODEL#" + uid(6),
            "turn_id": uid(6),
            "operation_status": "confirmed",
            "handoff": "confirmed",
            "provider_request_id": "provider-one",
            "usage": {"input_tokens": 10, "output_tokens": 2},
            "responses_response": {"output": [call]},
            "pricing_decision": {"confidence": "verified", "ledger_cost_usd": "0.04"},
            "usage_logged": True,
            "reservation_status": "settled",
            "owner_token": uid(7),
            "claimed_at": "2026-01-01T10:00:01Z",
            "completed_at": "2026-01-01T10:00:03Z",
            "request_digest": "c" * 64,
            "model_input_transport": {"version": 1, "byte_length": 2000, "content_sha256": "c" * 64},
        }
        tool = {
            **identity,
            "event_id": task_ops_partition(TASK),
            "arrived_at": "TOOL#" + hashlib.sha256(b"call_unknown").hexdigest(),
            "turn_id": uid(6),
            "call_id": "call_unknown",
            "tool": "change.create",
            "arguments_json": call["arguments"],
            "operation_status": "unknown",
            "content": None,
            "automatic_replay_permitted": False,
            "is_error": False,
            "owner_token": uid(8),
            "claimed_at": "2026-01-01T10:00:04Z",
            "completed_at": "2026-01-01T10:00:08Z",
        }
        tool["request_digest"] = payload_digest(
            {key: tool[key] for key in ("turn_id", "call_id", "tool", "arguments_json", "invocation_id", "generation", "runtime_attempt_id")}
        )
        flat = {key: identity[key] for key in ("task_id", "invocation_id", "generation", "runtime_attempt_id")} | scope
        intent = {
            "identity": flat,
            "repository_binding": grant["repository_binding"],
            "artifact_id": "art_" + uid(9),
            "artifact_digest": "d" * 64,
            **arguments,
        }
        publication = {
            "event_id": task_ops_partition(TASK),
            "arrived_at": "PUBLICATION#v1",
            "record_type": "TASK_PUBLICATION",
            "schema_version": "1.0",
            "binding": intent,
            "request_digest": payload_digest(intent),
            "operation_status": "unknown",
            "automatic_replay_permitted": False,
            "owner_token": uid(10),
            "deadline_at": "2026-01-01T10:05:00.000000Z",
            "worker_authorized_until": "2026-01-01T10:00:10.000000Z",
        }
        source_binding = {"identity": flat, "repository_binding": grant["repository_binding"]}
        source = {
            "event_id": task_ops_partition(TASK),
            "arrived_at": "SOURCE#" + payload_digest(source_binding),
            "record_type": "TASK_SOURCE",
            "schema_version": "1.0",
            "binding": source_binding,
            "commit": "a" * 40,
        }
        artifact = {
            "event_id": task_artifact_partition(intent["artifact_id"]),
            "arrived_at": "META",
            "artifact_id": intent["artifact_id"],
            "task_id": TASK,
            "scope": scope,
            "version": 1,
            "binding_state": "bound",
            "content_type": "application/json",
            "content_sha256": intent["artifact_digest"],
            "size_bytes": 100,
        }
        validation = {
            "event_id": task_partition(TASK),
            "arrived_at": "META",
            "scope": scope,
            "generation": 1,
            "runtime_attempt_id": uid(3),
            "validation_closed_attempt": uid(3),
            "validation_operation_count": 1,
        }
        job = {
            "event_id": task_partition(TASK),
            "arrived_at": "VALIDATION#" + uid(11),
            "operation_id": uid(11),
            "identity": flat,
            "phase": "completed",
            "request": {"commit": "b" * 40},
            "result": {"status": "passed"},
        }
        job["request_digest"] = payload_digest({"identity": flat, "request": job["request"]})
        job["result_digest"] = payload_digest(job["result"])
        event = {
            **identity,
            "event_id": task_events_partition(TASK),
            "arrived_at": event_sort_key(1),
            "sequence": 1,
            "task_event_id": TASK + ":1",
            "type": "task.failed",
            "data": {"status": "failed", "version": 10},
            "timestamp": "2026-01-01T10:00:10Z",
        }
        for row in (task, model, tool, publication, source, artifact, event):
            client.put_item(TableName="requests", Item=_serialize(row))
        client.put_item(TableName="authority", Item=_serialize_authority(grant))
        for row in (validation, job):
            client.put_item(TableName="validation", Item=_serialize(row))
        budget = TaskBudget(SimpleNamespace())
        budget.verify_settlement = AsyncMock()
        evidence = SimpleNamespace(read=AsyncMock(side_effect=proof))
        observer = AsyncMock(side_effect=visibility)
        args = dict(
            repository=repo,
            task_id=TASK,
            validation_table="validation",
            evidence=evidence,
            visibility=observer,
            budget=budget,
            reason="Review stopped serial publisher",
        )
        yield SimpleNamespace(**locals())


def stored(state):
    return {
        table: sorted([_deserialize(item) for item in state.client.scan(TableName=table)["Items"]], key=lambda item: str(item))
        for table in ("requests", "authority", "validation")
    }


def write(state, name, *, table="requests"):
    state.client.put_item(TableName=table, Item=(_serialize_authority if table == "authority" else _serialize)(getattr(state, name)))


async def apply(state):
    preview = await reconcile_publication(**state.args)
    return await reconcile_publication(**state.args, apply=True, expected_snapshot=preview["snapshot"])


async def eligible(state, observer=True):
    return await inspect_recovery(
        state.repo,
        task_id=TASK,
        tenant="fixture",
        principal="human:owner",
        validation_table="validation",
        budget=state.budget,
        **({"publication_visibility": state.observer} if observer else {}),
    )


@pytest.mark.asyncio
async def test_only_append_only_audit_changes_and_fresh_observer_is_mandatory(recovery):
    before = stored(recovery)
    denied = await eligible(recovery)
    assert not denied["allowed"]
    preview = await reconcile_publication(**recovery.args)
    assert preview["status"] == "review" and stored(recovery) == before
    result = await reconcile_publication(**recovery.args, apply=True, expected_snapshot=preview["snapshot"])
    assert result["status"] == "complete" and result["classification"] == CLASSIFICATION
    after = stored(recovery)
    audits = [row for row in after["requests"] if row.get("arrived_at") == AUDIT_KEY]
    assert len(audits) == 1
    after["requests"].remove(audits[0])
    assert after == before
    assert not (await eligible(recovery, observer=False))["allowed"]
    accepted = await eligible(recovery)
    assert accepted["allowed"] and accepted["proof"]["publication_recovery_snapshot"] == result["snapshot"]
    assert (await apply(recovery))["snapshot"] == result["snapshot"]
    recovery.observer.side_effect = ValueError("Now a closed PR exists")
    assert not (await eligible(recovery))["allowed"]
    with pytest.raises(ValueError):
        await reconcile_publication(**recovery.args, apply=True, expected_snapshot=result["snapshot"])


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "fault",
    [
        "active",
        "diagnostic",
        "result",
        "pending",
        "replay",
        "tool_result",
        "tool_digest",
        "parallel",
        "wrong_grant",
        "model_unknown",
        "unpriced",
        "validation_active",
        "validation_unknown",
        "artifact_wrong",
        "source_moved",
        "event_missing",
        "completion",
    ],
)
async def test_uncertainty_never_becomes_publication_recovery(recovery, fault):
    s = recovery
    if fault == "active":
        s.publication["deadline_at"] = "2099-01-01T10:00:00.000000Z"
    elif fault == "diagnostic":
        s.publication["failure_diagnostic"] = {"category": "provider_unexpected_status", "http_status": 202}
    elif fault == "result":
        s.publication["result"] = {}
    elif fault == "pending":
        s.publication["operation_status"] = "pending"
    elif fault == "replay":
        s.publication["automatic_replay_permitted"] = True
    elif fault == "tool_result":
        s.tool["content"] = "invented"
    elif fault == "tool_digest":
        s.tool["request_digest"] = "e" * 64
    elif fault == "parallel":
        s.model["responses_response"]["output"].append(copy.deepcopy(s.call))
    elif fault == "wrong_grant":
        s.grant["repository_binding"]["binding"]["repository_id"] = "999"
    elif fault == "model_unknown":
        s.model["operation_status"] = "unknown"
    elif fault == "unpriced":
        s.model["pricing_decision"]["confidence"] = "estimated"
    elif fault == "validation_active":
        s.validation["validation_active_operation"] = uid(99)
    elif fault == "validation_unknown":
        s.job["phase"] = "unknown"
    elif fault == "artifact_wrong":
        s.artifact["content_sha256"] = "a" * 64
    elif fault == "source_moved":
        s.source["commit"] = "e" * 40
    elif fault == "event_missing":
        s.task["event_sequence"] = 2
    elif fault == "completion":
        s.client.put_item(TableName="requests", Item=_serialize({"event_id": task_ops_partition(TASK), "arrived_at": "COMPLETION#v1"}))
    for name in ("publication", "tool", "model", "artifact", "source", "task"):
        write(s, name)
    write(s, "grant", table="authority")
    write(s, "validation", table="validation")
    write(s, "job", table="validation")
    before = stored(s)
    with pytest.raises(ValueError):
        await reconcile_publication(**s.args)
    assert stored(s) == before
    assert not (await eligible(s))["allowed"]


@pytest.mark.asyncio
async def test_snapshot_race_and_accounting_failure_cannot_append(recovery):
    preview = await reconcile_publication(**recovery.args)
    recovery.task["version"] += 1
    write(recovery, "task")
    with pytest.raises(ValueError, match="snapshot changed"):
        await reconcile_publication(**recovery.args, apply=True, expected_snapshot=preview["snapshot"])
    recovery.budget.verify_settlement.side_effect = TaskBudgetError("ledger unavailable")
    with pytest.raises(TaskBudgetError):
        await reconcile_publication(**recovery.args)
    assert recovery.repo._get(task_ops_partition(TASK), AUDIT_KEY) is None


@pytest.mark.asyncio
async def test_mutation_during_provider_recheck_invalidates_preview(recovery):
    def changed(basis):
        recovery.task["version"] += 1
        write(recovery, "task")
        return visibility(basis)

    recovery.observer.side_effect = changed
    with pytest.raises(ValueError, match="inventory changed"):
        await reconcile_publication(**recovery.args)


@pytest.mark.asyncio
async def test_audit_mutation_or_new_unknown_operation_blocks_successor(recovery):
    await apply(recovery)
    recovery.tool["content"] = "fabricated publication"
    write(recovery, "tool")
    assert not (await eligible(recovery))["allowed"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "field,value", [("provider_http_status", 202), ("no_effect_proven", True), ("mode", "confirmed"), ("sources", {}), ("manifest_sha256", "e" * 64)]
)
async def test_invented_historical_provider_proof_is_rejected(recovery, field, value):
    recovery.evidence.read.side_effect = lambda basis: {**proof(basis), field: value}
    with pytest.raises(ValueError):
        await reconcile_publication(**recovery.args)


def test_complete_native_basis_can_be_built_without_overall_task_deadline(recovery):
    context = _read(recovery.repo, TASK, "validation")
    assert _basis(*context)["publication"]["operation_status"] == "unknown"


@pytest.mark.asyncio
async def test_more_than_one_hundred_original_rows_are_fully_verified_without_transaction_truncation(recovery):
    for number in range(100, 205):
        model = copy.deepcopy(recovery.model)
        model["turn_id"] = uid(number)
        model["arrived_at"] = "MODEL#" + model["turn_id"]
        recovery.client.put_item(TableName="requests", Item=_serialize(model))
    result = await apply(recovery)
    audit = recovery.repo._get(task_ops_partition(TASK), AUDIT_KEY)
    assert result["status"] == "complete" and audit["plan"]["basis"]["operation_count"] == 109
    accepted = await eligible(recovery)
    assert accepted["allowed"] and accepted["proof"]["priced_total_usd"] == "4.24"


@pytest.mark.asyncio
async def test_native_change_after_audit_invalidates_stored_closure(recovery):
    await apply(recovery)
    recovery.grant["input"] = {"altered": True}
    write(recovery, "grant", table="authority")
    assert not (await eligible(recovery))["allowed"]


@pytest.mark.asyncio
async def test_closed_validation_partition_must_have_no_unaccounted_rows(recovery):
    recovery.client.put_item(TableName="validation", Item=_serialize({"event_id": task_partition(TASK), "arrived_at": "UNACCOUNTED#1"}))
    with pytest.raises(ValueError, match="validation inventory"):
        await reconcile_publication(**recovery.args)


@pytest.mark.asyncio
@pytest.mark.parametrize("lock_sources", [True, False])
async def test_product_recovery_wires_a_fresh_observer_on_each_eligibility_read(recovery, monkeypatch, lock_sources):
    from src import l5_security_remediation as product
    from src.agentauth import task_recovery_eligibility as eligibility

    actor, run, db, request = SimpleNamespace(org_id="fixture", user_id="owner"), object(), object(), {"persona": "developer"}
    task_read = AsyncMock()
    fresh = AsyncMock(return_value={"current": True})
    monkeypatch.setattr(product, "task_observation", task_read)
    monkeypatch.setattr(product, "stopped_publication_visibility", fresh)
    monkeypatch.setattr(product, "TaskStore", lambda: recovery.repo)
    basis = _basis(*_read(recovery.repo, TASK, "validation"))

    async def inspect(repository, **kwargs):
        assert repository is recovery.repo
        return await kwargs["publication_visibility"](basis)

    monkeypatch.setattr(eligibility, "inspect_recovery", inspect)
    for _ in range(2):
        assert await product.recovery_eligibility(actor, run, TASK, request, db=db, lock_sources=lock_sources) == {"current": True}
    assert fresh.await_count == task_read.await_count == 2
    assert fresh.call_args.args == (actor, run, TASK, request, basis)
    assert fresh.call_args.kwargs == {"db": db, "lock_sources": lock_sources}
    assert task_read.call_args.kwargs == {"db": db, "lock_sources": lock_sources}


@pytest.mark.asyncio
@pytest.mark.parametrize("fault", [None, "revoked_owner", "changed_policy", "inactive_policy", "wrong_identity"])
@pytest.mark.parametrize("lock_sources", [True, False])
async def test_product_provider_observer_rechecks_current_owner_and_policy(recovery, monkeypatch, fault, lock_sources):
    from fastapi import HTTPException

    from src import l5_security_remediation as product
    from src.admin import membership_revocation
    from src.agentauth import task_publication_visibility as provider
    from src.agentauth import task_service_policy as policy_module

    basis = _basis(*_read(recovery.repo, TASK, "validation"))
    frozen = basis["publication"]["binding"]["repository_binding"]
    actor = SimpleNamespace(org_id="fixture", user_id="other" if fault == "wrong_identity" else "owner")
    policy = {
        "status": "active",
        "allowed_personas": ["developer"],
        "task_scopes": ["submit", "read", "artifacts"],
        "repositories": {frozen["alias"]: copy.deepcopy(frozen["binding"])},
    }
    owner = AsyncMock(side_effect=ValueError("revoked") if fault == "revoked_owner" else None)
    monkeypatch.setattr(membership_revocation, "require_not_revoked_context", owner)
    observation = AsyncMock()
    monkeypatch.setattr(product, "task_observation", observation)
    monkeypatch.setattr(policy_module, "TaskServicePolicyStore", lambda: SimpleNamespace(get=lambda **kwargs: policy))

    async def observe(**kwargs):
        await kwargs["reauthorize"]()
        if fault == "changed_policy":
            policy["repositories"][frozen["alias"]]["source_revision"] = "e" * 40
        if fault == "inactive_policy":
            policy["status"] = "inactive"
        await kwargs["reauthorize"]()
        return visibility(basis)

    monkeypatch.setattr(provider, "observe_stopped_publication", observe)
    args = (actor, object(), TASK, {"persona": "developer"}, basis)
    if fault:
        with pytest.raises((ValueError, HTTPException)):
            await product.stopped_publication_visibility(*args, db=object(), lock_sources=lock_sources)
    else:
        assert (await product.stopped_publication_visibility(*args, db=object(), lock_sources=lock_sources))["branch_http_status"] == 404
        assert owner.await_count == observation.await_count == 2
    for call in observation.await_args_list:
        assert call.kwargs["lock_sources"] is lock_sources


@pytest.mark.asyncio
@pytest.mark.parametrize("fault", [None, "initial_revoked", "refresh_revoked", "refresh_owner", "refresh_org", "refresh_service"])
async def test_maintenance_uses_current_workspace_owner_on_initial_and_each_fresh_authentication(db_session, tmp_path, monkeypatch, fault):
    from fastapi import HTTPException
    from l5_services import continuum_attempts, security_remediation

    from src import l5_integration, l5_security_remediation
    from src.agentauth import task_publication_evidence, task_publication_recovery
    from src.auth import dependencies
    from src.shared import database
    from src.shared.models.onboarding import TenantMembership
    from src.shared.models.organization import Organization, User
    from src.shared.schemas.auth import TokenContext
    from src.tasks import dynamo_read_store
    from src.tasks import store as task_store

    # Exercise l5_actor -> current_owner -> product_member -> workspace_user
    # against native membership rows. Only signature verification is stubbed.
    db_session.add(Organization(id="fixture", name="Fixture"))
    await db_session.flush()
    db_session.add_all(
        [
            User(id="owner", org_id="fixture", team_id="", email="owner@example.test", cognito_sub="login-subject"),
            User(id="other", org_id="fixture", team_id="", email="other@example.test", cognito_sub="other-subject"),
        ]
    )
    await db_session.flush()
    membership = TenantMembership(user_id="owner", tenant_id="fixture", is_active=True)
    if fault == "initial_revoked":
        membership.revoked_at = datetime.now(UTC)
    db_session.add(membership)
    await db_session.commit()
    login = TokenContext(
        user_id="login-subject", org_id="fixture", team_id="", department_id="", account_type="human", expires_at=datetime(2099, 1, 1, tzinfo=UTC)
    )
    login._authenticated_subject_id = login.user_id
    token = tmp_path / "owner-token"
    token.write_text("fixture-verified-token")
    authentication = AsyncMock(return_value=login)
    monkeypatch.setattr(dependencies, "get_current_user", authentication)

    @asynccontextmanager
    async def session():
        yield db_session

    monkeypatch.setattr(database, "get_session_factory", lambda: session)
    monkeypatch.setattr(task_store, "TaskStore", lambda **kwargs: object())
    monkeypatch.setattr(dynamo_read_store, "DynamoTaskReadStore", lambda *args, **kwargs: object())
    monkeypatch.setattr(task_publication_evidence, "HistoricalPublicationEvidence", lambda **kwargs: object())
    backend_actors = []

    def backend(db, actor):
        assert db is db_session and actor.user_id == "owner" != login.user_id
        assert actor._authenticated_subject_id == login.user_id
        backend_actors.append(actor)
        return SimpleNamespace(result_store=AsyncMock(return_value=object()))

    monkeypatch.setattr(l5_integration, "GatewayConfigurationBackend", backend)
    run_record = object()
    monkeypatch.setattr(security_remediation, "selection", AsyncMock(return_value=(None, run_record, None)))
    attempt = SimpleNamespace(receipt={"task_id": TASK, "task_request": {"persona": "developer"}})
    resolver = AsyncMock(return_value=(attempt, attempt, []))
    monkeypatch.setattr(continuum_attempts, "resolve_row", resolver)
    provider = AsyncMock(return_value={"visible": False})
    monkeypatch.setattr(l5_security_remediation, "stopped_publication_visibility", provider)

    async def reconcile(repository, *, visibility, **kwargs):
        assert await visibility({}) == {"visible": False}
        if fault == "refresh_revoked":
            membership.revoked_at = datetime.now(UTC)
            await db_session.commit()
        elif fault in {"refresh_owner", "refresh_org", "refresh_service"}:
            changes = {
                "refresh_owner": {"user_id": "other-subject"},
                "refresh_org": {"org_id": "another-workspace"},
                "refresh_service": {"account_type": "service"},
            }[fault]
            authentication.return_value = login.model_copy(update=changes)
        return await visibility({})

    monkeypatch.setattr(task_publication_recovery, "reconcile_publication", reconcile)
    spec = importlib.util.spec_from_file_location("publication_maintenance", Path(__file__).parents[2] / "scripts/reconcile-task-publication.py")
    command = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(command)
    config = dict.fromkeys(
        (*command.PROVENANCE, "requests_table", "authority_table", "artifact_bucket", "product_id", "project_id", "validation_table", "reason"),
        "fixture",
    )
    config.update(owner_token_file=str(token), task_id=TASK, result_id="result", artifact_id="artifact", attempt_id="attempt")
    call = command.run(config, SimpleNamespace(apply=False, expected_snapshot=None), SimpleNamespace(client=lambda service: object()))
    if fault:
        with pytest.raises((ValueError, HTTPException)):
            await call
        assert provider.await_count == (0 if fault == "initial_revoked" else 1)
    else:
        assert await call == {"visible": False}
        assert authentication.await_count == 3 and provider.await_count == 2
        assert all(call.args[0].user_id == "owner" for call in provider.await_args_list)
    assert login.user_id == login._authenticated_subject_id == "login-subject"
    if fault == "initial_revoked":
        assert not backend_actors and not resolver.await_count
    else:
        assert resolver.call_args.args == (db_session, ("fixture", "result", "artifact"), "owner")
