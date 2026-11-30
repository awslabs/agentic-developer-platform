"""T7 transactions over the actual T1 acceptance store and DynamoDB semantics."""

import uuid
from datetime import timedelta
from types import SimpleNamespace

import pytest

from src.tasks import errors
from src.tasks.records import META_SORT_KEY, task_ops_partition, task_partition, task_turns_partition
from src.tasks.store import TaskStoreError, _serialize
from src.tasks.task_commands import TaskCommands

from . import test_store as t1_fixtures
from .test_store import NOW, _request

client = t1_fixtures.client
store = t1_fixtures.store


def accepted(store):
    req = _request()
    store.accept(req)
    return req, TaskCommands(store)


def admit(service, req, *, kind="input", command_id=None, text="clarification"):
    return service.admit(
        task_id=req.task_id,
        command_id=command_id or str(uuid.uuid4()),
        kind=kind,
        payload={"text": text} if kind == "input" else {"reason": text},
        principal=req.canonical_principal,
        tenant=req.tenant,
        expires_at=NOW + timedelta(minutes=5),
    )


def test_cancellation_latches_atomically_and_replays_after_latch(store):
    req, service = accepted(store)
    cmd = str(uuid.uuid4())
    first = admit(service, req, kind="cancel", command_id=cmd)
    assert service.snapshot(req.task_id)["state"] == "cancel_requested"
    assert admit(service, req, kind="cancel", command_id=cmd) == first
    event = store.read_events(task_id=req.task_id)[-1]
    assert event["data"]["status"] == "cancel_requested"
    assert event["data"]["version"] == service.snapshot(req.task_id)["version"]
    with pytest.raises(errors.TaskApiError):
        admit(service, req)


def test_replay_is_same_receipt_but_changed_content_conflicts(store):
    req, service = accepted(store)
    cmd = str(uuid.uuid4())
    receipt = admit(service, req, command_id=cmd)
    assert admit(service, req, command_id=cmd) == receipt
    with pytest.raises(errors.TaskApiError, match="different content"):
        admit(service, req, command_id=cmd, text="different")
    assert len(service.commands(req.task_id)) == 1


