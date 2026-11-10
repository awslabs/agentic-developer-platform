"""Protected GitHub snapshot and effect journal, using real DynamoDB transactions."""

import json
from datetime import timedelta
from types import SimpleNamespace
from uuid import uuid4

import pytest
from botocore.exceptions import ClientError

from src.agentauth.bootstrap import BootstrapStore
from src.agentauth.codex_github_session import OperationRequest, frozen_context, operation
from tests.agentauth.test_task_harness import snapshot
from tests.tasks.test_store import AUTHORITY_TABLE, NOW, client  # noqa: F401


@pytest.fixture
def admitted(client, tmp_path):  # noqa: F811
    store = BootstrapStore(table_name=AUTHORITY_TABLE, dynamodb_client=client)
    record = SimpleNamespace(tenant_id="tenant-a", invocation_id="github-run", current_attempt=1, repo="owner/repo")
    grant = SimpleNamespace(repo_scope={"owner/repo"}, expires_at=NOW + timedelta(hours=1), is_live=lambda now: now < NOW + timedelta(hours=1))
    file = tmp_path / "catalogue.json"
    file.write_text(json.dumps({"schemaVersion": 1, "snapshots": [snapshot("architect")]}))
    env = {"ADP_CODEX_PERSONA_CATALOG_FILE": str(file), "ADP_CODEX_GITHUB_PERSONAS": "agent-codex-architect"}
    client.put_item(
        TableName=AUTHORITY_TABLE,
        Item={
            "pk": {"S": "TENANT#tenant-a"},
            "sk": {"S": "EXEC#github-run"},
            "persona": {"S": "agent-codex-architect"},
            "issue_number": {"N": "12"},
            "provider_repository_id": {"N": "123"},
        },
    )
    return store, record, grant, env, file


def test_snapshot_is_frozen_across_configuration_changes(admitted):
    store, record, grant, env, file = admitted
    original = frozen_context(store, record, grant, env, now=NOW)
    assert original["persona"] == "agent-codex-architect"
    assert original["repository"] == "owner/repo"
    assert original["issue"] == 12
    assert original["capabilities"] == ["artifacts.publish", "repository.read", "story.create"]
    file.write_text("changed invalid configuration")
    assert frozen_context(store, record, grant, env, now=NOW) == original


@pytest.mark.parametrize("mode", ["disabled", "repository", "expired", "unsupported"])
def test_admission_refuses_missing_authority(admitted, mode):
    store, record, grant, env, file = admitted
    if mode == "disabled":
        env["ADP_CODEX_GITHUB_PERSONAS"] = ""
    elif mode == "repository":
        grant.repo_scope = {"another/repo"}
    elif mode == "expired":
        grant.is_live = lambda now: False
    else:
        file.write_text(json.dumps({"schemaVersion": 1, "snapshots": [snapshot("operations")]}))
    with pytest.raises(ValueError):
        frozen_context(store, record, grant, env, now=NOW)


def claim(kind="model", **kwargs):
    return OperationRequest(operation_id=uuid4(), request_digest="a" * 64, action="claim", kind=kind, **kwargs)


@pytest.mark.parametrize("persona", ["product", "intent-refinement", "architect", "pm"])
@pytest.mark.parametrize("authority", ["gitlab_event", "gate_decision"])
def test_gitlab_persona_session_uses_its_provider_identity_and_independent_journal(admitted, persona, authority):
    store, record, grant, env, file = admitted
    selected = "agent-codex-" + persona
    file.write_text(json.dumps({"schemaVersion": 1, "snapshots": [snapshot(persona)]}))
    grant.authority = SimpleNamespace(kind=authority)
    item = store._read("TENANT#tenant-a", "EXEC#github-run")
    item["persona"] = {"S": selected}
    item["gitlab_binding"] = {"S": json.dumps({"instance": "https://adp.example/gitlab", "personas": [selected]})}
    store.client.put_item(TableName=store.table, Item=item)
    env["ADP_CODEX_GITHUB_PERSONAS"] = ""
    context = frozen_context(store, record, grant, env, now=NOW)
    assert context["provider"] == "gitlab"
    assert context["providerInstance"] == "https://adp.example/gitlab"
    assert context["persona"] == selected
    assert store._read("TENANT#tenant-a", "CODEX_GITHUB#github-run") is None
    request = claim("report")
    assert operation(store, record, request) == {"status": "admitted"}
    operation(store, record, request.model_copy(update={"action": "settle", "result": "published"}))
    with pytest.raises(ClientError):
        operation(store, record, claim())
    grant.authority.kind = "github_event"
    with pytest.raises(ValueError, match="authority"):
        frozen_context(store, record, grant, env, now=NOW)


