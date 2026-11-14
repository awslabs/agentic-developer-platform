"""A remote commit with a lost response preserves the original optimistic write."""

from copy import deepcopy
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