def test_only_bound_flow_supervisor_may_steer_release_developer(store):
    from dataclasses import replace

    from src.products.configuration import ProjectConfiguration
    from src.products.delivery_profile import DeliveryPipeline
    from tests.agentauth.test_task_release_settings import PIPELINE, RESOURCE_ID, settings
    from tests.agentauth.test_task_repository_policy import BINDING

    configuration = settings()
    for key in ("environment", "pipeline"):
        configuration[key].update(tenant_id="tenant-a", project_id="base")
    for key in ("components", "sources", "critical_suites"):
        for reference in configuration[key]:
            reference.update(tenant_id="tenant-a", project_id="base")
    binding = {"flow_id": str(uuid.uuid4()), "node_id": str(uuid.uuid4()), "attempt": 1, "setting_revision": 2, "plan_version": 3}
    payload = {
        "instructions": "release",
        "product_id": "product",
        "inputs": {"release": {"configuration_revision": 3}, "release_supervision": {key: binding[key] for key in ("flow_id", "node_id")}},
    }
    req = _request(
        canonical_principal="human:owner",
        persona="agent-task-gpt-developer",
        request_payload=payload,
        repository_binding={
            "alias": "app",
            "binding": {
                **BINDING,
                "repository_id": "123",
                "source_revision": configuration["sources"][0]["record_revision"],
                "path_prefixes": ["src"],
            },
        },
    )
    immutable = req.immutable_input | {
        "work_scope": {"tenant_id": req.tenant, "product_id": "product", "project_id": "base", "relationship_revision": 1},
        "release_settings": {
            "configuration_revision": 3,
            "configuration": ProjectConfiguration.model_validate({"release_agent": configuration}).release_agent.model_dump(mode="json"),
            "pipeline": DeliveryPipeline.model_validate(PIPELINE).model_dump(mode="json"),
            "repository_resource_id": RESOURCE_ID,
        },
        "release_supervision": binding,
    }
    from src.tasks.records import task_authority_partition, task_policy_sort_key

    store._client.put_item(
        TableName=store.authority_table_name,
        Item=_serialize(
            {
                "pk": task_authority_partition(req.tenant),
                "sk": task_policy_sort_key(req.canonical_principal),
                "status": "active",
                "version": 1,
                "personas": {req.persona},
            }
        ),
    )
    req = replace(req, immutable_input=immutable)
    store.accept(req)
    service = TaskCommands(store)
    command = str(uuid.uuid4())
    kwargs = dict(
        task_id=req.task_id,
        command_id=command,
        kind="input",
        payload={"text": "Investigate the retained failing job; do not weaken checks"},
        principal=req.canonical_principal,
        tenant=req.tenant,
        expires_at=NOW + timedelta(minutes=5),
    )
    with pytest.raises(errors.TaskApiError, match="does not support follow-up input"):
        service.admit(**kwargs)
    supervisor = binding | {"check_id": str(uuid.uuid4())}
    result = service.admit(**kwargs, supervisor_binding=supervisor)
    assert result["status"] == "accepted"
    assert service.admit(**kwargs, supervisor_binding=supervisor) == result
    assert service.commands(req.task_id)[0]["author"] == "system:flow-supervisor:" + supervisor["check_id"]
    assert service.commands(req.task_id)[0]["supervisor_binding"] == supervisor
    from src.agentauth.task_turns import TaskTurnStore

    identity = running(store, req)
    turns = TaskTurnStore(store, clock=lambda: NOW)
    assert turns.commit(identity=identity, request_id=str(uuid.uuid4()), expected_transcript_version=1)["turn"]["command_ids"] == []
    delivered = turns.commit(identity=identity, request_id=str(uuid.uuid4()), expected_transcript_version=2)
    assert delivered["turn"]["command_ids"] == [command]
    assert delivered["messages"][0]["text"] == kwargs["payload"]["text"]
    for changed in ({"attempt": 2}, {"flow_id": str(uuid.uuid4())}, {"setting_revision": 3}):
        with pytest.raises(errors.TaskApiError, match="does not support follow-up input"):
            service.admit(**{**kwargs, "command_id": str(uuid.uuid4())}, supervisor_binding=supervisor | changed)


def test_pending_limit_preserves_cancel_slot(store):
    req, service = accepted(store)
    for _ in range(10):
        admit(service, req)
    with pytest.raises(errors.TaskApiError):
        admit(service, req)
    assert admit(service, req, kind="cancel")["kind"] == "cancel"


def test_authority_revocation_prevents_command_commit(store):
    req, service = accepted(store)
    from src.tasks.records import task_authority_partition, task_policy_sort_key

    store._client.update_item(
        TableName=store.authority_table_name,
        Key=_serialize({"pk": task_authority_partition(req.tenant), "sk": task_policy_sort_key(req.canonical_principal)}),
        UpdateExpression="SET #s = :revoked",
        ExpressionAttributeNames={"#s": "status"},
        ExpressionAttributeValues=_serialize({":revoked": "revoked"}),
    )
    with pytest.raises(errors.TaskApiError):
        admit(service, req)
    assert service.commands(req.task_id) == []


def running(store, req):
    identity = SimpleNamespace(
        task_id=req.task_id,
        invocation_id=req.invocation_id,
        generation=1,
        runtime_attempt_id=str(uuid.uuid4()),
        tenant=req.tenant,
        canonical_principal=req.canonical_principal,
    )
    store._client.update_item(
        TableName=store.table_name,
        Key=_serialize({"event_id": task_partition(req.task_id), "arrived_at": META_SORT_KEY}),
        UpdateExpression="SET #s = :running, runtime_attempt_id = :attempt",
        ExpressionAttributeNames={"#s": "state"},
        ExpressionAttributeValues=_serialize({":running": "running", ":attempt": identity.runtime_attempt_id}),
    )
    from src.tasks.records import task_authority_partition, task_run_grant_sort_key

    store._client.update_item(
        TableName=store.authority_table_name,
        Key=_serialize({"pk": task_authority_partition(req.tenant), "sk": task_run_grant_sort_key(invocation_id=req.invocation_id, generation=1)}),
        UpdateExpression="SET runtime_attempt_id = :attempt",
        ExpressionAttributeValues=_serialize({":attempt": identity.runtime_attempt_id}),
    )
    return identity


