"""Recover the real tenant-revocation shape without overwriting foreign changes."""

from copy import deepcopy
from types import SimpleNamespace

import pytest

from tests.e2e.new_ui.product_fixture_ports import Membership
from tests.unit.test_product_browser_provider import Response


class MemberAPI:
    def __init__(self):
        self.value = {"id": "owner", "org_id": "tenant", "kind": "member", "revision": "a" * 64,
                      "resource": {"id": "owner", "org_id": "tenant", "name": "Original person", "role": "member",
                                   "team_id": "fixture-team", "membership_status": "active",
                                   "teams": [{"team_id": "fixture-team", "role": "member", "is_primary": True}]}}
        self.lost = None
        self.writes = []

    def get(self, url, **kwargs):
        return Response(200, self.value)

    def finish(self, operation):
        self.writes.append(operation)
        if self.lost == operation:
            self.lost = None
            raise TimeoutError("lost " + operation)

    def delete(self, url, **kwargs):
        assert url.endswith("?expected_revision=" + self.value["revision"])
        self.value["resource"].update(membership_status="revoked", team_id="", teams=[])
        self.value["revision"] = "b" * 64
        self.finish("revoke")
        return Response(200, self.value)

    def post(self, url, *, data, **kwargs):
        assert data == {"user_id": "owner", "role": "member"}
        assert self.value["resource"]["teams"] == []
        self.value["resource"]["membership_status"] = "active"
        self.value["revision"] = "c" * 64
        self.finish("reactivate")
        return Response(201, {"id": "owner", "org_id": "tenant"})

    def patch(self, url, *, data, **kwargs):
        assert data["expected_revision"] == self.value["revision"]
        assert data["patch"] == {"team_add": {"team_id": "fixture-team", "role": "member", "is_primary": True}}
        self.value["resource"].update(team_id="fixture-team", teams=[data["patch"]["team_add"]])
        self.value["revision"] = "d" * 64
        self.finish("team")
        return Response(200, self.value)


def fixture():
    api = MemberAPI()
    member = Membership(api, "https://example.invalid", {"access_token": "synthetic"},
                        {"tenant_id": "tenant", "actor_id": "owner"}, expected_team_id="fixture-team")
    state = SimpleNamespace(document={"membership": member.baseline(), "restore_required": False})
    state.save = lambda value: setattr(state, "document", deepcopy(value))
    return api, member, state


@pytest.mark.parametrize("lost", [None, "revoke", "reactivate", "team"])
def test_team_revocation_and_each_lost_response_restore_original_baseline(lost):
    api, member, state = fixture()
    api.lost = lost
    if lost == "revoke":
        with pytest.raises(TimeoutError):
            member.revoke(state)
    else:
        member.revoke(state)
    assert state.document["restore_required"] is True
    assert api.value["resource"]["teams"] == []
    if lost in ("reactivate", "team"):
        with pytest.raises(TimeoutError):
            member.restore(state)
        assert state.document["restore_required"] is True
    member.restore(state)
    assert api.value["resource"] == state.document["membership"]["resource"]
    assert state.document["restore_required"] is False
    assert api.writes == ["revoke", "reactivate", "team"]


@pytest.mark.parametrize("change", [{"role": "org_admin"}, {"name": "Other person"},
                                   {"team_id": "foreign"}, {"teams": [{"team_id": "foreign"}]}])
def test_restoration_refuses_unexpected_identity_role_or_team_changes(change):
    api, member, state = fixture()
    member.revoke(state)
    api.value["resource"].update(change)
    with pytest.raises(ValueError, match="externally changed"):
        member.restore(state)
    assert api.writes == ["revoke"]
    assert state.document["restore_required"] is True
