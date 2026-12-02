"""Native publication diagnostics are owner/attempt bound and cannot assert success."""

import json
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from src.tasks import publication_status
from src.tasks.records import payload_digest
from src.tasks.store import TaskStoreError, _protected_grant_digest

from .conftest import OTHER_ATTEMPT, OTHER_TENANT, TASK, make_record


class Fixture:
    def __init__(self):
        self.record = make_record(latest_sequence=10)
        self.task = {
            **publication_status.identity(self.record),
            "scope": {"tenant": self.record.tenant_id, "canonical_principal": self.record.owner_principal_id},
            "tool_grants": ["change.create"],
        }
        self.grant = {
            **publication_status.identity(self.record),
            **self.task["scope"],
            "record_type": "TASK_RUN_GRANT",
            "schema_version": "1.0",
            "request_digest": "a" * 64,
            "persona": self.record.persona,
            "input": {},
            "model_binding": {},
            "limits": {},
            "capabilities": [],
            "tool_grants": ["change.create"],
            "repository_binding": {"alias": "application", "binding": {"repository": "example/repo"}},
        }
        self.task["grant_digest"] = _protected_grant_digest(self.grant)
        binding = {
            "identity": {**publication_status.identity(self.record), **self.task["scope"]},
            "repository_binding": self.grant["repository_binding"],
        }
        self.row = {
            "record_type": "TASK_PUBLICATION",
            "schema_version": "1.0",
            "operation_status": "unknown",
            "automatic_replay_permitted": False,
            "binding": binding,
            "request_digest": payload_digest(binding),
            "failure_diagnostic": {"stage": "ref_create", "category": "workflows_permission_required", "http_status": 403},
            "owner_token": "private-owner-token",
            "untrusted_provider_text": "private URL or response body",
        }
        self.repository = SimpleNamespace(
            read_task=Mock(side_effect=lambda _: self.task),
            _get=Mock(side_effect=lambda *_: self.row),
            _get_authority=Mock(side_effect=lambda *_: self.grant),
        )
        self.store = SimpleNamespace(read_publication_status=lambda record: publication_status.read(self.repository, record))

    def snapshot(self):
        return publication_status.snapshot(self.store, self.record)


def test_exact_journal_projects_only_bounded_unknown_status(contract):
    fixture = Fixture()
    result = fixture.snapshot()
    assert result["operation_status"] == "unknown" and result["automatic_replay_permitted"] is False
    assert result["failure_diagnostic"] == fixture.row["failure_diagnostic"]
    assert "private" not in json.dumps(result)
    assert contract(result, "publication-status.schema.json#/$defs/snapshot") == []
    assert "repository_binding" not in fixture.task
    del fixture.row["failure_diagnostic"]
    assert fixture.snapshot()["failure_diagnostic"] is None, "Historical journals must not acquire an invented cause"


@pytest.mark.parametrize("fault", ["owner", "tenant", "attempt", "digest", "binding", "replay", "category", "status", "extra", "malformed"])
def test_wrong_or_malformed_journal_cannot_become_a_diagnostic(fault, contract):
    fixture = Fixture()
    if fault == "owner":
        fixture.row["binding"]["identity"]["canonical_principal"] = "other"
    elif fault == "tenant":
        fixture.row["binding"]["identity"]["tenant"] = "other"
    elif fault == "attempt":
        fixture.row["binding"]["identity"]["runtime_attempt_id"] = OTHER_ATTEMPT
    elif fault == "digest":
        fixture.row["request_digest"] = "0" * 64
    elif fault == "binding":
        fixture.grant["repository_binding"] = {"alias": "other"}
    elif fault == "replay":
        fixture.row["automatic_replay_permitted"] = True
    elif fault == "category":
        fixture.row["failure_diagnostic"]["category"] = "private provider details"
    elif fault == "status":
        fixture.row["failure_diagnostic"]["http_status"] = True
    elif fault == "extra":
        fixture.row["failure_diagnostic"]["message"] = "private provider details"
    else:
        fixture.row["binding"] = None
    result = fixture.snapshot()
    assert result["status"] == "unavailable" and result["operation_status"] is None and result["failure_diagnostic"] is None
    assert "private" not in json.dumps(result)
    assert contract(result, "publication-status.schema.json#/$defs/snapshot") == []