def final_body(identity):
    return {
        "schema_version": "1.0",
        "attempt": {
            "run": {key: getattr(identity, key) for key in ("task_id", "invocation_id", "generation")},
            "runtime_attempt_id": identity.runtime_attempt_id,
        },
        "final_report_id": str(uuid.uuid4()),
        "child_exit": {"confirmed": True, "exit_code": 0, "signal": None, "stopped_at": "2026-09-24T12:00:00Z"},
        "outcome": "completed",
        "result": {
            "schema_version": "1.0",
            "outcome": "completed",
            "report": {"summary": "done", "findings": [], "uncertainties": [], "recommendations": [], "evidence_refs": []},
            "committed_at": "2026-09-24T12:00:00Z",
            "process_exit_validated": True,
        },
        "error": None,
        "committed_result_refs": [],
    }


def model(store, req, turn_id):
    store._client.put_item(
        TableName=store.table_name,
        Item=_serialize(
            {"event_id": task_ops_partition(req.task_id), "arrived_at": "MODEL#" + turn_id, "turn_id": turn_id, "operation_status": "confirmed"}
        ),
    )


def turn(store, req, n):
    tid = str(uuid.uuid4())
    store._client.put_item(
        TableName=store.table_name, Item=_serialize({"event_id": task_turns_partition(req.task_id), "arrived_at": f"TURN#{n:020}", "turn_id": tid})
    )
    return tid


def test_finalize_fences_pending_or_consumed_but_unmodeled_input(store):
    req, service = accepted(store)
    identity = running(store, req)
    model(store, req, turn(store, req, 1))
    turn(store, req, 2)
    with pytest.raises(errors.TaskApiError, match="Every committed turn"):
        service.finalize(identity, final_body(identity))
    assert service.snapshot(req.task_id)["state"] == "running"


def test_completion_commits_once_and_cancellation_cannot_overwrite(store):
    req, service = accepted(store)
    identity = running(store, req)
    model(store, req, turn(store, req, 1))
    body = final_body(identity)
    result = service.finalize(identity, body)
    assert result["status"] == "completed"
    assert service.finalize(identity, body) == result
    with pytest.raises(errors.TaskApiError):
        admit(service, req, kind="cancel")


