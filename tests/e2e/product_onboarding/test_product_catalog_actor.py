"""Revocation is confined to one ordinary fixture actor and restored from its journal."""

from copy import deepcopy
from types import SimpleNamespace

import pytest

from tests.e2e.product_onboarding.product_catalog_actor import load_actor, restore_team, revoke_team
from tests.e2e.product_onboarding.test_product_catalog_fixture import LocalState


@pytest.fixture
def peer():
    binding = {"run_id": "run", "tenant_id": "tenant", "actor_id": "owner"}
    state = LocalState(binding)
    identity = {"actor_id": "peer", "subject": "peer-sub", "team_id": "fixture-team"}
    baseline = {"id": "peer", "org_id": "tenant", "kind": "member", "revision": "a" * 64,
                "resource": {"id": "peer", "role": "member", "membership_status": "active",
                             "team_id": "fixture-team", "teams": [{"team_id": "fixture-team", "role": "member", "is_primary": True}]}}
    state.document["catalog_peer"] = {"identity": identity, "baseline": deepcopy(baseline)}
    current = deepcopy(baseline)
    calls = []
    fail = {"lost": False}

    class Response:
        status = 200

        def json(self):
            return deepcopy(current)

    def patch(path, *, data, headers, timeout):
        assert state.document["catalog_peer_restore_required"] is True
        assert path.endswith("/hierarchy/member/peer")
        assert data["expected_revision"] == current["revision"]
        calls.append(deepcopy(data))
        current["revision"] = ("b" if "team_remove" in data["patch"] else "c") * 64
        if "team_remove" in data["patch"]:
            current["resource"].update(team_id="", teams=[])
        else:
            current["resource"].update(team_id="fixture-team", teams=deepcopy(baseline["resource"]["teams"]))
        if fail["lost"]:
            fail["lost"] = False
            raise TimeoutError("lost native response")
        return Response()

    provider = SimpleNamespace(state=state, binding=binding, base_url="https://catalog.invalid",
                               usage_control={"access_token": "fictional-control"},
                               request=SimpleNamespace(get=lambda *a, **k: Response(), patch=patch))
    return provider, current, calls, fail


def test_remove_and_restore_only_the_dedicated_team_without_revoking_tenant(peer):
    provider, current, calls, _ = peer
    revoke_team(provider)
    assert current["resource"]["membership_status"] == "active"
    assert current["resource"]["teams"] == []
    restore_team(provider)
    assert current["resource"]["team_id"] == "fixture-team"
    assert not provider.state.document["catalog_peer_restore_required"]
    assert len(calls) == 2


def test_response_loss_reconciles_without_duplicate_mutation(peer):
    provider, current, calls, fail = peer
    fail["lost"] = True
    with pytest.raises(TimeoutError):
        revoke_team(provider)
    revoke_team(provider)
    assert len(calls) == 1
    fail["lost"] = True
    with pytest.raises(TimeoutError):
        restore_team(provider)
    restore_team(provider)
    assert len(calls) == 2 and not provider.state.document["catalog_peer_restore_required"]


def test_external_role_change_is_never_overwritten_during_cleanup(peer):
    provider, current, calls, _ = peer
    revoke_team(provider)
    current["resource"]["role"] = "org_admin"
    with pytest.raises(ValueError, match="changed externally"):
        restore_team(provider)
    assert len(calls) == 1 and provider.state.document["catalog_peer_restore_required"]


def test_duplicate_peer_is_refused_before_authentication(peer):
    provider, _, calls, _ = peer
    provider.binding.update(editor_id="editor", owner_subject="owner-sub", editor_subject="editor-sub", editor_team_id="fixture-team")
    configuration = {"catalog_peer": {"actor_id": "owner", "subject": "peer-sub", "team_id": "fixture-team"},
                     "credentials": {"catalog_peer": {"username": "eval-regression-peer"}}}
    with pytest.raises(ValueError, match="distinct protected"):
        load_actor(provider, configuration, authenticate=lambda _: pytest.fail("Must not authenticate a substituted actor"))
    assert calls == []
