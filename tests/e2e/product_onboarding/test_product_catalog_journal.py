"""A remote commit with a lost response preserves the original optimistic write."""

from copy import deepcopy
from contextlib import nullcontext
from types import SimpleNamespace

import pytest

from tests.e2e.product_onboarding.product_catalog_journal import CatalogJournal


class State:
    def __init__(self):
        self.document = {}

    def save(self, value):
        self.document = deepcopy(value)


def test_lost_response_reuses_original_revision_and_key():
    state = State()
    writes, reads = [], []
    product = {"product_id": "p", "project_id": "j"}

    def read(*args, **kwargs):
        reads.append(args)
        return SimpleNamespace(status=200, json=lambda: {**product, "revision": 7})

    def patch(*args, **kwargs):
        assert state.document["catalog_writes"]["bind"]["key"] == kwargs["headers"]["Idempotency-Key"]
        writes.append(deepcopy(kwargs))
        if len(writes) == 1:
            raise ConnectionError("Remote commit succeeded; reply was lost")
        return SimpleNamespace(status=200, json=lambda: {"id": "bound", "revision": 8})

    provider = SimpleNamespace(state=state, request=SimpleNamespace(get=read, patch=patch),
                               base_url="https://example.invalid", owner={}, headers=lambda _: {})
    journal = CatalogJournal(provider)
    with pytest.raises(ConnectionError):
        journal.write("bind", "patch", "/api/v1/test", {"value": 1}, profile=product)
    expected = journal.write("bind", "patch", "/api/v1/test", {"value": 1}, profile=product)
    assert writes[0] == writes[1]
    assert len(reads) == 1 and expected == {"id": "bound", "revision": 8}
    assert journal.write("bind", "patch", "/api/v1/test", {"value": 1}, profile=product) == expected
    assert len(writes) == 2
    for method, path, payload, selected in (
        ("post", "/api/v1/test", {"value": 1}, product),
        ("patch", "/api/v1/elsewhere", {"value": 1}, product),
        ("patch", "/api/v1/test", {"value": 2}, product),
        ("patch", "/api/v1/test", {"value": 1}, {**product, "project_id": "foreign"}),
    ):
        with pytest.raises(ValueError, match="original write"):
            journal.write("bind", method, path, payload, profile=selected)
    assert len(writes) == 2


def test_catalog_revision_changes_refused_before_remote_write():
    state = State()
    calls = []

    def patch(*args, **kwargs):
        calls.append(kwargs)
        return SimpleNamespace(status=200, json=lambda: {"id": "r", "revision": "2"})

    provider = SimpleNamespace(state=state, request=SimpleNamespace(patch=patch),
                               base_url="https://example.invalid", owner={}, headers=lambda _: {})
    journal = CatalogJournal(provider)
    journal.write("close", "patch", "/api/v1/catalog/one", {"valid_to": "pinned"}, revision="1")
    with pytest.raises(ValueError, match="original write"):
        journal.write("close", "patch", "/api/v1/catalog/one", {"valid_to": "pinned"}, revision="2")
    assert len(calls) == 1 and calls[0]["headers"]["If-Match"] == "1"


def test_browser_intent_is_durable_before_send_and_lost_reply_replays_original_request():
    state = State()
    calls = []
    payload = {"valid_from": "2026-11-15T00:00:00Z"}

    def post(url, **kwargs):
        original = state.document["catalog_writes"]["browser"]
        assert original["payload"] == kwargs["data"] == payload
        assert original["key"] == kwargs["headers"]["Idempotency-Key"] == "browser-key"
        calls.append(url)
        return SimpleNamespace(status=201, json=lambda: {"id": "original-browser-relationship", "revision": "1"})

    provider = SimpleNamespace(state=state, request=SimpleNamespace(post=post),
                               base_url="https://example.invalid", owner={}, headers=lambda _: {})
    journal = CatalogJournal(provider)
    journal.prepare("browser", "post", "/api/v1/catalog/portfolios/p/memberships", payload, key="browser-key")
    assert not calls
    # The browser may have committed remotely without returning a receipt. The
    # recovery path must replay that exact key and body, never invent new intent.
    receipt = journal.write("browser", "post", "/api/v1/catalog/portfolios/p/memberships", payload)
    assert receipt["id"] == "original-browser-relationship" and len(calls) == 1
    assert state.document["catalog_writes"]["browser"]["receipt"] == receipt


