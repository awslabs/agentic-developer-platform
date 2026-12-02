import hashlib
import json

import pytest
from adp_tools.adapter_contracts import (
    CollectionPage,
    CollectionPageRequest,
    verify_collection_page,
)
from pydantic import ValidationError


@pytest.fixture
def collection_request():
    return {
        "schema_version": "1.0",
        "purpose": "collection_read",
        "tenant_id": "tenant-1",
        "product_id": "product-1",
        "project_id": "project-1",
        "cell_id": "cell-1",
        "grant_id": "grant-1",
        "operation_id": "operation-1",
        "attempt_id": "attempt-1",
        "source_id": "source-1",
        "binding_id": "binding-1",
        "binding_generation": 2,
        "connection_id": "connection-1",
        "connection_revision": "revision-1",
        "connection_kind": "atlassian-mcp",
        "query_sha256": "a" * 64,
        "entity_kind": "issue",
        "cursor": None,
        "limit": 50,
        "issued_at_ms": 100_000,
        "deadline_at_ms": 120_000,
    }


@pytest.fixture
def page(collection_request):
    items = [{"key": "TEST-1", "classification": "internal"}]
    return {
        "schema_version": "1.0",
        "request": collection_request,
        "provider_operation": "searchJiraIssuesUsingJql",
        "observed_at_ms": 101_000,
        "source_data_sha256": "b" * 64,
        "mapped_items_sha256": hashlib.sha256(
            json.dumps(items, sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest(),
        "items": items,
        "continuation": "opaque-provider-cursor",
        "coverage": "partial",
    }


def test_collection_page_retains_token_free_pins_and_partial_coverage(collection_request, page):
    expected = CollectionPageRequest.model_validate(collection_request)
    observed = CollectionPage.model_validate(page)
    verify_collection_page(expected, observed)
    assert CollectionPage.model_validate_json(observed.model_dump_json()) == observed
    with pytest.raises(ValueError, match="differs"):
        verify_collection_page(
            CollectionPageRequest.model_validate({**collection_request, "connection_revision": "rotated"}),
            observed,
        )


@pytest.mark.parametrize(
    "change",
    [
        {"binding_generation": 0},
        {"limit": 101},
        {"limit": True},
        {"purpose": "tool_call"},
        {"deadline_at_ms": 120_001},
        {"cursor": "has spaces"},
        {"access_token": "not-a-wire-field"},
    ],
)
def test_collection_request_refuses_unbound_or_unbounded_work(collection_request, change):
    with pytest.raises(ValidationError):
        CollectionPageRequest.model_validate({**collection_request, **change})


@pytest.mark.parametrize(
    "change",
    [
        {"coverage": "complete"},
        {"continuation": None},
        {"continuation": "same-cursor"},
        {"observed_at_ms": 120_000},
        {"mapped_items_sha256": "c" * 64},
        {"token": "not-a-wire-field"},
    ],
)
def test_collection_page_refuses_incomplete_or_changed_observations(page, change):
    if change.get("continuation") == "same-cursor":
        page["request"]["cursor"] = "same-cursor"
    with pytest.raises(ValidationError):
        CollectionPage.model_validate({**page, **change})


def test_collection_page_rejects_excess_or_non_json_items(page):
    for items in ([{}] * 51, [{"value": float("nan")}], [{"value": object()}]):
        with pytest.raises(ValidationError):
            CollectionPage.model_validate({**page, "items": items})
