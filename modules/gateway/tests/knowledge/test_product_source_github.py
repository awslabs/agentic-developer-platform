"""Provider attestation protects against an installation or repository mix-up."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException

from src.knowledge import product_sources as sources


@pytest.mark.parametrize("mutation", [None, "installation", "account", "personal", "suspended", "repo", "owner", "name"])
async def test_native_attestation_checks_selected_installation_account_and_repository(monkeypatch, mutation):
    monkeypatch.setattr(sources, "app_credentials", lambda: ("505", "synthetic-key"))
    source = SimpleNamespace(
        connection=SimpleNamespace(installation_id="202", provider_scope_id="101"),
        binding=SimpleNamespace(namespace="101", native_id="303"),
    )
    installation = {"id": 202, "account": {"id": 101, "login": "fixture", "type": "Organization"}}
    repository = {"id": 303, "owner": {"id": 101}, "full_name": "fixture/service"}
    if mutation == "installation":
        installation["id"] = 404
    elif mutation == "account":
        installation["account"]["id"] = 404
    elif mutation == "personal":
        installation["account"]["type"] = "User"
    elif mutation == "suspended":
        installation["suspended_at"] = "2026-01-01T00:00:00Z"
    elif mutation == "repo":
        repository["id"] = 404
    elif mutation == "owner":
        repository["owner"]["id"] = 404
    elif mutation == "name":
        repository["full_name"] = "fixture/../other"
    client = AsyncMock()
    client.get_installation.return_value = installation
    client.get_installation_repository.return_value = repository
    if mutation:
        with pytest.raises(HTTPException):
            await sources.describe_source(source, client=client)
    else:
        result = await sources.describe_source(source, client=client)
        assert result["source_ref"] == "https://github.com/fixture/service"
        assert result["connection_name"] == "fixture"
        client.get_installation.assert_awaited_once_with(202)
        client.get_installation_repository.assert_awaited_once_with(202, 303)


@pytest.mark.parametrize("returned", ["a" * 40, "b" * 40, None])
async def test_pinned_commit_is_verified_without_following_default_branch(monkeypatch, returned):
    monkeypatch.setattr(sources, "app_credentials", lambda: ("505", "synthetic-key"))
    source = SimpleNamespace(
        connection=SimpleNamespace(installation_id="202", provider_scope_id="101"),
        binding=SimpleNamespace(namespace="101", native_id="303", desired={"source_revision": "a" * 40}),
    )
    client = AsyncMock()
    client.get_installation.return_value = {"id": 202, "account": {"id": 101, "login": "fixture", "type": "Organization"}}
    client.get_installation_repository.return_value = {"id": 303, "owner": {"id": 101}, "full_name": "fixture/service"}
    client.installation_request.return_value = {"sha": returned}
    if returned != "a" * 40:
        with pytest.raises(HTTPException):
            await sources.describe_source(source, client=client)
    else:
        result = await sources.describe_source(source, client=client)
        assert result["source_revision"] == "a" * 40 and result["tracks_default_branch"] is False
    client.installation_request.assert_awaited_once_with(202, "GET", "/repositories/303/commits/" + "a" * 40)


@pytest.mark.parametrize("revision", ["main", "", "../other", "a" * 39, True])
def test_pin_must_be_an_exact_github_commit(revision):
    with pytest.raises(HTTPException):
        sources.pinned_revision(SimpleNamespace(binding=SimpleNamespace(desired={"source_revision": revision})))


async def test_indexing_uses_verified_pin_instead_of_stale_observation(monkeypatch):
    source = SimpleNamespace(binding=SimpleNamespace(desired={"source_revision": "a" * 40}, observed={"source_revision": "b" * 40}))
    monkeypatch.setattr(sources, "describe_source", AsyncMock(return_value={"source_revision": "a" * 40}))
    assert await sources.indexing_revision(source) == "a" * 40