def release_task(store, *, contract=None):
    from dataclasses import replace
    from pathlib import Path

    from src.agentauth.task_harness import freeze_harness
    from src.agentauth.task_model_binding import TASK_RESPONSES_TOOLS_REQUEST_SHAPE
    from src.products.configuration import ProjectConfiguration
    from src.products.delivery_profile import DeliveryPipeline
    from tests.agentauth.test_task_release_settings import PIPELINE, RESOURCE_ID, settings
    from tests.agentauth.test_task_repository_policy import BINDING

    selection = settings()
    for value in [selection["environment"], selection["pipeline"], *selection["components"], *selection["sources"], *selection["critical_suites"]]:
        value["tenant_id"] = "tenant-a"
        value["project_id"] = "base"
    source = selection["sources"][0]["record_revision"]
    repository_binding = {
        "alias": "app",
        "binding": {**BINDING, "repository_id": "123", "source_revision": source, "path_prefixes": ["src"]},
    }
    req = _request(
        request_payload={"instructions": "release", "product_id": "product", "inputs": {"release": {"configuration_revision": 3}}},
        persona="agent-task-gpt-developer",
        repository_binding=repository_binding,
    )
    immutable = {
        **req.immutable_input,
        "work_scope": {"tenant_id": "tenant-a", "product_id": "product", "project_id": "base", "relationship_revision": 1},
        "release_settings": {
            "configuration_revision": 3,
            "configuration": ProjectConfiguration.model_validate({"release_agent": selection}).release_agent.model_dump(),
            "pipeline": DeliveryPipeline.model_validate(
                PIPELINE | {"component_id": "api", "release_contract": contract} if contract is not None else PIPELINE
            ).model_dump(mode="json"),
            "repository_resource_id": RESOURCE_ID,
        },
    }
    model_binding = req.model_binding | {"transport": "openai_responses", "request_shape_version": TASK_RESPONSES_TOOLS_REQUEST_SHAPE}
    persona = "agent-task-gpt-developer"
    tools = ["repository.read", "repository.write", "repository.commit", "validation.run", "change.create", "release.inspect", "release.dispatch"]
    harness = freeze_harness(
        persona=persona,
        model_binding=model_binding,
        limits=req.run_limits,
        service_policy={"allowed_personas": [persona], "allowed_tools": tools, "limits": {"max_duration_minutes": 30}},
        tool_grants=tools,
        env={"ADP_CODEX_PERSONA_CATALOG_FILE": str(Path(__file__).parents[2] / "src/agentauth/codex-task-catalogue.json")},
    )
    req = replace(req, immutable_input=immutable, persona=persona, model_binding=model_binding, harness=harness, tool_grants=tuple(tools))
    from src.tasks.records import task_authority_partition, task_policy_sort_key

    store._client.put_item(
        TableName=store.authority_table_name,
        Item=_serialize(
            {
                "pk": task_authority_partition(req.tenant),
                "sk": task_policy_sort_key(req.canonical_principal),
                "status": "active",
                "version": 1,
                "personas": {persona},
            }
        ),
    )
    store.accept(req)
    identity = running(store, req)
    model(store, req, turn(store, req, 1))
    return req, identity


def test_release_cannot_complete_from_agent_report_without_provider_receipt(store):
    req, identity = release_task(store)
    with pytest.raises(errors.TaskApiError, match="Release provider verification is unavailable"):
        TaskCommands(store).finalize(identity, final_body(identity))
    assert TaskCommands(store).snapshot(req.task_id)["state"] == "running"