def test_stale_browser_product_revision_records_no_replayable_intent():
    state = State()
    product = {"product_id": "p", "project_id": "j"}
    provider = SimpleNamespace(state=state, request=SimpleNamespace(get=lambda *a, **kw: SimpleNamespace(
        status=200, json=lambda: {**product, "revision": 8})),
        base_url="https://example.invalid", owner={}, headers=lambda _: {})
    journal = CatalogJournal(provider)
    with pytest.raises(ValueError, match="revision changed"):
        journal.prepare("browser", "post", "/api/v1/products/p/projects/j/onboarding-sessions", {},
                        profile=product, key="browser-key", expected_profile_revision="7")
    assert state.document == {}


def test_recovery_before_catalog_setup_releases_provider_ownership():
    from tests.e2e.product_onboarding.product_catalog_suite_cleanup import cleanup

    state = State()
    calls = []
    provider = SimpleNamespace(state=state, recover=lambda: calls.append("recover") or {"ownership_lock": {"released": True}})
    receipt = cleanup(SimpleNamespace(provider=provider, state=state, journal=None))
    assert calls == ["recover"] and receipt["ownership_lock"]["released"]


def test_cleanup_replays_owned_write_with_another_creation_pending(monkeypatch):
    from tests.e2e.product_onboarding import product_catalog_suite as suite_module
    from tests.e2e.product_onboarding import product_catalog_suite_cleanup as cleanup_module

    state = State()
    product = {"product_id": "p", "project_id": "j"}
    state.document = {"catalog_suite": {"cleanup_at": "2026-11-14T12:00:00Z"},
        "cases": {"owned": {"manifest": product}, "pending": {"manifest": None}},
        "catalog_writes": {"source": {"profile": "/api/v1/products/p/projects/j", "method": "post",
            "path": "/api/v1/products/p/projects/j/bindings", "payload": {"native_id": "repo"}, "headers": {}}}}
    for name in ("restore_scope_owner_role", "restore_catalog_role", "restore_team"):
        monkeypatch.setattr(cleanup_module, name, lambda _: None)
    monkeypatch.setattr(suite_module, "catalog_editor", lambda _: nullcontext())
    calls = []

    def replay(*args, **kwargs):
        calls.append((args, kwargs))
        raise ConnectionError("Retry remains unavailable")

    provider = SimpleNamespace(state=state)
    suite = SimpleNamespace(provider=provider, state=state, journal=SimpleNamespace(write=replay))
    with pytest.raises(ConnectionError, match="Retry remains unavailable"):
        cleanup_module.cleanup(suite)
    assert calls[0][0][0] == "source" and calls[0][1]["profile"] == product


def test_setup_pins_runtime_after_membership_plan_before_recovery(monkeypatch, tmp_path):
    from tests.e2e.product_onboarding import product_catalog_suite as module

    state = State()
    state.binding = {"actor_id": "owner", "owner_subject": "owner-sub", "editor_id": "editor",
        "editor_subject": "editor-sub", "tenant_id": "tenant", "source_revision": "a" * 40}
    state.document = {"cases": {}, "catalog_owner_team": {"team_id": "private"},
        "catalog_peer": {"identity": {"actor_id": "peer", "subject": "peer-sub"}}}
    provider = SimpleNamespace(state=state, snapshot=lambda: [], run_id="product-123-1")
    events = []

    def membership(*args, **kwargs):
        state.save({**state.document, "catalog": {"plan": {"source_revision": state.binding["source_revision"]}}})
        events.append("membership")

    def pin():
        assert state.document["catalog"]["plan"]["source_revision"] == state.binding["source_revision"]
        events.append("runtime")

    def recovery(*args):
        assert events == ["membership", "runtime"]
        events.append("recovery")

    monkeypatch.setattr(module, "load_actor", lambda *args: {})
    monkeypatch.setattr(module, "add_private_team", lambda *args: None)
    monkeypatch.setattr(module, "catalog_editor", lambda *args: nullcontext())
    monkeypatch.setattr(module, "NativeWorkReader", lambda *args, **kwargs: None)
    monkeypatch.setattr(module, "prepare_history", lambda *args, **kwargs: None)
    monkeypatch.setattr(module, "prepare_membership", membership)
    monkeypatch.setattr(module, "pinned_recovery_scenario", recovery)
    monkeypatch.setattr(module, "begin_recovery_fixture", lambda *args: None)
    monkeypatch.setattr(module, "pin_recovery_cleanup", lambda *args: None)
    suite = module.CatalogSuite(provider, {}, {}, runtime=SimpleNamespace(pin=pin))
    suite.create_product = lambda case: {"product_id": case, "project_id": case}
    suite.source = lambda product, index: {"project_id": product["project_id"]}
    suite.journal = SimpleNamespace(read=lambda path: {"product": {"team_id": "primary"}, "revision": 1},
                                   write=lambda *args, **kwargs: {"id": "portfolio", "revision": "1"})
    assert suite.setup(tmp_path / "fixture.json") is provider
    assert events == ["membership", "runtime", "recovery"]
