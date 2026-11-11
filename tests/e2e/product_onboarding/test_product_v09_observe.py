"""Offline negative contracts for the independent V09 read-only observers."""

import base64
from copy import deepcopy
import hashlib
import json
from types import SimpleNamespace

import pytest

from tests.e2e.product_onboarding import product_v09_observe as observers


@pytest.fixture
def document(monkeypatch):
    content = b'{"release_target_date":"2027-01-18"}\n'
    blob = hashlib.sha1(b"blob " + str(len(content)).encode() + b"\0" + content, usedforsecurity=False).hexdigest()
    binding = {"native_id": "123:plans/financials.json"}
    reference = {"record_type": "document", "record_id": binding["native_id"], "record_revision": blob}
    responses = [
        {"id": 123, "full_name": "example/planner"},
        {"type": "file", "path": "plans/financials.json", "encoding": "base64", "size": len(content),
         "content": base64.b64encode(content).decode() + "\n", "sha": blob},
    ]
    calls = []

    def get(url, **kwargs):
        calls.append({"url": url, **kwargs})
        payload = deepcopy(responses[(len(calls) - 1) % 2])
        return SimpleNamespace(status_code=200, content=json.dumps(payload).encode(), json=lambda: payload)

    monkeypatch.setenv("GH_TOKEN", "offline-observer-credential")
    monkeypatch.setenv("GITHUB_REPOSITORY_ID", "123")
    monkeypatch.setattr(observers.requests, "get", get)
    return SimpleNamespace(binding=binding, reference=reference, responses=responses, calls=calls,
                           content=content, blob=blob)


def test_document_readback_checks_provider_identity_and_git_blob_without_disclosing_content(document):
    observe = observers.document_observer(document.binding, document.reference)
    expected = {"repository_id": "123", "native_id": document.binding["native_id"], "git_blob_sha": document.blob,
                "sha256": hashlib.sha256(document.content).hexdigest(), "size": len(document.content)}
    assert observe() == observe() == expected
    assert [call["url"] for call in document.calls] == [
        "https://api.github.com/repositories/123", "https://api.github.com/repos/example/planner/contents/plans/financials.json",
    ] * 2
    assert all(call["allow_redirects"] is False and call["timeout"] == 30 for call in document.calls)
    assert document.content.decode() not in json.dumps(expected)
    assert "offline-observer-credential" not in json.dumps(expected)


@pytest.mark.parametrize("native_id", ("456:plans/financials.json", "123:../secret", "123:/absolute", "123:dir//file",
                                        "123:dir\\file", "123:dir/./file", "123:", "123:dir/\nfile"))
def test_document_readback_rejects_unowned_or_invalid_selection_before_network(document, native_id):
    with pytest.raises(ValueError, match="authorized repository"):
        observers.document_observer({"native_id": native_id}, document.reference)
    assert document.calls == []


def test_document_readback_requires_independent_workflow_credential(document, monkeypatch):
    monkeypatch.delenv("GH_TOKEN")
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    with pytest.raises(ValueError, match="authorized repository"):
        observers.document_observer(document.binding, document.reference)
    assert document.calls == []


@pytest.mark.parametrize("status", (301, 302, 401, 403, 404, 500))
def test_document_readback_denial_and_redirect_never_produce_source_evidence(document, monkeypatch, status):
    monkeypatch.setattr(observers.requests, "get", lambda *_a, **_kw: SimpleNamespace(status_code=status))
    with pytest.raises(AssertionError, match="read is unavailable"):
        observers.document_observer(document.binding, document.reference)()


@pytest.mark.parametrize("part,change", (
    (0, {"id": 456}), (0, {"full_name": "https://elsewhere.test/repo"}), (0, {"full_name": "example/.."}),
    (1, {"type": "symlink"}), (1, {"path": "other.json"}), (1, {"size": 65537}), (1, {"size": True}),
    (1, {"encoding": "plain"}), (1, {"sha": "0" * 40}), (1, {"content": base64.b64encode(b"changed").decode()}),
))
def test_document_readback_rejects_wrong_repository_path_or_content(document, part, change):
    document.responses[part].update(change)
    with pytest.raises(AssertionError):
        observers.document_observer(document.binding, document.reference)()