@pytest.mark.parametrize("document_slots", [0, 4])
def test_release_completion_publishes_only_task_bound_provider_evidence(store, document_slots, monkeypatch):
    import json
    from unittest.mock import AsyncMock

    dispatch = AsyncMock()
    monkeypatch.setattr("src.agentauth.task_release_provider.dispatch_github_release", dispatch)
    from src.agentauth.task_release_dispatch import reserve_release_dispatch
    from src.agentauth.task_release_evidence import retain_workflow_evidence
    from src.orchestration.delivery_contract import DeliveryContract
    from tests.agentauth.test_task_release_settings import RELEASE_CONTRACT

    req, identity = release_task(store, contract=RELEASE_CONTRACT)
    snapshot = store.read_task(req.task_id)
    grant = store._get_authority("TENANT#" + req.tenant, f"TASK_RUN#{req.invocation_id}#GEN#0000000001")
    frozen = grant["input"]["release_settings"]
    source = frozen["configuration"]["sources"][0]["record_revision"]
    observation = {
        "physical_identity": {
            "status": "verified",
            "target_key": "v1:" + "f" * 64,
            "verified_at": "2026-11-30T00:00:00Z",
            "account_id": "000000000000",
            "region": "us-east-1",
            "resource_kind": RELEASE_CONTRACT["resource_kind"],
            "resource_id": RELEASE_CONTRACT["resource_id"],
        },
        "repository_id": "123",
        "source_revision": source,
        "workflow_path": ".github/workflows/release.yml",
        "workflow_blob": "b" * 40,
        "dispatch_revision": "c" * 40,
        "contract_digest": DeliveryContract.model_validate(RELEASE_CONTRACT).digest,
        "observed_run": {
            "run_id": 456,
            "run_attempt": 1,
            "status": "completed",
            "conclusion": "success",
            "target_binding": "verified",
            "verification": "verified",
            "revision_evidence": {
                "status": "verified",
                "source_revision": source,
                "workflow_revision": "c" * 40,
                "artifact_id": 88,
                "archive_sha256": "d" * 64,
            },
            "critical_suite_reports": [{"suite_id": "integration", "status": "verified", "evidence_ref": "github/check/integration"}],
            "delivery_evidence": {
                "status": "workflow_verified",
                "actual_revision": source,
                "artifact_sha256": "e" * 64,
                "evidence_ref": "github/actions/runs/456/artifacts/89",
                "account_id": "000000000000",
                "region": "us-east-1",
                "target_resource_kind": RELEASE_CONTRACT["resource_kind"],
                "target_resource_id": RELEASE_CONTRACT["resource_id"],
            },
        },
    }
    preflight = {key: value for key, value in observation.items() if key != "observed_run"}
    lease = SimpleNamespace(
        canonical_target_key=observation["physical_identity"]["target_key"],
        held=True,
        owner_org_id=req.tenant,
        owner_action_id="task:" + req.task_id,
        owner_generation=1,
    )
    reserve_release_dispatch(store, identity, snapshot, frozen, preflight, lease)
    retain_workflow_evidence(store, identity, snapshot, frozen, observation)
    service = TaskCommands(store)
    body = final_body(identity)
    if document_slots:
        body["result"]["report"]["documents"] = [
            {"name": f"existing-{index}.json", "media_type": "application/json", "content": "{}"} for index in range(document_slots)
        ]
        with pytest.raises(errors.TaskApiError, match="Release evidence publication has no available document slot"):
            service.finalize(identity, body)
        assert service.snapshot(req.task_id)["state"] == "running"
        return
    assert service.finalize(identity, body)["status"] == "completed"
    document = service.snapshot(req.task_id)["result"]["report"]["documents"][0]
    published = json.loads(document["content"])
    assert (published["task_id"], published["source_revision"], published["workflow"]["run_id"]) == (req.task_id, source, 456)
    assert published["publication_status"] == "pending"
    assert body["result"]["report"].get("documents") is None
    assert service.finalize(identity, body)["status"] == "completed"
    dispatch.assert_not_awaited()


@pytest.mark.parametrize("observed_run", [False, True])
def test_cancelled_release_reports_journaled_provider_work_without_dispatch_retry(store, observed_run):
    from src.agentauth.task_release_dispatch import reconcile_release_dispatch, reserve_release_dispatch
    from src.orchestration.delivery_contract import DeliveryContract
    from tests.agentauth.test_task_release_settings import RELEASE_CONTRACT

    req, identity = release_task(store, contract=RELEASE_CONTRACT)
    task = store.read_task(req.task_id)
    grant = store._get_authority("TENANT#" + req.tenant, f"TASK_RUN#{req.invocation_id}#GEN#0000000001")
    frozen = grant["input"]["release_settings"]
    source = frozen["configuration"]["sources"][0]["record_revision"]
    preflight = {
        "repository_id": "123",
        "source_revision": source,
        "workflow_path": ".github/workflows/release.yml",
        "workflow_blob": "b" * 40,
        "dispatch_revision": "c" * 40,
        "contract_digest": DeliveryContract.model_validate(RELEASE_CONTRACT).digest,
        "physical_identity": {"status": "verified", "target_key": "v1:" + "f" * 64},
    }
    lease = SimpleNamespace(
        canonical_target_key=preflight["physical_identity"]["target_key"],
        held=True,
        owner_org_id=req.tenant,
        owner_action_id="task:" + req.task_id,
        owner_generation=1,
    )
    assert reserve_release_dispatch(store, identity, task, frozen, preflight, lease)[1]
    if observed_run:
        observation = preflight | {"observed_run": {"run_id": 456, "run_attempt": 1, "status": "in_progress"}}
        assert reconcile_release_dispatch(store, identity, task, frozen, observation)["status"] == "observed"
    service = TaskCommands(store)
    admit(service, req, kind="cancel")
    body = final_body(identity)
    body.update(
        outcome="cancelled",
        result=None,
        error={
            "schema_version": "1.0",
            "outcome": "cancelled",
            "code": "cancelled_by_client",
            "message": "Stopped by caller",
            "committed_at": "2026-09-24T12:00:00Z",
            "child_exit_confirmed": True,
            "recovery_required": False,
            "provider_outcome": "not_started",
        },
    )
    assert service.finalize(identity, body)["status"] == "cancelled"
    error = service.snapshot(req.task_id)["error"]
    assert error["provider_outcome"] == ("sent" if observed_run else "unknown")
    assert ("456" in error["message"]) == observed_run
    assert service.finalize(identity, body)["status"] == "cancelled"
    with pytest.raises(TaskStoreError, match="preflight or target lease"):
        reserve_release_dispatch(store, identity, service.snapshot(req.task_id), frozen, preflight, lease)


