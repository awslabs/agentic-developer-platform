"""Owned GitHub App connection handoff through the real credential/admin API.

The workflow installation token is used only in memory. Durable recovery holds
the operation UUID and metadata, never the token. Uncertain secret creation is
an explicit cleanup failure, not evidence of absence.
"""

from copy import deepcopy
from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
from urllib.parse import quote
from uuid import uuid4

import requests

from tests.e2e.product_onboarding.product_v06_live import api_json
from tests.e2e.product_onboarding.product_v07_live import scope_url
from tests.e2e.cli_uplift.operation_keys import project_operation_key


def installation_token():
    token = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN")
    repository = os.environ.get("GITHUB_REPOSITORY_ID", "")
    if not token or not repository.isdigit():
        raise ValueError("Connection handoff needs the workflow's repository-scoped GitHub App token")
    response = requests.get(
        "https://api.github.com/installation/repositories?per_page=2",
        headers={"Authorization": "Bearer " + token, "Accept": "application/vnd.github+json"},
        timeout=20, allow_redirects=False,
    )
    if response.status_code != 200:
        raise ValueError("GitHub did not verify the workflow installation token")
    payload = response.json()
    items = payload.get("repositories", [])
    if payload.get("total_count") != 1 or len(items) != 1 or str(items[0].get("id")) != repository:
        raise ValueError("Connection handoff token must be limited to this workflow repository")
    return token, {"repository_id": repository, "provider_status": response.status_code, "repository_count": 1}


def credential_inventory(provider):
    items = api_json(provider.request, provider.observer, "get", provider.base_url + "/api/auth/credentials?scope=team")
    if not isinstance(items, list) or len(items) > 200 or any(not isinstance(item, dict) or not item.get("id") for item in items):
        raise ValueError("Connection inventory is not complete and bounded")
    if len({item["id"] for item in items}) != len(items):
        raise ValueError("Connection inventory repeats an identity")
    return {item["id"]: item for item in items}


def fingerprints(items):
    return {key: hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest() for key, value in items.items()}


def save(provider, case, journal):
    document = deepcopy(provider.state.document)
    document["cases"][case]["connection_handoff"] = deepcopy(journal)
    provider.state.save(document)


def prepare(provider, case, fixture, session):
    if case != "connection_handoff" or provider.state.document["cases"][case].get("connection_handoff"):
        raise ValueError("Recover the existing connection handoff before creating another")
    admin = api_json(provider.request, provider.usage_control, "get", provider.base_url + "/api/auth/me")
    if admin.get("is_admin") is not True or admin.get("org_id") != fixture["tenant_id"]:
        raise ValueError("Connection handoff requires an existing administrator in the fixture workspace")
    profile = api_json(provider.request, provider.observer, "get", scope_url(provider.base_url, fixture))
    team_id = profile.get("product", {}).get("team_id")
    if not team_id or team_id != provider.binding.get("editor_team_id"):
        raise ValueError("Connection handoff requires the dedicated Product fixture team")
    token, provider_observation = installation_token()
    journal = {
        "run_id": fixture["run_id"], "product_id": fixture["product_id"], "project_id": fixture["project_id"],
        "session_id": session["id"], "revision": session["revision"], "team_id": team_id,
        "credential_id": str(uuid4()), "label": fixture["run_id"] + "-connection-handoff",
        "expires_at": (datetime.now(timezone.utc) + timedelta(minutes=15)).isoformat(),
        "before": fingerprints(credential_inventory(provider)), "provider_observation": provider_observation,
        "create_requested": False, "registered": False, "delete_requested": False, "cleanup_pending": True,
    }
    save(provider, case, journal)
    return token


def complete(provider, case, fixture, operation_id, token):
    journal = deepcopy(provider.state.document["cases"][case]["connection_handoff"])
    if journal.get("operation_id") not in (None, operation_id) or journal["create_requested"]:
        raise ValueError("Connection handoff must resume its original persisted operation")
    root = scope_url(provider.base_url, fixture, "/operations/" + quote(operation_id, safe=""))
    operation = api_json(provider.request, provider.owner, "get", root)
    if (operation.get("id") != operation_id or operation.get("state") != "waiting_external"
            or any(operation.get(key) != fixture[key] for key in ("tenant_id", "product_id", "project_id"))):
        raise ValueError("Administrator connection action is not bound to the waiting Product handoff")
    journal.update(operation_id=operation_id, create_requested=True)
    save(provider, case, journal)
    # Deliberately bypass the request recorder: credential values are never
    # evidence. Only independent metadata observations are retained below.
    response = provider.request.put(
        provider.base_url + "/api/auth/credentials/" + journal["credential_id"],
        headers=provider.headers(provider.usage_control),
        data={"service": "github", "credential_type": "oauth_token", "label": journal["label"],
              "value": token, "scope_hint": "team", "team_id": journal["team_id"], "expires_at": journal["expires_at"]},
        timeout=30_000,
    )
    if response.status not in (200, 201):
        raise AssertionError(f"Administrator connection registration returned HTTP {response.status}")
    own = credential_inventory(provider).get(journal["credential_id"])
    if not own or any(own.get(key) != value for key, value in {
        "label": journal["label"], "service": "github", "credential_type": "oauth_token", "scope": "team",
    }.items()):
        raise AssertionError("Product team cannot independently observe the registered connection")
    journal.update(registered=True, registered_metadata={key: own[key] for key in ("id", "label", "service", "credential_type", "scope", "expires_at", "created_at")})
    save(provider, case, journal)
    response = provider.request.post(root + "/reconcile", headers={
        **provider.headers(provider.owner), "If-Profile-Revision": str(journal["revision"]),
        "Idempotency-Key": project_operation_key(fixture["run_id"], fixture["project_id"], "handoff_reconcile"),
    }, timeout=30_000)
    if response.status not in (200, 202) or response.json().get("state") != "succeeded":
        raise AssertionError("Gateway did not complete the observed connection handoff")
    if response.json().get("peer_receipt", {}).get("provider_operation_id") != journal["credential_id"]:
        raise AssertionError("Gateway completed a different connection than the administrator registered")


