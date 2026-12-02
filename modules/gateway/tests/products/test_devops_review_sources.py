"""Mounted saves bind the current native MR, without an AWS setup or paid run."""

import base64
import hashlib
from copy import deepcopy
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from l5_services.api.configuration import ConfigurationStore

from src.l5_backend_devops import DevopsService
from src.shared.models.base import utcnow
from tests.products.test_devops_repository_options import COMMIT, review_repository  # noqa: F401
from tests.products.test_managed_gitlab_source import managed_source_setup  # noqa: F401

BASE, TARGET = "b" * 40, "c" * 40


@pytest.fixture
async def review_save(review_repository, test_client, monkeypatch):  # noqa: F811
    fixture = review_repository
    path = fixture["root"] + "/services/devops/configuration"
    configured = await test_client.put(
        path,
        json={"service_id": "devops", "devops": {"space_mode": "create"}, "capabilities": ["investigation"], "enabled": False},
        headers={"Idempotency-Key": "devops_review_initial_01", "If-None-Match": "*"},
    )
    assert configured.status_code == 201, configured.text
    # Existing native binding/activation evidence is covered independently.
    # Keep real owner/source authority, population, versioning and HTTP routes.
    monkeypatch.setattr(DevopsService, "binding", AsyncMock())
    monkeypatch.setattr(ConfigurationStore, "_readiness", AsyncMock(return_value=("ready", [], configured.json()["settings"]["monitoring"])))
    fixture["repository"]["web_url"] = fixture["home"].instance_url + "/" + fixture["repository"]["path_with_namespace"]
    mr = {
        "iid": 4,
        "state": "opened",
        "source_project_id": 5,
        "target_project_id": 5,
        "sha": COMMIT,
        "diff_refs": {"base_sha": BASE, "head_sha": COMMIT},
        "source_branch": "candidate",
        "target_branch": "main",
        "web_url": fixture["repository"]["web_url"] + "/-/merge_requests/4",
    }
    state = {"mr": mr, "reads": [], "fault": None}

    async def provider(request):
        assert request.method == "GET"
        route = request.url.path.rsplit("/projects/5", 1)[1]
        state["reads"].append(route)
        if route == "":
            return httpx.Response(200, json=fixture["repository"])
        if route == "/merge_requests/4":
            result = deepcopy(mr)
            if state["fault"] == "mr_race" and state["reads"].count(route) > 1:
                result["sha"] = "d" * 40
            return httpx.Response(200, json=result)
        if route.startswith("/repository/commits/"):
            commit = route.rsplit("/", 1)[1]
            return httpx.Response(200, json={"id": "d" * 40 if state["fault"] == "base_missing" and commit == BASE else commit})
        if route == "/repository/branches/main":
            return httpx.Response(
                200, json={"commit": {"id": "d" * 40 if state["fault"] == "target_race" and state["reads"].count(route) > 1 else TARGET}}
            )
        assert route == "/repository/files/.aws-code-review.yaml" and request.url.params["ref"] == TARGET
        depth = "static-analysis" if state["fault"] == "depth_changed" else "verification-testing"
        raw = f"reviews:\n  default:\n    review_depth: {depth}\n".encode()
        return httpx.Response(
            200,
            json={
                "file_path": ".aws-code-review.yaml",
                "commit_id": TARGET,
                "encoding": "base64",
                "size": len(raw),
                "content": base64.b64encode(raw).decode(),
                "blob_id": hashlib.sha1(b"blob " + str(len(raw)).encode() + b"\0" + raw, usedforsecurity=False).hexdigest(),
            },
        )

    fixture["state"]["provider_request"] = provider
    head = fixture["reference"]
    sources = [{**head, "record_revision": BASE}, head]
    changes = {
        "enabled": True,
        "capabilities": ["investigation", "release_readiness"],
        "source_refs": sources,
        "overrides": [{"field": "source_refs", "value": sources, "reason": "Review the verified merge request comparison"}],
        "devops": {
            **configured.json()["settings"]["devops"],
            "code_review": {
                "repository_ref": head,
                "provider": "gitlab",
                "registration_id": "service",
                "association_id": "association",
                "native_endpoint": "https://gitlab.example.test",
                "automatic_review": False,
                "verification_testing": True,
                "review_depth": "verification-testing",
                "change_number": 4,
            },
            "trigger_policies": [
                {
                    "trigger_id": "review",
                    "capability": "release_readiness",
                    "kind": "manual",
                    "enabled": True,
                    "binding_id": "binding",
                    "source_refs": [head],
                }
            ],
        },
    }
    return {**fixture, "path": path, "initial": configured.json(), "etag": configured.headers["etag"], "changes": changes, "provider": state}


async def save(client, fixture):
    return await client.put(
        fixture["path"], json=fixture["changes"], headers={"Idempotency-Key": "devops_review_save_0001", "If-Match": fixture["etag"]}
    )