def test_stale_attempt_cannot_poll_or_finalize(store):
    req, service = accepted(store)
    identity = running(store, req)
    stale = SimpleNamespace(**(vars(identity) | {"runtime_attempt_id": str(uuid.uuid4())}))
    with pytest.raises(errors.TaskApiError):
        service.control(stale)
    with pytest.raises(errors.TaskApiError):
        service.finalize(stale, final_body(stale))


def test_cancel_then_complete_is_refused_and_cancel_finalizes_receipts(store):
    req, service = accepted(store)
    identity = running(store, req)
    admit(service, req)
    admit(service, req, kind="cancel")
    with pytest.raises(errors.TaskApiError):
        service.finalize(identity, final_body(identity))
    body = final_body(identity)
    body.update(
        outcome="cancelled",
        result=None,
        error={
            "schema_version": "1.0",
            "outcome": "cancelled",
            "code": "cancelled_by_client",
            "message": "Stopped by caller",
            "committed_at": "2026-09-24T12:00:00Z",
            "child_exit_confirmed": True,
            "recovery_required": False,
        },
    )
    assert service.finalize(identity, body)["status"] == "cancelled"
    rows = service.commands(req.task_id)
    assert all(row["status"] == "cancelled" for row in rows)
    assert all(row["handoff"] == "not_started" for row in rows)
    events = store.read_events(task_id=req.task_id)
    assert [row["type"] for row in events[-3:]] == ["command.updated", "command.updated", "task.cancelled"]


def test_settlement_only_releases_capacity_on_confirmed_stop_once(store):
    from src.tasks.records import task_authority_partition, task_run_grant_sort_key

    req, service = accepted(store)
    identity = running(store, req)
    grantkey = {"pk": task_authority_partition(req.tenant), "sk": task_run_grant_sort_key(invocation_id=req.invocation_id, generation=1)}
    keys = ["TASK_CAPACITY#" + "1" * 64, "TASK_CAPACITY#" + "2" * 64, "TASK_CAPACITY#" + "3" * 64]
    for key in keys:
        store._client.put_item(
            TableName=store.authority_table_name,
            Item=_serialize({"pk": key, "sk": "ACTIVE", "active_count": 1, "capacity_limit": 4, "reservations": {req.task_id: req.invocation_id}}),
        )
    store._client.update_item(
        TableName=store.authority_table_name,
        Key=_serialize(grantkey),
        UpdateExpression="SET execution_capacity_keys = :keys",
        ExpressionAttributeValues=_serialize({":keys": keys}),
    )
    body = {
        "stop_evidence": {"child_exit_confirmed": False, "workload_terminated": False, "observed_at": "2026-09-24T12:00:00Z"},
        "queue_ack_status": "unknown",
    }
    assert service.settlement(identity, body)["operation_status"] == "unknown"
    assert store._get_authority(keys[0], "ACTIVE")["active_count"] == 1
    body["stop_evidence"]["child_exit_confirmed"] = True
    body["queue_ack_status"] = "confirmed"
    assert service.settlement(identity, body)["operation_status"] == "confirmed"
    assert service.settlement(identity, body)["operation_status"] == "confirmed"
    assert all(store._get_authority(key, "ACTIVE")["active_count"] == 0 for key in keys)
    body["stop_evidence"]["child_exit_confirmed"] = False
    body["queue_ack_status"] = "unknown"
    assert service.settlement(identity, body)["queue_ack_status"] == "confirmed"
    assert service.snapshot(req.task_id)["stop_evidence"]["child_exit_confirmed"] is True
    assert service.snapshot(req.task_id)["state"] == "failed"  # confirmed stop without a result is never success


