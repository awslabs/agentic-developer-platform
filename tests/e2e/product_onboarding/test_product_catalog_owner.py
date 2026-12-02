"""Temporary catalog scope/role grants preserve canonical membership and recovery."""

from copy import deepcopy
from types import SimpleNamespace

import pytest

from tests.e2e.new_ui.product_fixture_ports import Membership
from tests.e2e.product_onboarding.product_catalog_actor import (
    add_private_team, grant_catalog_role, owner_observation, recover_owner_observation,
    restore_catalog_role, restore_private_team,
)
from tests.e2e.product_onboarding.test_product_catalog_fixture import LocalState


@pytest.fixture
def owner():
    binding = {"run_id": "run", "tenant_id": "tenant", "actor_id": "owner", "editor_team_id": "primary"}
    state = LocalState(binding)
    current = {"id": "owner", "org_id": "tenant", "kind": "member", "revision": "a" * 64, "resource": {
        "id": "owner", "role": "member", "membership_status": "active", "team_id": "primary",
        "teams": [{"team_id": "primary", "role": "member", "is_primary": True}]}}
    state.document["membership"] = deepcopy(current)
    calls = []
    fault = {"when": None}

    class Response:
        status = 200

        def json(self):
            return deepcopy(current)

    def mutation(method, path, *, data, **kwargs):
        assert state.document.get("catalog_owner_team_restore_required") or state.document.get("catalog_owner_role_restore_required")
        calls.append((method, deepcopy(data)))
        if fault["when"] == "before":
            fault["when"] = None
            raise TimeoutError("before remote commit")
        if method == "put":
            current["resource"]["role"] = data["role"]
        elif "team_add" in data["patch"]:
            assert data["expected_revision"] == current["revision"]
            current["resource"]["teams"].append(deepcopy(data["patch"]["team_add"]))
        else:
            assert data["expected_revision"] == current["revision"]
            current["resource"]["teams"] = [item for item in current["resource"]["teams"] if item["team_id"] != data["patch"]["team_remove"]["team_id"]]
        current["revision"] = format(len(calls), "064x")
        if fault["when"] == "after":
            fault["when"] = None
            raise TimeoutError("after remote commit")
        return Response()

    request = SimpleNamespace(get=lambda *a, **k: Response(),
        patch=lambda path, **options: mutation("patch", path, **options), put=lambda path, **options: mutation("put", path, **options))
    provider = SimpleNamespace(state=state, binding=binding, base_url="https://catalog.invalid", request=request,
                               usage_control={"access_token": "fictional-control"}, headers=lambda _: {})
    provider.membership = Membership(request, provider.base_url, provider.usage_control, binding, expected_team_id="primary")
    return provider, current, calls, fault, {"catalog_private_team": {"team_id": "eval-regression-catalog-private"}}


def test_temporary_team_and_role_restore_without_changing_primary(owner):
    provider, current, calls, _, config = owner
    original = deepcopy(provider.state.document["membership"])
    add_private_team(provider, config)
    assert current["resource"]["team_id"] == "primary" and len(current["resource"]["teams"]) == 2
    grant_catalog_role(provider)
    assert current["resource"]["role"] == "org_admin"
    restore_catalog_role(provider)
    owner_observation(provider)
    restore_private_team(provider)
    assert Membership.shape(current) == Membership.shape(original)
    assert provider.state.document["membership"] == original
    assert len(calls) == 4


@pytest.mark.parametrize("when", ["before", "after"])
def test_team_add_response_loss_is_recoverable_without_duplicate_membership(owner, when):
    provider, current, calls, fault, config = owner
    fault["when"] = when
    with pytest.raises(TimeoutError):
        add_private_team(provider, config)
    recover_owner_observation(provider)
    restore_private_team(provider)
    assert len(current["resource"]["teams"]) == 1
    assert not provider.state.document["catalog_owner_team_restore_required"]
    assert len(calls) == (1 if when == "before" else 2)


def test_role_response_loss_restores_original_member(owner):
    provider, current, calls, fault, config = owner
    add_private_team(provider, config)
    fault["when"] = "after"
    with pytest.raises(TimeoutError):
        grant_catalog_role(provider)
    restore_catalog_role(provider)
    assert current["resource"]["role"] == "member"
    restore_private_team(provider)
    assert len(current["resource"]["teams"]) == 1


def test_unknown_team_drift_is_never_overwritten(owner):
    provider, current, calls, _, config = owner
    add_private_team(provider, config)
    current["resource"]["teams"].append({"team_id": "someone-else", "role": "member", "is_primary": False})
    with pytest.raises(ValueError, match="changed externally"):
        restore_private_team(provider)
    assert len(calls) == 1
    assert provider.state.document["catalog_owner_team_restore_required"]