async def test_save_and_refresh_authorize_only_verified_merge_request_comparison(review_save, test_client):
    fixture = review_save
    saved = await save(test_client, fixture)
    assert saved.status_code == 200, saved.text
    assert saved.json()["settings"]["source_refs"] == fixture["changes"]["source_refs"]
    assert saved.json()["settings"]["devops"]["code_review"]["change_number"] == 4
    assert saved.json()["settings"]["capabilities"] == ["investigation", "release_readiness"]
    assert fixture["provider"]["reads"].count("/merge_requests/4") == 2
    assert fixture["provider"]["reads"].count("/repository/branches/main") == 2
    options = await test_client.get(fixture["path"] + "/options")
    assert options.json()["sources"] == [fixture["reference"]]  # The verified base is not a globally selectable historical pin.
    profile = await test_client.get(fixture["root"])
    refreshed = await test_client.post(
        fixture["path"] + "/refresh",
        json={"profile_ref": {**saved.json()["settings"]["profile_ref"], "record_revision": str(profile.json()["revision"])}},
        headers={"Idempotency-Key": "devops_review_refresh_01", "If-Match": saved.headers["etag"]},
    )
    assert refreshed.status_code == 200, refreshed.text
    assert refreshed.json()["settings"]["source_refs"] == saved.json()["settings"]["source_refs"]


@pytest.mark.parametrize(
    "fault,code",
    [
        ("base_changed", "code_review_comparison_changed"),
        ("number_missing", "code_review_change_selection_required"),
        ("closed", "code_review_candidate_not_selected"),
        ("foreign_mr", "code_review_candidate_not_selected"),
        ("head_changed", "code_review_candidate_not_selected"),
        ("depth_changed", "code_review_comparison_changed"),
        ("base_missing", "code_review_target_unverified"),
        ("mr_race", "code_review_change_changed"),
        ("target_race", "code_review_change_changed"),
    ],
)
async def test_invalid_or_changed_comparison_never_appends_configuration(review_save, test_client, fault, code):
    fixture = review_save
    fixture["provider"]["fault"] = fault
    if fault == "base_changed":
        fixture["changes"]["source_refs"][0]["record_revision"] = "d" * 40
    elif fault == "number_missing":
        fixture["changes"]["devops"]["code_review"].pop("change_number")
    elif fault == "closed":
        fixture["provider"]["mr"]["state"] = "closed"
    elif fault == "foreign_mr":
        fixture["provider"]["mr"]["target_project_id"] = 6
    elif fault == "head_changed":
        fixture["provider"]["mr"]["sha"] = "d" * 40
    rejected = await save(test_client, fixture)
    assert rejected.status_code == 409, rejected.text
    assert rejected.json()["detail"]["code"] == code
    current = await test_client.get(fixture["path"])
    assert current.status_code == 200, current.text
    assert current.json()["revision"] == fixture["initial"]["revision"]
    assert current.json()["settings"] == fixture["initial"]["settings"]


async def test_pausing_existing_setup_preserves_comparison_after_mr_closes_and_source_expires(review_save, test_client, db_session):
    fixture = review_save
    saved = await save(test_client, fixture)
    assert saved.status_code == 200, saved.text
    fixture["provider"]["mr"]["state"] = "closed"
    binding = fixture["binding"]
    binding.observed = {**binding.observed, "stale_after": (utcnow() - timedelta(seconds=1)).isoformat()}
    await db_session.commit()
    reads = list(fixture["provider"]["reads"])
    paused = await test_client.put(
        fixture["path"],
        json={"devops": {**saved.json()["settings"]["devops"], "paused": True}},
        headers={"Idempotency-Key": "devops_pause_existing_01", "If-Match": saved.headers["etag"]},
    )
    assert paused.status_code == 200, paused.text
    assert paused.json()["settings"]["devops"]["paused"] is True
    assert paused.json()["settings"]["source_refs"] == saved.json()["settings"]["source_refs"]
    assert fixture["provider"]["reads"] == reads


async def test_exact_legacy_comparison_can_be_preserved_but_not_replaced(review_save, monkeypatch):
    from fastapi import HTTPException

    from src import l5_devops_review_sources

    settings = deepcopy(review_save["changes"])
    settings["devops"]["code_review"].pop("change_number")
    head = settings["devops"]["code_review"]["repository_ref"]
    backend = SimpleNamespace(
        actor=SimpleNamespace(org_id=head["tenant_id"]), source_rights=AsyncMock(return_value={(head["source_connection_id"], head["record_id"])})
    )
    previous = SimpleNamespace(settings=settings, revision=3)
    inspect = AsyncMock()
    monkeypatch.setattr(l5_devops_review_sources, "inspect_change", inspect)
    available = {
        "coverage": "complete",
        "next_cursor": None,
        "items": [{"connection_ref": {"id": head["source_connection_id"]}, "resources": [head]}],
    }
    await l5_devops_review_sources.add_review_sources(backend, head["source_connection_id"], head["project_id"], previous, available, {})
    assert available["items"][0]["resources"] == [head, settings["source_refs"][0]]
    changed = deepcopy(settings)
    changed["source_refs"][0]["record_revision"] = "d" * 40
    with pytest.raises(HTTPException) as error:
        await l5_devops_review_sources.add_review_sources(backend, head["source_connection_id"], head["project_id"], previous, available, changed)
    assert error.value.detail["code"] == "code_review_change_selection_required"
    inspect.assert_not_awaited()