@pytest.mark.parametrize("status", ["pending", "confirmed"])
def test_diagnostic_does_not_replace_pending_or_confirmed_receipts(status):
    fixture = Fixture()
    fixture.row["operation_status"] = status
    assert fixture.snapshot() is None


def test_unadmitted_task_does_not_read_publication_journal():
    fixture = Fixture()
    fixture.task["tool_grants"] = []
    fixture.grant["tool_grants"] = []
    fixture.task["grant_digest"] = _protected_grant_digest(fixture.grant)
    assert fixture.snapshot() is None
    fixture.repository._get.assert_not_called()
    fixture.repository._get_authority.assert_not_called()


@pytest.mark.parametrize("fault", ["owner", "tenant", "attempt", "missing", "digest"])
def test_wrong_or_missing_native_grant_is_unavailable(fault):
    fixture = Fixture()
    if fault == "owner":
        fixture.grant["canonical_principal"] = "other-owner"
    elif fault == "tenant":
        fixture.grant["tenant"] = "other-tenant"
    elif fault == "attempt":
        fixture.grant["runtime_attempt_id"] = OTHER_ATTEMPT
    elif fault == "missing":
        fixture.grant = None
    else:
        fixture.task["grant_digest"] = "0" * 64
    assert fixture.snapshot()["status"] == "unavailable"
    fixture.repository._get.assert_not_called()


def test_attempt_change_during_read_and_later_projection_cannot_inherit_diagnostics():
    fixture = Fixture()
    original = fixture.snapshot()

    def changed(*_):
        fixture.task["runtime_attempt_id"] = OTHER_ATTEMPT
        return fixture.row

    fixture.repository._get.side_effect = changed
    assert fixture.snapshot()["status"] == "unavailable"
    later = replace(fixture.record, runtime_attempt_id=OTHER_ATTEMPT)
    projected = publication_status.for_record(original, later)
    assert projected["runtime_attempt_id"] == OTHER_ATTEMPT
    assert projected["status"] == "unavailable" and projected["failure_diagnostic"] is None


async def test_http_projection_is_owner_authorized_and_storage_failure_is_not_success(client, store, caller, contract):
    fixture = Fixture()
    store.read_publication_status = fixture.store.read_publication_status
    response = await client.get(f"/v1/tasks/{TASK}")
    assert response.status_code == 200
    assert response.json()["publication_status"]["operation_status"] == "unknown"
    assert contract(response.json(), "public-api.schema.json#/$defs/task_snapshot") == []
    store.read_publication_status = Mock(side_effect=TaskStoreError("private storage failure"))
    response = await client.get(f"/v1/tasks/{TASK}")
    assert response.status_code == 200 and response.json()["publication_status"]["status"] == "unavailable"
    assert "private" not in response.text
    caller[0] = OTHER_TENANT
    store.read_publication_status.reset_mock()
    assert (await client.get(f"/v1/tasks/{TASK}")).status_code == 404
    store.read_publication_status.assert_not_called()


async def test_owner_revocation_during_projection_denies_response(client, store):
    fixture = Fixture()

    def revoke(record):
        result = fixture.store.read_publication_status(record)
        store.tasks[TASK] = replace(record, owner_principal_id="other-owner")
        return result

    store.read_publication_status = revoke
    assert (await client.get(f"/v1/tasks/{TASK}")).status_code == 404


async def test_sse_opening_snapshot_carries_the_same_bounded_diagnostic(contract):
    from .test_streaming import collect, make_request, make_store

    fixture = Fixture()
    store = make_store()
    store.read_publication_status = fixture.store.read_publication_status
    frames, _, _ = await collect(make_request(store), store, max_frames=1)
    raw = frames[0].decode()
    assert "id:" not in raw
    result = json.loads(raw.split("data: ")[1])
    assert result["publication_status"]["failure_diagnostic"]["category"] == "workflows_permission_required"
    assert contract(result, "events.schema.json#/$defs/sse_snapshot_frame") == []