def cleanup(provider, case):
    original = provider.state.document["cases"][case].get("connection_handoff")
    if original is None:
        return None
    journal = deepcopy(original)
    document, manifest = provider.state.document["cases"][case]["document"], provider.state.document["cases"][case]["manifest"]
    if (journal.get("run_id") != provider.run_id or case != "connection_handoff"
            or any(journal.get(key) != manifest.get(key) for key in ("product_id", "project_id"))
            or document.get("receipt", {}).get("product_id") != journal["product_id"]):
        raise ValueError("Connection cleanup differs from the durable Product ownership")
    if journal.get("cleanup_pending") is False:
        if fingerprints(credential_inventory(provider)) != journal["before"]:
            raise AssertionError("Retired connection inventory changed")
        return journal["cleanup"]
    fixture = {**provider.binding, "product_id": journal["product_id"], "project_id": journal["project_id"]}
    own = credential_inventory(provider).get(journal["credential_id"])
    expected = {"label": journal["label"], "service": "github", "credential_type": "oauth_token", "scope": "team"}
    if own is not None and (not journal["create_requested"] or any(own.get(key) != value for key, value in expected.items())):
        raise ValueError("Connection recovery differs from its owned registration")
    # Recover a response lost before complete() recorded the operation ID by
    # reading only this owned session. No new handoff is created during cleanup.
    session = api_json(provider.request, provider.owner, "get", scope_url(provider.base_url, fixture, "/onboarding-sessions/" + journal["session_id"]))
    pending = session.get("operation_ids", [])
    if len(pending) > 1 or journal.get("operation_id") and pending and pending != [journal["operation_id"]]:
        raise ValueError("Connection cleanup found an unrelated pending operation")
    for operation_id in pending:
        root = scope_url(provider.base_url, fixture, "/operations/" + quote(operation_id, safe=""))
        operation = api_json(provider.request, provider.owner, "get", root)
        if operation.get("kind") != "startHandoff" or operation.get("state") != "waiting_external":
            raise ValueError("Connection cleanup cannot cancel an unowned provider operation")
        action = "reconcile" if own is not None else "cancel"
        response = provider.request.post(root + "/" + action, headers={
            **provider.headers(provider.owner), "If-Profile-Revision": str(session["revision"]),
            "Idempotency-Key": project_operation_key(provider.run_id, journal["project_id"], "handoff_cleanup_" + action),
        }, timeout=30_000)
        expected_state = "succeeded" if own is not None else "cancelled"
        if response.status not in (200, 202) or response.json().get("state") != expected_state:
            raise AssertionError("Owned connection wait was not resolved before cleanup")
        if own is not None and response.json().get("peer_receipt", {}).get("provider_operation_id") != journal["credential_id"]:
            raise AssertionError("Recovery observed another connection")
    inventory = credential_inventory(provider)
    own = inventory.pop(journal["credential_id"], None)
    if fingerprints(inventory) != journal["before"]:
        raise ValueError("Other team connections changed; cleanup cannot claim an unchanged baseline")
    if own is not None:
        expected = {"label": journal["label"], "service": "github", "credential_type": "oauth_token", "scope": "team"}
        if not journal["create_requested"] or any(own.get(key) != value for key, value in expected.items()):
            raise ValueError("Refusing to delete a connection that differs from its owned intent")
        journal.update(delete_requested=True)
        save(provider, case, journal)
        response = provider.request.delete(provider.base_url + "/api/auth/credentials/" + journal["credential_id"],
                                           headers=provider.headers(provider.usage_control), timeout=30_000)
        if response.status not in (204, 404):
            raise AssertionError("Owned connection retirement did not complete")
    elif journal["create_requested"] and not journal["delete_requested"]:
        raise RuntimeError("Connection creation is uncertain; absence of metadata does not prove its secret was retired")
    if fingerprints(credential_inventory(provider)) != journal["before"]:
        raise AssertionError("Owned connection was not independently absent after retirement")
    journal.update(cleanup_pending=False, cleanup={"credential_id": journal["credential_id"], "owned_absent": True, "shared_unchanged": True})
    save(provider, case, journal)
    return journal["cleanup"]
