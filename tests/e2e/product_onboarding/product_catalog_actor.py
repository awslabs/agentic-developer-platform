"""Use a third ordinary fixture actor and revoke only its dedicated team scope."""

from copy import deepcopy
from urllib.parse import quote

from tests.e2e.chat.helpers import TestCredentials, get_cognito_tokens
from tests.e2e.new_ui.product_fixture_ports import Membership, checked_json
from tests.e2e.new_ui.product_fixture_provider import PrivateSession


def load_actor(provider, configuration, *, authenticate=get_cognito_tokens):
    peer = configuration.get("catalog_peer")
    credentials = configuration.get("credentials", {}).get("catalog_peer")
    if (not isinstance(peer, dict) or set(peer) != {"actor_id", "subject", "team_id"}
            or any(not isinstance(value, str) or not value for value in peer.values())
            or peer["actor_id"] in {provider.binding["actor_id"], provider.binding["editor_id"]}
            or peer["subject"] in {provider.binding["owner_subject"], provider.binding["editor_subject"]}
            or peer["team_id"] != provider.binding["editor_team_id"]
            or not isinstance(credentials, dict)
            or not str(credentials.get("username", "")).startswith("eval-regression-")):
        raise ValueError("Catalog needs a distinct protected ordinary peer on its dedicated fixture team")
    membership = Membership(
        provider.request, provider.base_url, provider.usage_control,
        {**provider.binding, "actor_id": peer["actor_id"]}, expected_team_id=peer["team_id"],
    )
    token = PrivateSession(authenticate(TestCredentials(**credentials)))
    identity = checked_json(provider.request.get(provider.base_url + "/api/auth/me",
        headers=provider.headers(token), timeout=30_000))
    if (identity.get("org_id") != provider.binding["tenant_id"]
            or identity.get("user_id") not in (peer["actor_id"], peer["subject"])
            or identity.get("account_type") != "human" or identity.get("is_admin") is not False):
        raise ValueError("Catalog peer does not match its ordinary authenticated identity")
    listing = checked_json(provider.request.get(
        provider.base_url + "/api/api/admin/identity/organizations/" + quote(provider.binding["tenant_id"], safe="") + "/users",
        headers=provider.headers(provider.usage_control), timeout=30_000))
    users = listing.get("users")
    if not isinstance(users, list) or len(users) > 1000 or listing.get("total") != len(users):
        raise ValueError("Catalog peer identity inventory is incomplete")
    matches = [user for user in users if user.get("id") == peer["actor_id"]
               and user.get("org_id") == provider.binding["tenant_id"]
               and user.get("cognito_sub") == peer["subject"]
               and user.get("cognito_username") == credentials["username"] and user.get("role") == "member"]
    if len(matches) != 1:
        raise ValueError("Catalog peer login differs from its canonical ordinary actor")
    state = provider.state
    previous = state.document.get("catalog_peer")
    if previous is None:
        state.save({**state.document, "catalog_peer": {"identity": deepcopy(peer), "baseline": membership.baseline()},
                    "catalog_peer_restore_required": False})
    elif previous["identity"] != peer:
        raise ValueError("Catalog recovery cannot substitute another peer")
    token.update(actor_id=peer["actor_id"], tenant_id=provider.binding["tenant_id"])
    return token


def _membership(provider):
    peer = provider.state.document["catalog_peer"]["identity"]
    return Membership(provider.request, provider.base_url, provider.usage_control,
                      {**provider.binding, "actor_id": peer["actor_id"]}, expected_team_id=peer["team_id"])


def _without_team(value):
    return {key: field for key, field in Membership.shape(value).items() if key not in ("team_id", "teams")}


def revoke_team(provider):
    state = provider.state
    saved = state.document["catalog_peer"]
    member = _membership(provider)
    current = member.read()
    if state.document.get("catalog_peer_restore_required"):
        if (_without_team(current) == _without_team(saved["baseline"])
                and current["resource"].get("membership_status") == "active"
                and current["resource"].get("team_id") == "" and current["resource"].get("teams") == []):
            return current
    if Membership.shape(current) != Membership.shape(saved["baseline"]) or current["resource"]["membership_status"] != "active":
        raise ValueError("Catalog peer changed before its scope revocation")
    state.save({**state.document, "catalog_peer_restore_required": True})
    checked_json(provider.request.patch(member.path, headers=member.headers,
        data={"expected_revision": current["revision"], "patch": {"team_remove": {"team_id": saved["identity"]["team_id"]}}},
        timeout=30_000))
    current = member.read()
    if (_without_team(current) != _without_team(saved["baseline"])
            or current["resource"].get("membership_status") != "active"
            or current["resource"].get("team_id") != "" or current["resource"].get("teams") != []):
        raise ValueError("Catalog peer scope revocation was not independently observed")
    return current


def restore_team(provider):
    state = provider.state
    if not state.document.get("catalog_peer_restore_required"):
        return
    saved = state.document["catalog_peer"]
    member = _membership(provider)
    current = member.read()
    if _without_team(current) != _without_team(saved["baseline"]) or current["resource"].get("membership_status") != "active":
        raise ValueError("Catalog peer changed externally; refusing to overwrite it")
    if Membership.shape(current) != Membership.shape(saved["baseline"]):
        if current["resource"].get("team_id") != "" or current["resource"].get("teams") != []:
            raise ValueError("Catalog peer team changed externally; refusing to overwrite it")
        checked_json(provider.request.patch(member.path, headers=member.headers,
            data={"expected_revision": current["revision"], "patch": {"team_add": {
                "team_id": saved["identity"]["team_id"], "role": "member", "is_primary": True}}}, timeout=30_000))
    observed = member.baseline()
    if Membership.shape(observed) != Membership.shape(saved["baseline"]):
        raise ValueError("Catalog peer baseline was not restored")
    state.save({**state.document, "catalog_peer_restore_required": False,
                "catalog_peer": {**saved, "restored": observed}})


