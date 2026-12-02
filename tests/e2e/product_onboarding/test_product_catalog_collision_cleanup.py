"""A rejected cross-pass intent is neither a successful write nor a deletion target."""
import json
from copy import deepcopy
from types import SimpleNamespace

import pytest

from tests.e2e.product_onboarding.product_catalog_collision_cleanup import reconcile_primary_collision
from tests.e2e.product_onboarding.test_product_catalog_fixture import LocalState


@pytest.fixture
def collision(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    binding = {"run_id": "run", "tenant_id": "tenant", "actor_id": "actor", "source_revision": "a" * 40}
    state = LocalState(binding)
    state.namespace, state.key = "pass-2-issue-8273", "owned/run-pass-2-issue-8273.json"
    old_product = {"product_id": "old", "project_id": "old-project"}
    product = {"product_id": "new", "project_id": "new-project"}
    payload = {"name": "Commerce", "lifecycle_status": "active", "owner_ref": {"kind": "user", "id": "actor"}}
    keys = {key: key + "-legacy" for key in ("create", "membership", "close", "retire")}
    entry = {"name": "Commerce", "keys": keys, "provision": {"portfolio": payload,
        "product_ref": {"record_id": "new", "project_id": "new-project", "tenant_id": "tenant"}}}
    receipt = {"id": "retired-portfolio", "revision": "1", "change_id": "original-change"}
    state.document.update(catalog={"product": product, "portfolios": [entry, {"name": "Shared services", "keys": {}}],
                                  "cleanup_pending": True, "plan": {"clock": "2026-11-15T10:00:00Z"}},
        cases={"primary": {"manifest": product}}, catalog_suite={"cleanup_at": "2026-11-15T11:00:00Z"})
    sibling = deepcopy(entry)
    sibling["provision"]["product_ref"].update(record_id="old", project_id="old-project")
    sibling["receipts"] = {"portfolio": receipt, "relationship": {"id": "old-membership", "revision": "1", "change_id": "old-link"}}
    prior = {"binding": binding, "catalog": {"product": old_product, "portfolios": [sibling, {}], "cleanup_pending": False,
                    "cleanup_observations": {"Commerce": {"retired_revision": "2", "closed_revision": "2", "current_memberships": [], "portfolio_status": "retired"}}},
             "catalog_suite": {"cleanup_pending": False}, "cases": {"primary": {"manifest": old_product, "cleanup": {"owned_absent": True}}}}
    state.read = lambda key: (deepcopy(prior), '"original-etag"')
    observed = {"id": receipt["id"], "revision": "2", "data": {"lifecycle_status": "retired"}}
    page = {"items": [], "next_cursor": None}
    posts = []
    response = SimpleNamespace(status=409, json=lambda: {"code": "conflict", "message": "conflict"})
    def post(url, **kwargs):
        posts.append((url, deepcopy(kwargs)))
        if url.endswith("/memberships"):
            return response
        return SimpleNamespace(status=201, json=lambda: deepcopy(receipt))
    provider = SimpleNamespace(state=state, base_url="https://example.invalid", owner={}, headers=lambda _: {}, request=SimpleNamespace(post=post))
    suite = SimpleNamespace(provider=provider, state=state, journal=SimpleNamespace(read=lambda path: deepcopy(page if "?" in path else observed)))
    return suite, prior, posts, response, observed, page


def test_collision_keeps_original_intents_and_records_rejection_not_receipts(collision):
    suite, prior, posts, _, _, _ = collision
    original = deepcopy(suite.state.document["catalog"]["portfolios"])
    old = deepcopy(prior)
    labels = reconcile_primary_collision(suite)
    assert labels == {"primary_create_Commerce", "primary_link_Commerce"}
    assert len(posts) == 2
    assert [p[1]["headers"]["Idempotency-Key"] for p in posts] == ["create-legacy", "membership-legacy"]
    assert suite.state.document["catalog"]["portfolios"] == original and prior == old
    assert suite.state.document["catalog"]["cleanup_pending"] is False
    assert suite.state.document["catalog_rejected_setup"]["acceptance_complete"] is False
    assert reconcile_primary_collision(suite) == labels and len(posts) == 2


@pytest.mark.parametrize("change", ["binding", "sibling_pending", "product", "second_started", "live_membership", "not_retired", "unknown_response", "successful_response"])
def test_unproven_collision_never_marks_cleanup_complete(collision, change):
    suite, prior, posts, response, observed, page = collision
    if change == "binding":
        prior["binding"] = {**prior["binding"], "actor_id": "foreign"}
    elif change == "sibling_pending":
        prior["catalog"]["cleanup_pending"] = True
    elif change == "product":
        suite.state.document["catalog"]["product"]["product_id"] = "unowned"
    elif change == "second_started":
        suite.state.document["catalog"]["portfolios"][1]["provision"] = {}
    elif change == "live_membership":
        page["items"] = [{"product_id": "new"}]
    elif change == "not_retired":
        observed["data"]["lifecycle_status"] = "active"
    elif change == "unknown_response":
        response.status = 503
    else:
        response.status = 201
    with pytest.raises(ValueError, match="original retired sibling proof"):
        reconcile_primary_collision(suite)
    assert suite.state.document["catalog"]["cleanup_pending"] is True
    assert "catalog_rejected_setup" not in suite.state.document


def test_noncolliding_or_first_pass_is_not_special_cased(collision):
    suite, prior, posts, *_ = collision
    suite.state.namespace = "pass-1-issue-8273"
    assert reconcile_primary_collision(suite) == set()
    suite.state.namespace = "pass-2-issue-8273"
    prior["catalog"]["portfolios"][0]["keys"]["create"] = "different"
    assert reconcile_primary_collision(suite) == set()
    assert posts == [] and suite.state.saved == 0


@pytest.mark.parametrize("status, body", [
    (409, {"detail": {"code": "conflict", "message": "conflict"}}),
    (403, {"code": "permission_denied", "message": "permission denied"}),
    (409, {"code": "another_conflict", "message": "conflict"}),
    (503, None),
])
def test_unexpected_wire_response_is_retained_without_cleanup(collision, tmp_path, status, body):
    suite, _, _, response, _, _ = collision
    response.status = status
    def decode():
        if body is None:
            raise ValueError("not JSON")
        return body
    response.json = decode
    with pytest.raises(ValueError, match="original retired sibling proof"):
        reconcile_primary_collision(suite)
    records = list((tmp_path / "test-results").glob("product-catalog-collision-*.json"))
    assert len(records) == 1 and records[0].stat().st_mode & 0o777 == 0o600
    diagnostic = json.loads(records[0].read_text())
    assert diagnostic["response"] == {"status": status, "body": body}
    assert diagnostic["acceptance_complete"] is False
    assert suite.state.document["catalog"]["cleanup_pending"] is True
    assert "catalog_rejected_setup" not in suite.state.document
