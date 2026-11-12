# ruff: noqa: F811 -- imported pytest fixtures are injected by name.
"""Offline fault controls for the live adoption fixture's retained provider evidence."""

from copy import deepcopy
from types import SimpleNamespace

import pytest

from tests.e2e.product_onboarding.product_v08_adoption import adoption_ports, create_owned_repository
from tests.e2e.product_onboarding.product_v08_repository import durable_observer
from tests.e2e.product_onboarding.test_product_v08_repository import owned as owned  # noqa: F401


@pytest.fixture
def prepared(owned):
    recovery = owned.recovery
    provider = recovery.provider
    fixture = recovery.fixture
    fixture["observer"] = dict(fixture["owner"])
    provider.state.bucket, provider.state.key = "private-fixtures", "owned.json"
    provider.state.binding = {"run_id": fixture["run_id"]}
    provider.state.document["binding"] = deepcopy(provider.state.binding)
    provider.state.read = lambda key: (deepcopy(provider.state.document), "version")
    recovery.artifact = durable_observer(provider, "repository")
    original_post = provider.request.post

    def post(url, **kwargs):
        body = kwargs.get("data")
        if url.endswith("/repository-plans"):
            assert body == {"repository_plan": owned.prepared["plan"]}
            return SimpleNamespace(status=201, json=lambda: deepcopy(owned.preview), headers={})
        if url.endswith("/handoffs"):
            journal = recovery.load()
            assert journal["confirmation_requested"] and journal["preview"]["preview"]["id"] == "preview"
            assert body == journal["confirmation"]["request"]
            owned.observed["repository"] = {
                "id": 92, "name": owned.prepared["plan"]["name"], "owner": {"id": 42, "login": "example"},
                "visibility": "private", "default_branch": "main", "description": "ADP repository creation: operation",
            }
            owned.api_calls.append(("POST", url))
            return SimpleNamespace(status=202, json=lambda: deepcopy(owned.operation), headers={})
        return original_post(url, **kwargs)

    provider.request.post = post
    run = {"repository_recovery": recovery, "fixture": fixture, "provider": provider,
           "case": "repository", "session_id": "session", "plan": deepcopy(owned.prepared["plan"])}
    return run, owned


def test_adoption_observers_keep_existing_repo_and_retain_the_same_cleanup_receipt(prepared):
    run, owned = prepared
    creation = create_owned_repository(run)
    ports = adoption_ports(run, creation)
    baseline = ports["existing_observer"]()
    assert ports["owned_observer"]()["repository"]["native_id"] == "92"
    receipt = ports["delete_owned"](run["fixture"]["ownership_manifest"])
    assert ports["owned_observer"]()["repository"] is None
    assert ports["existing_observer"]()["repository"] == baseline["repository"]
    assert ports["history_reader"]() == [creation, {key: value for key, value in receipt.items() if key != "status"}]
    assert ports["delete_owned"](run["fixture"]["ownership_manifest"]) == receipt
    assert sum(method == "DELETE" for method, _ in owned.calls) == 1
    assert sum(method == "POST" for method, _ in owned.api_calls) == 1
    assert "offline-token" not in str(owned.state.document)


def test_adoption_setup_does_not_dispatch_a_second_creation(prepared):
    run, owned = prepared
    create_owned_repository(run)
    with pytest.raises(ValueError, match="Recover the existing repository intent"):
        create_owned_repository(run)
    assert sum(method == "POST" for method, _ in owned.api_calls) == 1


def test_adoption_cannot_delete_a_changed_ownership_manifest(prepared):
    run, owned = prepared
    ports = adoption_ports(run, create_owned_repository(run))
    with pytest.raises(ValueError, match="retained creation receipt"):
        ports["delete_owned"]({**run["fixture"]["ownership_manifest"], "native_id": "91"})
    assert not any(method == "DELETE" for method, _ in owned.calls)
    assert owned.observed["repository"] is not None


@pytest.mark.parametrize("fault", ["binding", "scope", "creation", "cleanup"])
def test_adoption_history_requires_independent_unchanged_durable_receipts(prepared, fault):
    run, _ = prepared
    ports = adoption_ports(run, create_owned_repository(run))
    ports["delete_owned"](run["fixture"]["ownership_manifest"])
    original_read = run["provider"].state.read

    def read(key):
        document, version = original_read(key)
        stored = document["cases"]["repository"]
        if fault == "binding":
            document["binding"]["run_id"] = "other"
        elif fault == "scope":
            stored["repository_recovery"]["product_id"] = "other"
        elif fault == "creation":
            stored["repository_observations"] = []
        else:
            stored["repository_recovery"]["cleanup"]["receipt_ref"] = ""
        return document, version

    run["provider"].state.read = read
    with pytest.raises(ValueError, match="another fixture|changed scope|independent durable history"):
        ports["history_reader"]()
