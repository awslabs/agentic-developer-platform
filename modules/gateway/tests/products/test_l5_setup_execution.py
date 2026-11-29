"""Setup authority, native evidence and retry behavior, independent of a live AWS run."""

import json
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from fastapi import HTTPException

from src.agentauth.task_setup_policy import admitted_setup_tools
from src.l5_setup_execution_results import native_reads
from src.l5_setup_repository_reader import search_page
from src.l5_setup_task_execution import advance, task_owner
from src.l5_setup_task_scope import SetupReadOwner

# The shared fixture uses both SQLite with foreign keys and a real PostgreSQL
# server. Provider calls remain fixtures; the journal/config transactions are real.
from tests.l5 import test_devops_alarm_operations as alarm_fixtures
from tests.products import test_l5_devops_setup_activation as setup_fixtures

pg_server = alarm_fixtures.pg_server
pg_url = alarm_fixtures.pg_url
selected_alarm = alarm_fixtures.selected_alarm
api_setup = setup_fixtures.api_setup
l5_owner = setup_fixtures.l5_owner

ACCOUNT = "123456789012"
TARGET = f"arn:aws:lambda:us-east-1:{ACCOUNT}:function:example"
LOGS = f"arn:aws:logs:us-east-1:{ACCOUNT}:log-group:/aws/lambda/example:*"


def test_execution_tool_requires_explicit_new_prepared_mode():
    task = {"persona": "agent-task-l5-setup", "input_payload": {"inputs": {"l5_setup": {"discovery": {"version": 2}}}}}
    assert admitted_setup_tools(task) == {"l5_setup.inspect"}
    context = task["input_payload"]["inputs"]["l5_setup"]
    context["execution"] = {"mode": "configure_and_test"}
    assert admitted_setup_tools(task) == {"l5_setup.inspect", "l5_setup.execute"}
    context["discovery"]["version"] = 1
    assert admitted_setup_tools(task) == {"l5_setup.inspect"}
    task["persona"] = "agent-task-investigator"
    assert not admitted_setup_tools(task)


def test_setup_argument_correction_uses_context_and_never_rewrites_native_journal():
    from src.l5_setup_task_execution import document_correction

    context = {
        "schema_version": "l5.setup-autofill.v1",
        "context_id": "prepared",
        "capability": "release_readiness",
        "current_values": {},
        "evidence": [{"id": "repository", "kind": "repository", "value": {"branch": "main", "head_revision": "a" * 40}}],
    }
    journal = {"phase": "discovering", "effects": {}}
    scope = SimpleNamespace(context=context, draft=SimpleNamespace(task={"execution": deepcopy(journal), "inspections": []}))
    document = {key: context[key] for key in ("schema_version", "context_id", "capability")}
    document.update(values={"head_revision": "invented"}, sources={"head_revision": "repository"}, notes=[])
    result = document_correction(scope, document)
    assert result["evidence"][0]["value"]["changes_made"] is False
    document["values"]["head_revision"] = "a" * 40
    assert document_correction(scope, document) is None
    assert scope.draft.task["execution"] == journal


@pytest.mark.parametrize("change", ["source_list", "extra_field", "wrong_context", "unbound_value"])
def test_candidate_document_transport_does_not_weaken_native_validation(change):
    from src.l5_setup_task_execution import document_correction

    values = {"binding_id": "space", "workload_kind": "ecs", "resource_arn": "workload", "telemetry_arn": "logs", "reader_mode": "managed"}
    context = {
        "schema_version": "l5.setup-autofill.v1",
        "context_id": "prepared",
        "capability": "investigation",
        "current_values": {},
        "evidence": [{"id": "selected", "kind": "investigation_target", "value": values}],
    }
    journal = {"phase": "discovering", "effects": {}}
    scope = SimpleNamespace(context=context, draft=SimpleNamespace(task={"execution": deepcopy(journal), "inspections": []}))
    valid = {key: context[key] for key in ("schema_version", "context_id", "capability")}
    valid.update(values=deepcopy(values), sources={key: "selected" for key in values}, notes=[])
    invalid = deepcopy(valid)
    if change == "source_list":
        invalid["sources"]["resource_arn"] = ["selected"]
    elif change == "extra_field":
        invalid["unexpected"] = "not accepted"
    elif change == "wrong_context":
        invalid["context_id"] = "another-preparation"
    else:
        invalid["values"]["resource_arn"] = "another-workload"
    assert document_correction(scope, invalid)["evidence"][0]["value"]["changes_made"] is False
    assert scope.draft.task["execution"] == journal
    assert document_correction(scope, valid) is None
    assert scope.draft.task["execution"] == journal