def test_gitlab_planning_receipts_cannot_alias_another_instance(admitted):
    store, record, grant, env, _ = admitted
    grant.authority = SimpleNamespace(kind="gitlab_event")
    item = store._read("TENANT#tenant-a", "EXEC#github-run")
    for index, instance in enumerate(["https://first.example/gitlab", "https://second.example/gitlab"]):
        record.invocation_id = f"gitlab-run-{index}"
        item["sk"] = {"S": f"EXEC#{record.invocation_id}"}
        item["gitlab_binding"] = {"S": json.dumps({"instance": instance, "personas": ["agent-codex-architect"]})}
        store.client.put_item(TableName=store.table, Item=item)
        frozen_context(store, record, grant, env, now=NOW)
        request = claim("planning", effect_key="story-create:audit")
        assert operation(store, record, request) == {"status": "admitted"}
        operation(store, record, request.model_copy(update={"action": "settle", "result": f"story-{index}"}))


def test_effect_is_reserved_before_execution_and_unknown_result_blocks_replay(admitted):
    store, record, grant, env, _ = admitted
    frozen_context(store, record, grant, env, now=NOW)
    request = claim()
    assert operation(store, record, request) == {"status": "admitted"}
    with pytest.raises(ValueError, match="reconciliation"):
        operation(store, record, request)
    with pytest.raises(ClientError):
        operation(store, record, claim())
    settled = request.model_copy(update={"action": "settle", "result": '{"output":"verified"}'})
    receipt = operation(store, record, settled)
    assert receipt["status"] == "confirmed"
    assert operation(store, record, settled) == receipt
    assert operation(store, record, request) == receipt
    with pytest.raises(ValueError, match="conflict"):
        operation(store, record, settled.model_copy(update={"result": "changed"}))
    assert operation(store, record, claim()) == {"status": "admitted"}


def test_report_finalization_fences_all_further_model_work(admitted):
    store, record, grant, env, _ = admitted
    frozen_context(store, record, grant, env, now=NOW)
    request = claim("report")
    operation(store, record, request)
    operation(store, record, request.model_copy(update={"action": "settle", "result": "published"}))
    with pytest.raises(ClientError):
        operation(store, record, claim())


def test_replacement_worker_cannot_restart_an_interrupted_model_run(admitted):
    store, record, grant, env, _ = admitted
    frozen_context(store, record, grant, env, now=NOW)
    operation(store, record, claim())
    record.current_attempt = 2
    with pytest.raises(ValueError, match="reconciliation"):
        frozen_context(store, record, grant, env, now=NOW)


@pytest.mark.parametrize("kind", ["model", "tool"])
def test_operations_continue_beyond_legacy_ceilings(admitted, kind):
    store, record, grant, env, _ = admitted
    frozen_context(store, record, grant, env, now=NOW)
    for _ in range(40):
        request = claim(kind)
        operation(store, record, request)
        operation(store, record, request.model_copy(update={"action": "settle", "result": "done"}))
    assert operation(store, record, claim(kind)) == {"status": "admitted"}


def test_live_runtime_uses_process_environment_when_no_override(admitted, monkeypatch):
    store, record, grant, env, _ = admitted
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    assert frozen_context(store, record, grant, None, now=NOW)["persona"] == "agent-codex-architect"
    # An explicit empty override must not inherit ambient grants.
    with pytest.raises(ValueError, match="disabled"):
        frozen_context(store, record, grant, {}, now=NOW)


def test_planning_effect_receipts_survive_new_invocation(admitted):
    store, record, grant, env, _ = admitted
    frozen = frozen_context(store, record, grant, env, now=NOW)
    request = claim("planning", effect_key="story-create:audit")
    operation(store, record, request)
    receipt = operation(store, record, request.model_copy(update={"action": "settle", "result": '{"number":42}'}))
    other = SimpleNamespace(**{**vars(record), "invocation_id": "second-run"})
    store.client.put_item(
        TableName=store.table, Item={"pk": {"S": "TENANT#tenant-a"}, "sk": {"S": "CODEX_GITHUB#second-run"}, "context": {"S": json.dumps(frozen)}}
    )
    assert operation(store, other, claim("planning", effect_key="story-create:audit")) == receipt
    with pytest.raises(ValueError, match="conflict"):
        operation(store, other, claim("planning", effect_key="story-create:audit").model_copy(update={"request_digest": "b" * 64}))


