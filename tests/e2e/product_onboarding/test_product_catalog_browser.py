"""The browser sends its own request only after its recoverable intent is saved."""

from copy import deepcopy
from types import SimpleNamespace

import pytest

from tests.e2e.product_onboarding.product_catalog_browser import prepared_browser_write
from tests.e2e.product_onboarding.product_catalog_journal import CatalogJournal


@pytest.mark.parametrize("change", [None, "foreign_body", "missing_key", "stale_revision", "persist_failure"])
def test_browser_guard_preserves_request_and_refuses_unrecorded_effects(change):
    document = {}
    state = SimpleNamespace(document=document)

    def save(value):
        if change == "persist_failure":
            raise ValueError("Private journal unavailable")
        state.document = deepcopy(value)

    state.save = save
    product = {"product_id": "owned", "project_id": "project"}
    path = "/api/v1/products/owned/projects/project/onboarding-sessions"
    provider = SimpleNamespace(state=state, base_url="https://example.invalid", owner={}, headers=lambda _: {},
        request=SimpleNamespace(get=lambda *a, **kw: SimpleNamespace(status=200, json=lambda: {**product, "revision": 7})))
    journal = CatalogJournal(provider)
    routes, effects = {}, []
    page = SimpleNamespace(route=lambda url, callback: routes.update({url: callback}),
                           unroute=lambda url, callback: routes.pop(url))
    headers = {"idempotency-key": "actual-browser-key", "if-profile-revision": "7", "authorization": "never-journal-this"}
    if change == "missing_key":
        headers.pop("idempotency-key")
    elif change == "stale_revision":
        headers["if-profile-revision"] = "6"
    request = SimpleNamespace(method="POST", headers=headers, post_data_json={"foreign": True} if change == "foreign_body" else {})

    def send():
        intent = state.document["catalog_writes"]["browser"]
        assert intent["key"] == headers["idempotency-key"]
        assert intent["headers"] == {"If-Profile-Revision": headers["if-profile-revision"]}
        assert intent["payload"] == request.post_data_json
        effects.append("sent-unchanged")

    route = SimpleNamespace(request=request, continue_=send, abort=lambda: effects.append("aborted"))
    with prepared_browser_write(page, journal, label="browser", path=path, payload={}, profile=product) as observed:
        if change:
            with pytest.raises(ValueError):
                routes[provider.base_url + path](route)
            assert effects == ["aborted"] and state.document == {} and observed == []
        else:
            routes[provider.base_url + path](route)
            assert effects == ["sent-unchanged"] and len(observed) == 1
            assert "never-journal-this" not in repr(state.document)
    assert routes == {}