async def test_read_actor_or_forged_properties_do_not_gain_write_authority():
    backend = SimpleNamespace(actor=SetupReadOwner("tenant", "owner"), check_setup=AsyncMock(return_value=True))
    assert not await task_owner(backend, "p", "j", "devops")
    backend.check_setup.assert_not_awaited()


def test_search_preserves_commit_scope_and_reports_truncation():
    entries = [
        {"path": "modules/runtime/main.tf", "type": "blob", "mode": "100644"},
        {"path": "runtime/private.key", "type": "blob", "mode": "100644"},
        {"path": "runtime/link.tf", "type": "blob", "mode": "120000"},
    ]
    result = search_page(entries, "runtime", "a" * 40, 0, complete=False, next_offset=1000)[0]["value"]
    assert result["entries"] == [{"path": "modules/runtime/main.tf", "kind": "file"}]
    assert result["revision"] == "a" * 40
    assert result["complete"] is False and result["next_offset"] == 1000


def native_report():
    records = []
    for identity, service, operation, params, response in [
        ("function", "lambda", "get_function", {"FunctionName": TARGET}, {"Configuration": {"FunctionArn": TARGET, "State": "Active"}}),
        ("logs", "logs", "filter_log_events", {"logGroupName": "/aws/lambda/example"}, {"events": []}),
    ]:
        records.append(
            {
                "recordType": "message",
                "content": json.dumps(
                    {
                        "content": [
                            {
                                "type": "tool_use",
                                "id": identity,
                                "tool_name": "use_aws",
                                "input": {
                                    "aws_account_id": ACCOUNT,
                                    "aws_region": "us-east-1",
                                    "service_name": service,
                                    "operation_name": operation,
                                    "parameters": params,
                                },
                            },
                            {"type": "tool_result", "id": identity, "status": "success", "content": [{"text": json.dumps({ACCOUNT: response})}]},
                        ]
                    }
                ),
            }
        )
    return {"journal_records": records}


def test_native_read_verification_requires_real_matching_responses():
    report = native_report()
    assert native_reads(report, TARGET, LOGS) == ["logs", "workload"]
    changed = deepcopy(report)
    message = json.loads(changed["journal_records"][0]["content"])
    message["content"][1]["content"] = [{"text": json.dumps({ACCOUNT: {"error": "AccessDenied"}})}]
    changed["journal_records"][0]["content"] = json.dumps(message)
    assert native_reads(changed, TARGET, LOGS) == ["logs"]
    message["content"][1]["status"] = "error"
    message["content"][1]["content"] = [{"text": json.dumps({ACCOUNT: {"State": "Active"}})}]
    changed["journal_records"][0]["content"] = json.dumps(message)
    assert native_reads(changed, TARGET, LOGS) == ["logs"]
    assert native_reads(report, TARGET.replace(ACCOUNT, "000000000000"), LOGS) == []
    assert native_reads({"journal_records": []}, TARGET, LOGS) == []


async def test_committed_configuration_recovery_never_replays_setup(monkeypatch):
    from src import l5_setup_task_execution as execution

    persist = AsyncMock()
    configure = AsyncMock()
    monkeypatch.setattr(execution, "persist", persist)
    monkeypatch.setattr(execution, "configure", configure)
    journal = {"phase": "configuring", "effects": {"configuration": {"revision": 7, "hash": "a" * 64}}}
    result = await advance(SimpleNamespace(context={"execution": {"mode": "configure_and_test"}}), Mock(), journal)
    assert result["phase"] == "authorizing"
    configure.assert_not_awaited()
    persist.assert_awaited_once()


async def test_unknown_test_outcome_keeps_same_operation_key(monkeypatch):
    from src import l5_devops_alarm_operations as alarms

    operation = AsyncMock(side_effect=HTTPException(409, detail={"code": "alarm_test_outcome_unknown"}))
    monkeypatch.setattr(alarms, "operate", operation)
    scope = SimpleNamespace(
        context={"product_id": "p", "project_id": "j", "context_id": "context", "execution": {"mode": "configure_and_test", "binding_id": "binding"}}
    )
    journal = {"phase": "testing", "effects": {}, "configuration_revision": 7, "alarm_arn": "arn:alarm:example"}
    for _ in range(2):
        with pytest.raises(HTTPException):
            await advance(scope, Mock(), journal)
    assert journal["phase"] == "testing" and not journal["effects"]
    assert [call.args[-1] for call in operation.await_args_list] == ["setup-test-context", "setup-test-context"]