def test_planning_effects_are_persona_scoped_and_pending_is_not_replayed(admitted):
    store, record, grant, env, _ = admitted
    frozen_context(store, record, grant, env, now=NOW)
    with pytest.raises(ValueError, match="unavailable"):
        operation(store, record, claim("planning", effect_key="dispatch:42"))
    operation(store, record, claim("planning", effect_key="story-create:audit"))
    with pytest.raises(ValueError, match="reconciliation"):
        operation(store, record, claim("planning", effect_key="story-create:audit"))


def test_large_model_receipt_is_preserved_and_replayed_without_truncation(admitted):
    store, record, grant, env, _ = admitted
    frozen_context(store, record, grant, env, now=NOW)
    request = claim()
    operation(store, record, request)
    result = json.dumps({"output": "complete report " * 8000})
    settled = request.model_copy(update={"action": "settle", "result": result})
    receipt = operation(store, record, settled)
    assert receipt == {"status": "confirmed", "result": result}
    assert operation(store, record, request) == receipt


def test_operations_story_freezes_actions_capabilities_only_with_feature_flag(admitted):
    store, record, grant, env, file = admitted
    store.client.update_item(
        TableName=AUTHORITY_TABLE,
        Key={"pk": {"S": "TENANT#tenant-a"}, "sk": {"S": "EXEC#github-run"}},
        UpdateExpression="SET persona = :persona",
        ExpressionAttributeValues={":persona": {"S": "agent-codex-operations"}},
    )
    file.write_text(json.dumps({"schemaVersion": 1, "snapshots": [snapshot("operations-story")]}))
    with pytest.raises(ValueError, match="unsupported"):
        frozen_context(store, record, grant, env, now=NOW)
    env["ADP_ENGINE_OPERATIONS_EXECUTOR"] = "true"
    result = frozen_context(store, record, grant, env, now=NOW)
    assert result["persona"] == "agent-codex-operations"
    assert result["capabilities"] == [
        "artifacts.publish",
        "repository.read",
        "actions.read",
        "actions.write",
        "repository.write",
        "change.create",
        "change.merge",
    ]
    assert json.loads(result["snapshot"]["definition"])["key"] == "gpt-operations-story"


def test_gitlab_operations_scope_is_required_expiring_and_frozen(admitted):
    from pathlib import Path

    store, record, grant, env, file = admitted
    catalogue = json.loads((Path(__file__).parents[2] / "src/agentauth/codex-github-catalogue.json").read_text())
    file.write_text(json.dumps(catalogue))
    grant.authority = SimpleNamespace(kind="gitlab_event")
    item = store._read("TENANT#tenant-a", "EXEC#github-run")
    item["persona"] = {"S": "agent-codex-operations"}
    binding = {"instance": "https://adp.example/gitlab", "personas": ["agent-codex-operations"]}
    item["gitlab_binding"] = {"S": json.dumps(binding)}
    store.client.put_item(TableName=store.table, Item=item)
    with pytest.raises(ValueError, match="scope"):
        frozen_context(store, record, grant, env, now=NOW)
    scope = {
        "issue": 12,
        "ref": "fixture",
        "base_sha": "a" * 40,
        "paths": ["docs/fix.txt"],
        "retry_job_ids": [],
        "acceptance_jobs": ["unit"],
        "allow_merge": False,
        "expires_at": (NOW + timedelta(minutes=10)).isoformat(),
    }
    binding["operations"] = scope
    item["gitlab_binding"] = {"S": json.dumps(binding)}
    store.client.put_item(TableName=store.table, Item=item)
    context = frozen_context(store, record, grant, env, now=NOW)
    assert context["operations"] == scope
    assert context["deadlineMs"] == int((NOW + timedelta(minutes=10)).timestamp() * 1000)
    with pytest.raises(ValueError):
        frozen_context(store, record, grant, env, now=NOW + timedelta(minutes=11))