def test_settlement_cannot_release_new_attempt_capacity(store):
    req, service = accepted(store)
    identity = running(store, req)
    old = SimpleNamespace(**(vars(identity) | {"runtime_attempt_id": str(uuid.uuid4())}))
    with pytest.raises(errors.TaskApiError):
        service.settlement(old, {"stop_evidence": {"child_exit_confirmed": True, "workload_terminated": True}, "queue_ack_status": "confirmed"})


def test_input_versus_final_result_version_fence(store, monkeypatch):
    req, service = accepted(store)
    identity = running(store, req)
    model(store, req, turn(store, req, 1))
    original = service._write
    raced = False

    def race(items):
        nonlocal raced
        if not raced:
            raced = True
            other = TaskCommands(store)
            admit(other, req)
        return original(items)

    monkeypatch.setattr(service, "_write", race)
    with pytest.raises(errors.TaskApiError):
        service.finalize(identity, final_body(identity))
    assert service.snapshot(req.task_id)["state"] == "running"
    assert len(service.commands(req.task_id)) == 1


def test_stop_only_revoked_run_terminalizes_without_releasing_model_reservation(store):
    from src.tasks.records import task_authority_partition, task_run_grant_sort_key

    req, service = accepted(store)
    identity = running(store, req)
    grant_key = {"pk": task_authority_partition(req.tenant), "sk": task_run_grant_sort_key(invocation_id=req.invocation_id, generation=1)}
    store._client.update_item(
        TableName=store.authority_table_name,
        Key=_serialize(grant_key),
        UpdateExpression="SET #s = :revoked",
        ExpressionAttributeNames={"#s": "status"},
        ExpressionAttributeValues=_serialize({":revoked": "revoked"}),
    )
    turn_id = str(uuid.uuid4())
    operation = {
        "event_id": task_ops_partition(req.task_id),
        "arrived_at": "MODEL#" + turn_id,
        "turn_id": turn_id,
        "operation_status": "unknown",
        "reservation_status": "reserved",
        "reserved_usd": 1,
    }
    store._client.put_item(TableName=store.table_name, Item=_serialize(operation))
    response = service.settlement(
        identity,
        {
            "stop_evidence": {"child_exit_confirmed": True, "workload_terminated": False, "observed_at": "2026-09-24T12:00:00Z"},
            "queue_ack_status": "unknown",
        },
    )
    assert response["operation_status"] == "confirmed"
    snapshot = service.snapshot(req.task_id)
    assert snapshot["state"] == "failed"
    assert snapshot["error"]["provider_outcome"] == "unknown"
    assert snapshot["error"]["total_usd"] is None
    assert store._get(task_ops_partition(req.task_id), "MODEL#" + turn_id)["reservation_status"] == "reserved"


def test_staged_source_is_not_a_model_operation_and_cannot_replace_one(store):
    req, service = accepted(store)
    identity = running(store, req)
    tid = turn(store, req, 1)
    store._client.put_item(
        TableName=store.table_name,
        Item=_serialize({"event_id": task_ops_partition(req.task_id), "arrived_at": "SOURCE#fixture", "record_type": "TASK_SOURCE"}),
    )
    with pytest.raises(errors.TaskApiError, match="Every committed turn"):
        service.finalize(identity, final_body(identity))
    model(store, req, tid)
    assert service.finalize(identity, final_body(identity))["status"] == "completed"