@pytest.mark.parametrize("field,value", (("record_id", "123:other.json"), ("record_revision", "0" * 40)))
def test_document_readback_must_match_imported_revision(document, field, value):
    document.reference[field] = value
    with pytest.raises(AssertionError, match="differs from the imported proposal"):
        observers.document_observer(document.binding, document.reference)()


def test_document_readback_detects_change_between_observations(document):
    observe = observers.document_observer(document.binding, document.reference)
    assert observe()["git_blob_sha"] == document.blob
    changed = document.content + b" "
    document.responses[1].update(content=base64.b64encode(changed).decode(), size=len(changed),
        sha=hashlib.sha1(b"blob " + str(len(changed)).encode() + b"\0" + changed, usedforsecurity=False).hexdigest())
    with pytest.raises(AssertionError, match="differs from the imported proposal"):
        observe()


@pytest.fixture
def receipt(monkeypatch):
    key = "executed-confirmation-key"
    fixture = {"tenant_id": "tenant", "product_id": "product", "project_id": "project", "observer": {}}
    item = {"id": "operation", "step_id": "financials", "action": "confirm", "confirmed_paths": ["/configuration/financials/release_target_date"],
            "profile_revision": 4, "idempotency_fingerprint": hashlib.sha256(json.dumps({"key": key}, separators=(",", ":")).encode()).hexdigest()}
    payload = {**{key: fixture[key] for key in ("tenant_id", "product_id", "project_id")}, "session_id": "session",
               "idempotency_fingerprint_algorithm": "sha256-json-key-v1", "next_cursor": None, "items": [item]}
    monkeypatch.setattr(observers, "api_json", lambda *_a, **_kw: payload)
    provider = SimpleNamespace(request=object(), base_url="https://example.test")
    record = SimpleNamespace(request=lambda request: request, cli_events=[{"command": ["adp", "onboard", "step",
        "--product", "product", "--project", "project", "--session", "session", "--section", "financials",
        "--idempotency-key", key], "exit_code": 0}])
    return SimpleNamespace(payload=payload, item=item, key=key, record=record,
        observe=lambda: observers.confirmation_receipts(provider, fixture, "session", record))


def test_receipt_correlation_uses_server_fingerprint_and_executed_key(receipt):
    assert receipt.observe() == [{**receipt.item, "idempotency_key": receipt.key}]


@pytest.mark.parametrize("fault", ("other_project", "different_command", "failed_cli", "missing_key", "duplicate_key"))
def test_receipt_requires_successful_scoped_step_execution(receipt, fault):
    command = receipt.record.cli_events[0]["command"]
    if fault == "other_project":
        command[command.index("--project") + 1] = "other-project"
    elif fault == "different_command":
        command[2] = "guide"
    elif fault == "failed_cli":
        receipt.record.cli_events[0]["exit_code"] = 1
    elif fault == "missing_key":
        command.pop()
    else:
        command.extend(["--idempotency-key", receipt.key])
    with pytest.raises(AssertionError, match="no matching executed request"):
        receipt.observe()


@pytest.mark.parametrize("field,value", (("tenant_id", "other"), ("product_id", "other"), ("project_id", "other"),
                                        ("session_id", "other"), ("next_cursor", "more"),
                                        ("idempotency_fingerprint_algorithm", "unknown"), ("items", {})))
def test_receipt_observation_rejects_wrong_scope_incomplete_pages_and_unknown_format(receipt, field, value):
    receipt.payload[field] = value
    with pytest.raises(AssertionError, match="incomplete or belong to another scope"):
        receipt.observe()


@pytest.mark.parametrize("fault", ("unknown_key", "duplicate", "wrong_step", "missing_id"))
def test_receipt_observation_rejects_unattributed_or_duplicate_confirmation(receipt, fault):
    if fault == "duplicate":
        receipt.payload["items"].append(deepcopy(receipt.item))
    else:
        field, value = {"unknown_key": ("idempotency_fingerprint", "0" * 64),
                        "wrong_step": ("step_id", "basic"), "missing_id": ("id", None)}[fault]
        receipt.item[field] = value
    with pytest.raises(AssertionError, match="no matching executed request"):
        receipt.observe()
