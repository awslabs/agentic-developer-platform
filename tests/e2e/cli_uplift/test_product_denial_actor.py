"""An ordinary Product actor is bound by the gateway, not by an asserted JWT."""

import base64
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent / "remote"))
import common
import install_auth


RUN_ID = "adp-e2e-20261020-113000-abcdef"
ORG = RUN_ID + "-product-" + "a" * 24
USERNAME = RUN_ID + "-product-user@adp-eval.example"
SUBJECT = "ordinary-cognito-subject"


def token(subject=SUBJECT):
    claims = base64.urlsafe_b64encode(json.dumps({"sub": subject}).encode()).decode()
    return "header." + claims.rstrip("=") + ".signature"


@pytest.fixture
def actor(monkeypatch):
    config = {
        "evaluation_id": RUN_ID,
        "product_workspace_id": ORG,
        "credential_secret": f"adp/cli-uplift-eval/{RUN_ID}-product-fixtures",
    }
    evidence = {"onboard": {"org_id": ORG, "team_id": "owned-team"}}
    calls = []
    inventory = []
    created = {
        "id": "run-user-id",
        "email": USERNAME,
        "org_id": ORG,
        "team_id": "owned-team",
        "role": "member",
        "cognito_sub": SUBJECT,
    }
    login = {"access_token": "ordinary-token", "id_token": token()}
    fixtures = {
        "non_admin_username": USERNAME,
        "non_admin_password": "private-password",
    }
    monkeypatch.setattr(common, "clean_env", lambda _config: {})
    monkeypatch.setattr(
        common, "fixture_secret", lambda _config, _env, key: fixtures[key]
    )

    def api(_config, path, bearer, *, method="GET", body=None, expect=(200,)):
        calls.append((path, bearer, method, body))
        if path == "/auth/cli/password":
            assert method == "POST" and bearer == "admin-token" and expect == (200,)
            assert body == {
                "username": USERNAME,
                "password": fixtures["non_admin_password"],
            }
            return 200, login
        assert path == f"/api/admin/identity/organizations/{ORG}/users"
        assert bearer == "admin-token"
        if method == "POST":
            assert expect == (201,)
            assert body["cognito_identity"] == {
                "username": USERNAME,
                "expected_sub": SUBJECT,
            }
            assert body["team_id"] == "owned-team" and body["role"] == "member"
            assert body["send_invite"] is False
            inventory.append(created.copy())
            return 201, created.copy()
        assert expect == (200,)
        return 200, {
            "users": []
            if inventory and config.get("test_missing_readback")
            else list(inventory)
        }

    monkeypatch.setattr(common, "api", api)
    return config, evidence, calls, inventory, created, login, fixtures


def test_registers_ordinary_actor_against_independent_canonical_read(actor):
    config, evidence, calls, _inventory, created, login, fixtures = actor
    install_auth._register_denial_actor(
        config, evidence, "admin-token", ORG, "owned-team"
    )
    assert [method for _path, _bearer, method, _body in calls] == [
        "POST",
        "GET",
        "POST",
        "GET",
    ]
    assert evidence["denial_actor"] == {
        "org_id": ORG,
        "user_id": created["id"],
        "username": USERNAME,
        "cognito_sub_bound": True,
    }
    assert not any(
        secret in json.dumps(evidence)
        for secret in (
            fixtures["non_admin_password"],
            login["id_token"],
            login["access_token"],
        )
    )


@pytest.mark.parametrize(
    "wrong",
    [
        "workspace",
        "secret",
        "team",
        "username",
        "login",
        "subject",
        "prior",
        "identity",
        "readback",
    ],
)
def test_refuses_incomplete_or_foreign_actor_without_claiming_evidence(actor, wrong):
    config, evidence, calls, inventory, created, login, fixtures = actor
    if wrong == "workspace":
        config["product_workspace_id"] = "foreign"
    elif wrong == "secret":
        config["credential_secret"] = "shared-secret"
    elif wrong == "team":
        evidence["onboard"]["team_id"] = "foreign"
    elif wrong == "username":
        fixtures["non_admin_username"] = "other-user@adp-eval.example"
    elif wrong == "login":
        login["access_token"] = "admin-token"
    elif wrong == "subject":
        login["id_token"] = "bad-token"
    elif wrong == "prior":
        inventory.append({"email": USERNAME, "id": "other-id"})
    elif wrong == "identity":
        created["cognito_sub"] = "foreign-subject"
    else:
        config["test_missing_readback"] = True
    with pytest.raises(common.RemoteError):
        install_auth._register_denial_actor(
            config, evidence, "admin-token", ORG, "owned-team"
        )
    assert "denial_actor" not in evidence
    if wrong in {
        "workspace",
        "secret",
        "team",
        "username",
        "login",
        "subject",
        "prior",
    }:
        assert not any(
            method == "POST" and path.endswith("/users")
            for path, _bearer, method, _body in calls
        )