@pytest.mark.parametrize("status", ["pending", "unknown", "rejected"])
def test_unconfirmed_tool_receipt_prevents_completion(store, status):
    req, service = accepted(store)
    identity = running(store, req)
    model(store, req, turn(store, req, 1))
    store._client.put_item(
        TableName=store.table_name,
        Item=_serialize({"event_id": task_ops_partition(req.task_id), "arrived_at": "TOOL#fixture", "operation_status": status}),
    )
    with pytest.raises(errors.TaskApiError, match="Tool operations"):
        service.finalize(identity, final_body(identity))


@pytest.mark.parametrize("persona", ["agent-task-claude-developer", "agent-task-codex-developer", "agent-task-gpt-developer"])
def test_coding_runtime_refuses_input_without_creating_command_but_allows_cancel(store, persona):
    from src.tasks.records import task_authority_partition, task_policy_sort_key

    req = _request(persona=persona)
    store._client.update_item(
        TableName=store.authority_table_name,
        Key=_serialize({"pk": task_authority_partition(req.tenant), "sk": task_policy_sort_key(req.canonical_principal)}),
        UpdateExpression="SET personas = :personas",
        ExpressionAttributeValues=_serialize({":personas": {persona}}),
    )
    store.accept(req)
    service = TaskCommands(store)
    before = service.snapshot(req.task_id)
    before_events = store.read_events(task_id=req.task_id)
    with pytest.raises(errors.TaskApiError, match="does not support follow-up input") as rejected:
        admit(service, req)
    if persona == "agent-task-gpt-developer":
        assert "renewed acceptance checks" in str(rejected.value)
    assert service.commands(req.task_id) == []
    assert service.snapshot(req.task_id) == before
    assert store.read_events(task_id=req.task_id) == before_events
    command_id = str(uuid.uuid4())
    result = admit(service, req, kind="cancel", command_id=command_id)
    assert admit(service, req, kind="cancel", command_id=command_id) == result
    assert service.snapshot(req.task_id)["state"] == "cancel_requested"


@pytest.mark.parametrize("conflicts", [1, 3])
def test_cancel_finalization_rechecks_concurrent_receipts(store, monkeypatch, conflicts):
    req, service = accepted(store)
    identity = running(store, req)
    admit(service, req, kind="cancel")
    body = final_body(identity)
    body.update(outcome="cancelled", result=None, error={"code": "cancelled_by_client"})
    transact = store._client.transact_write_items
    attempts = 0

    def with_receipt_race(**kwargs):
        nonlocal attempts
        attempts += 1
        if attempts <= conflicts:
            # A previously admitted model receipt settles between snapshot and commit.
            store._client.update_item(
                TableName=store.table_name,
                Key=_serialize({"event_id": task_partition(req.task_id), "arrived_at": META_SORT_KEY}),
                UpdateExpression="ADD #v :one",
                ExpressionAttributeNames={"#v": "version"},
                ExpressionAttributeValues=_serialize({":one": 1}),
            )
        return transact(**kwargs)

    monkeypatch.setattr(store._client, "transact_write_items", with_receipt_race)
    if conflicts == 3:
        with pytest.raises(errors.TaskApiError, match="changed concurrently"):
            service.finalize(identity, body)
        assert attempts == 3
        assert service.snapshot(req.task_id)["state"] == "cancel_requested"
        assert not any(row["type"] == "task.cancelled" for row in store.read_events(task_id=req.task_id))
    else:
        result = service.finalize(identity, body)
        assert result["status"] == "cancelled"
        assert attempts == 2
        assert service.finalize(identity, body) == result
        assert len([row for row in store.read_events(task_id=req.task_id) if row["type"] == "task.cancelled"]) == 1