@pytest.mark.parametrize(
    "path,expected",
    [("README.md", False), (".adp-deploy-state.json", False), ("infra/runtime/main.tf", True), (".github/workflows/deploy.yml", True)],
)
def test_execution_requires_source_definition_instead_of_operator_notes(path, expected):
    from src.l5_setup_task_execution import definition_evidence

    assert definition_evidence({"kind": "repository_file", "value": {"path": path, "available": True}}) is expected


@pytest.mark.parametrize("concurrent_edit", [False, True])
async def test_configuration_and_setup_receipt_commit_atomically(selected_alarm, concurrent_edit):
    from l5_services.api.configuration import ConfigurationStore
    from l5_services.models.configuration import Configuration, ConfigurationReceipt, ConfigurationVersion
    from l5_services.models.setup_draft import SetupDraft
    from sqlalchemy import select, update

    from src.l5_setup_task_execution import capture_configuration

    db = selected_alarm.backend.db
    draft = SetupDraft(
        tenant_id="tenant",
        draft_id="draft",
        product_id="product",
        project_id="project",
        owner_id="owner",
        service_id="devops",
        capability="investigation",
        revision=1,
        selection={},
        values={},
        task={"execution": {"phase": "configuring", "effects": {}}},
    )
    db.add(draft)
    await db.commit()
    scope = SimpleNamespace(db=db, draft=draft)
    journal = deepcopy(draft.task["execution"])
    store = ConfigurationStore(db, "tenant", "owner")

    async def capture(session, config, version, receipt):
        await capture_configuration(scope, journal, version, receipt)

    store.capture_edit_commit = capture
    config, previous = await store.current("product", "project", "devops")
    if concurrent_edit:
        await db.execute(update(SetupDraft).values(task={"execution": {"phase": "stopped"}}).execution_options(synchronize_session=False))
        await db.commit()
    receipt = ConfigurationReceipt(
        tenant_id="tenant",
        product_id="product",
        project_id="project",
        service_id="devops",
        principal_id="owner",
        operation="edit",
        idempotency_key="configuration-key",
        configuration_id="config",
        revision=2,
        request_hash="b" * 64,
    )

    async def edit():
        return await store.append(
            config, previous, {**previous.settings, "enabled": False}, [], [], "disabled", '"' + previous.hash + '"', receipt=receipt
        )

    if concurrent_edit:
        with pytest.raises(HTTPException) as error:
            await edit()
        assert error.value.detail["code"] == "setup_execution_changed"
    else:
        await edit()
    # A fresh read represents recovery after the response was lost.
    db.expire_all()
    config = await db.get(Configuration, ("tenant", "config"))
    draft = await db.get(SetupDraft, ("tenant", "draft"))
    version = await db.get(ConfigurationVersion, ("tenant", "config", 2))
    recorded = await db.scalar(select(ConfigurationReceipt).where(ConfigurationReceipt.idempotency_key == "configuration-key"))
    if concurrent_edit:
        assert config.current_revision == 1 and version is None and recorded is None
        assert draft.task["execution"]["phase"] == "stopped"
    else:
        assert config.current_revision == 2 and recorded.revision == 2
        assert draft.task["execution"]["configuration_hash"] == version.hash
        assert draft.task["execution"]["effects"]["configuration"]["key"] == "configuration-key"


async def test_setup_owner_rechecks_current_configuration_and_expiry(selected_alarm):
    from datetime import UTC, datetime, timedelta

    from src.l5_setup_task_execution import SetupExecutionBackend

    f = selected_alarm
    scope = SimpleNamespace(
        db=f.backend.db,
        draft=SimpleNamespace(tenant_id="tenant", task={"execution": {"configuration_hash": "a" * 64}}),
        backend=SimpleNamespace(actor=SetupReadOwner("tenant", "owner")),
        context={
            "product_id": "product",
            "project_id": "project",
            "execution": {"configuration_id": "config", "expires_at": (datetime.now(UTC) + timedelta(hours=1)).isoformat()},
        },
    )
    current = AsyncMock(return_value=scope)
    backend = SetupExecutionBackend(scope, current, SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace())))
    assert await backend.require_setup_owner("product", "project", "devops")
    scope.context["execution"]["expires_at"] = (datetime.now(UTC) - timedelta(seconds=1)).isoformat()
    with pytest.raises(HTTPException) as error:
        await backend.require_setup_owner("product", "project", "devops")
    assert error.value.detail["code"] == "setup_execution_expired"
    scope.context["execution"]["expires_at"] = (datetime.now(UTC) + timedelta(hours=1)).isoformat()
    f.version.hash = "b" * 64
    await f.backend.db.commit()
    with pytest.raises(HTTPException) as error:
        await backend.require_setup_owner("product", "project", "devops")
    assert error.value.detail["code"] == "setup_configuration_changed"
    current.side_effect = HTTPException(403, detail={"code": "owner_revoked"})
    with pytest.raises(HTTPException) as error:
        await backend.require_setup_owner("product", "project", "devops")
    assert error.value.detail["code"] == "owner_revoked"