def _owner_shape(value):
    shape = Membership.shape(value)
    return {**shape, "teams": sorted(shape.get("teams", []), key=lambda item: item["team_id"])}


def expected_owner_shape(state):
    expected = _owner_shape(state.document["membership"])
    if state.document.get("catalog_owner_team_restore_required"):
        team = state.document["catalog_owner_team"]["team_id"]
        expected["teams"] = sorted([*expected["teams"], {"team_id": team, "role": "member", "is_primary": False}],
                                   key=lambda item: item["team_id"])
    return expected


def owner_observation(provider):
    value = provider.membership.read()
    if value["resource"].get("membership_status") != "active" or _owner_shape(value) != expected_owner_shape(provider.state):
        raise ValueError("Catalog owner differs from the original membership and its recorded temporary team")
    return value


def restore_catalog_role(provider):
    state = provider.state
    if not state.document.get("catalog_owner_role_restore_required"):
        return
    current = provider.membership.read()
    if ({**_owner_shape(current), "role": "member"} != expected_owner_shape(state)
            or current["resource"].get("role") not in ("member", "org_admin")):
        raise ValueError("Catalog owner changed externally during temporary edit permission")
    if current["resource"]["role"] == "org_admin":
        checked_json(provider.request.put(provider.membership.org_path + "/users/" + quote(state.binding["actor_id"], safe=""),
            headers=provider.headers(provider.usage_control), data={"role": "member"}, timeout=30_000))
    owner_observation(provider)
    state.save({**state.document, "catalog_owner_role_restore_required": False})


def grant_catalog_role(provider):
    state = provider.state
    restore_catalog_role(provider)
    owner_observation(provider)
    state.save({**state.document, "catalog_owner_role_restore_required": True})
    checked_json(provider.request.put(provider.membership.org_path + "/users/" + quote(state.binding["actor_id"], safe=""),
        headers=provider.headers(provider.usage_control), data={"role": "org_admin"}, timeout=30_000))
    current = provider.membership.read()
    if ({**_owner_shape(current), "role": "member"} != expected_owner_shape(state) or current["resource"].get("role") != "org_admin"):
        raise ValueError("Catalog edit permission was not independently observed")


def add_private_team(provider, configuration):
    state = provider.state
    selected = configuration.get("catalog_private_team")
    if (not isinstance(selected, dict) or set(selected) != {"team_id"}
            or not isinstance(selected["team_id"], str) or not selected["team_id"].startswith("eval-regression-catalog-")
            or selected["team_id"] == state.binding["editor_team_id"]):
        raise ValueError("Catalog isolation requires a distinct protected dedicated team")
    previous = state.document.get("catalog_owner_team")
    if previous is not None and previous != selected:
        raise ValueError("Catalog recovery cannot change its private team")
    if state.document.get("catalog_owner_team_restore_required"):
        current = provider.membership.read()
        if _owner_shape(current) == expected_owner_shape(state):
            return
        if _owner_shape(current) != _owner_shape(state.document["membership"]):
            raise ValueError("Catalog owner changed before temporary team assignment")
    else:
        owner_observation(provider)
        state.save({**state.document, "catalog_owner_team": deepcopy(selected), "catalog_owner_team_restore_required": True})
    current = provider.membership.read()
    checked_json(provider.request.patch(provider.membership.path, headers=provider.membership.headers,
        data={"expected_revision": current["revision"], "patch": {"team_add": {"team_id": selected["team_id"], "role": "member", "is_primary": False}}},
        timeout=30_000))
    owner_observation(provider)


def restore_private_team(provider):
    state = provider.state
    if not state.document.get("catalog_owner_team_restore_required"):
        return
    restore_catalog_role(provider)
    current = provider.membership.read()
    original = _owner_shape(state.document["membership"])
    if _owner_shape(current) != original:
        if _owner_shape(current) != expected_owner_shape(state):
            raise ValueError("Catalog owner changed externally; refusing to overwrite membership")
        checked_json(provider.request.patch(provider.membership.path, headers=provider.membership.headers,
            data={"expected_revision": current["revision"], "patch": {"team_remove": {"team_id": state.document["catalog_owner_team"]["team_id"]}}},
            timeout=30_000))
    if _owner_shape(provider.membership.baseline()) != original:
        raise ValueError("Catalog owner membership was not independently restored")
    state.save({**state.document, "catalog_owner_team_restore_required": False})


def recover_owner_observation(provider):
    state = provider.state
    current = provider.membership.read()
    if state.document.get("catalog_owner_team_restore_required") and _owner_shape(current) == _owner_shape(state.document["membership"]):
        # The team-add intent may have been saved before dispatch, or its
        # removal may have committed before the cleanup response was lost.
        state.save({**state.document, "catalog_owner_team_restore_required": False})
        return provider.membership.baseline()
    return owner_observation(provider)
