"""Operation readback fails closed on incomplete or incorrectly scoped pages."""

from copy import deepcopy
from types import SimpleNamespace

import pytest

from tests.e2e.product_onboarding import product_operation_observer as observer


@pytest.fixture
def inventory(monkeypatch):
    scope = {"tenant_id": "tenant", "product_id": "product", "project_id": "project", "observer": {}}
    row = {"id": "00000000-0000-4000-8000-000000000001", "kind": "updateStep", "state": "succeeded",
           "attempt_count": 0, "callback_sequence": 0, "has_provider_operation": False, "receipt_fingerprint": "a" * 64}
    page = {key: scope[key] for key in ("tenant_id", "product_id", "project_id")}
    page.update(visibility="current_actor", state_semantics="stored", receipt_fingerprint_algorithm="sha256-json-receipt-v1",
                items=[row], next_cursor=None)
    calls = []

    def read(*args):
        calls.append(args)
        return deepcopy(page)

    monkeypatch.setattr(observer, "api_json", read)
    provider = SimpleNamespace(base_url="https://example.test", request=object())
    record = SimpleNamespace(request=lambda request: request)
    return SimpleNamespace(page=page, row=row, calls=calls, read=lambda **kwargs: observer.operation_inventory(provider, scope, record, **kwargs))


@pytest.mark.parametrize("field,value", (("product_id", "other"), ("tenant_id", "other"), ("project_id", "other"),
                                         ("visibility", "all_actors"), ("state_semantics", "effective"),
                                         ("receipt_fingerprint_algorithm", "unknown"), ("items", {})))
def test_wrong_scope_and_observation_format_cannot_prove_unchanged_work(inventory, field, value):
    inventory.page[field] = value
    with pytest.raises(AssertionError, match="incomplete coverage or a different scope"):
        inventory.read()


@pytest.mark.parametrize("field,value", (("id", "invalid"), ("attempt_count", True), ("callback_sequence", -1),
                                        ("has_provider_operation", "false"), ("receipt_fingerprint", "invalid")))
def test_invalid_metadata_cannot_prove_unchanged_work(inventory, field, value):
    inventory.row[field] = value
    with pytest.raises(AssertionError, match="invalid or repeated"):
        inventory.read()


def test_missing_continuation_is_not_complete_coverage(inventory):
    del inventory.page["next_cursor"]
    with pytest.raises(AssertionError, match="incomplete coverage"):
        inventory.read()


def test_repeated_page_is_refused(inventory):
    inventory.page["next_cursor"] = inventory.row["id"]
    with pytest.raises(AssertionError, match="invalid or repeated"):
        inventory.read()
    assert len(inventory.calls) == 2


def test_unknown_private_fields_are_not_copied_into_evidence(inventory):
    inventory.row["request"] = {"private": "source contents"}
    with pytest.raises(AssertionError, match="invalid or repeated"):
        inventory.read()