def test_transition_identity_uses_cloudwatch_history_timestamp():
    from datetime import UTC, datetime
    from hashlib import sha256

    from src.l5_setup_execution_results import transition_events

    stamp = datetime(2026, 1, 1, 12, 0, 1, 123000, tzinfo=UTC)
    reason = "ADP controlled alarm-routing test operation. No workload failure was injected."
    history = {"AlarmHistoryItems": [{"Timestamp": stamp, "HistoryData": json.dumps({"newState": {"stateValue": "ALARM", "stateReason": reason}})}]}
    assert transition_events(history, "alarm", "operation") == {"cloudwatch:" + sha256(f"alarm:{stamp.isoformat()}:ALARM".encode()).hexdigest()}
    assert transition_events(history, "alarm", "different-operation") == set()


async def test_reader_follows_the_retained_resource_selection_shape(monkeypatch):
    from datetime import UTC, datetime, timedelta

    from src import l5_devops_resource_revalidation as validation
    from src import l5_setup_deployment_reader as reader

    selection = {
        "account_id": ACCOUNT,
        "region": "us-east-1",
        "role_arn": f"arn:aws:iam::{ACCOUNT}:role/reader",
        "setup_role_arn": f"arn:aws:iam::{ACCOUNT}:role/host",
        "connection_ref": {},
        "workload_kind": "lambda",
        "resource_arn": TARGET,
        "telemetry_arn": LOGS,
    }
    receipt = SimpleNamespace(resource_observation={"resource_selection": selection})
    db = SimpleNamespace(scalars=AsyncMock(return_value=Mock(all=lambda: [receipt])))
    binding = SimpleNamespace(tenant_id="tenant", binding_id="binding")
    service = SimpleNamespace(selected_binding=AsyncMock(return_value=binding))
    monkeypatch.setattr(reader, "SetupDevopsReader", lambda scope: service)
    revalidate = AsyncMock(return_value=SimpleNamespace(valid_until=datetime.now(UTC) + timedelta(minutes=5)))
    monkeypatch.setattr(validation, "revalidate", revalidate)
    scope = SimpleNamespace(db=db, owner_id="owner", context={"evidence": [{"id": "target", "kind": "investigation_target", "value": selection}]})
    result = await reader.inspect_deployment(scope, {"kind": "reader", "target_id": "target"})
    assert result[0]["kind"] == "reader_capabilities"
    assert result[0]["value"]["verified"] is True
    assert {op["action"] for op in result[0]["value"]["operations"]} == {"lambda:GetFunction", "logs:FilterLogEvents"}
    revalidate.assert_awaited_once_with(db, binding, receipt, "owner")


async def test_task_owner_uses_product_backend_without_fabricated_login(api_setup, db_session, l5_owner):
    from datetime import UTC, datetime, timedelta

    from src.auth.l5_owner_delegation import _owner
    from src.l5_setup_task_execution import SetupExecutionBackend

    setup = api_setup
    scope = SimpleNamespace(
        db=db_session,
        backend=SimpleNamespace(actor=SetupReadOwner(setup.tenant, l5_owner.user_id, l5_owner.team_id)),
        draft=SimpleNamespace(tenant_id=setup.tenant, task={"execution": {"configuration_hash": setup.draft["hash"]}}),
        context={
            "product_id": setup.fixture.product_id,
            "project_id": setup.fixture.project_id,
            "execution": {"configuration_id": setup.draft["configuration_id"], "expires_at": (datetime.now(UTC) + timedelta(hours=1)).isoformat()},
        },
    )
    current = AsyncMock(return_value=scope)
    backend = SetupExecutionBackend(scope, current, SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace())))
    config, version = await _owner(backend, setup.fixture.product_id, setup.fixture.project_id, "devops")
    assert config.configuration_id == setup.draft["configuration_id"]
    result = await backend.save(
        setup.fixture.product_id,
        setup.fixture.project_id,
        "devops",
        deepcopy(version.settings),
        "setup-backend-check",
        None,
        '"' + version.hash + '"',
    )
    assert result["configuration_id"] == config.configuration_id
    assert backend.actor.auth_source == "prepared_setup_task" and backend.actor.token_use == "task_read"
    current.side_effect = HTTPException(403, detail={"code": "owner_revoked"})
    with pytest.raises(HTTPException) as error:
        await _owner(backend, setup.fixture.product_id, setup.fixture.project_id, "devops")
    assert error.value.detail["code"] == "owner_revoked"


@pytest.mark.parametrize("mixed", [False, True])
async def test_generated_alarm_trigger_matches_manual_environment_contract(selected_alarm, monkeypatch, mixed):
    from l5_services.devops_configuration import validate_alarm_selections
    from l5_services.models.setup_draft import SetupDraft

    from src import l5_backend_devops, l5_devops_alarms
    from src.l5_setup_task_execution import configure

    f = selected_alarm
    environment = {"record_id": "environment"}
    manual = {**f.manual, "environment_ref": environment}
    release = {"kind": "manual", "capability": "release_readiness", "binding_id": "binding", "source_refs": [{"record_id": "repository"}]}
    triggers = [release, manual] if mixed else [manual]
    f.version.settings = {"enabled": True, "devops": {"region": "us-east-1", "accounts": [{"account_id": ACCOUNT}], "trigger_policies": triggers}}
    f.version.settings["limits"] = {"max_cost": "1.00", "policy_ref": {"record_id": "old-budget-reference"}}
    await f.backend.db.commit()
    draft = SetupDraft(
        tenant_id="tenant",
        draft_id="draft",
        product_id="product",
        project_id="project",
        owner_id="owner",
        service_id="devops",
        capability="investigation",
        revision=1,
        selection={},
        values={},
        task={"execution": {"phase": "validating", "effects": {}}},
    )
    f.backend.db.add(draft)
    await f.backend.db.commit()
    alarm = f"arn:aws:cloudwatch:us-east-1:{ACCOUNT}:alarm:adp-devops-fixture"
    scope = SimpleNamespace(
        db=f.backend.db,
        draft=draft,
        context={
            "product_id": "product",
            "project_id": "project",
            "context_id": "fixture",
            "current_values": {"investigation_guidance": "Preserve this owner instruction."},
            "execution": {
                "binding_id": "binding",
                "binding_generation": 1,
                "configuration_id": "config",
                "configuration_revision": 1,
                "resource_arn": TARGET,
            },
        },
    )
    monkeypatch.setattr(l5_backend_devops, "DevopsService", lambda backend: f.service)
    monkeypatch.setattr(l5_devops_alarms, "receiver_health", AsyncMock())
    monkeypatch.setattr(l5_devops_alarms, "read_alarms", AsyncMock(return_value=[{"alarm_arn": alarm, "alarm_revision": "a" * 64}]))
    f.backend.store = Mock()
    f.backend.save = AsyncMock()
    journal = {
        **draft.task["execution"],
        "plan": {
            "alarm_arn": alarm,
            "budget_ref": {"record_id": "budget-fixture"},
            "document": {"values": {}},
            "reader": {"operations": [{"action": "lambda:GetFunction"}, {"action": "logs:FilterLogEvents"}]},
        },
    }
    await configure(scope, f.backend, journal)
    settings = f.backend.save.call_args.args[3]
    assert settings["limits"] == {"max_cost": "1.00", "policy_ref": {"record_id": "budget-fixture"}}
    automatic = [trigger for trigger in settings["devops"]["trigger_policies"] if trigger["kind"] == "native_event"]
    assert settings["devops"]["trigger_policies"][:-1] == triggers
    validate_alarm_selections(settings["devops"], manual, automatic, environment)
    assert automatic[0]["environment_refs"] == [environment]
    assert settings["devops"]["incident_sources"][0]["investigation_guidance"].endswith("Preserve this owner instruction.")


def test_aws_filtered_workload_response_retains_field_provenance():
    report = native_report()
    message = json.loads(report["journal_records"][0]["content"])
    message["content"][0]["input"]["jmespath_filter"] = "Configuration.{state:State,hash:CodeSha256}"
    message["content"][1]["content"] = [{"text": json.dumps({ACCOUNT: {"state": "Active", "hash": "verified-code-digest"}})}]
    report["journal_records"][0]["content"] = json.dumps(message)
    assert native_reads(report, TARGET, LOGS) == ["logs", "workload"]
    for query in [
        "Configuration.{state:'Active',hash:'invented'}",
        "Unrelated.{state:State,hash:CodeSha256}",
        "Configuration.{state:LastUpdateStatus,hash:CodeSha256}",
    ]:
        message["content"][0]["input"]["jmespath_filter"] = query
        report["journal_records"][0]["content"] = json.dumps(message)
        assert native_reads(report, TARGET, LOGS) == ["logs"]
