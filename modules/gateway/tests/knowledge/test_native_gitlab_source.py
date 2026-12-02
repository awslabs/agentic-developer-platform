"""GitLab identity, revision and current-grant checks without live credentials."""

from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException

from src.knowledge import gitlab_source as gitlab


@pytest.fixture
def source():
    return SimpleNamespace(
        binding=SimpleNamespace(
            id="binding", native_id="42", namespace="group/nested/repo", desired={}, managed_gitlab_product_id=None, generation=1
        ),
        instance="https://gitlab.example.test",
        connection=SimpleNamespace(id="connection"),
        connection_revision="v1",
        project=SimpleNamespace(id="project"),
        relationship=SimpleNamespace(id="relationship"),
    )


@pytest.mark.parametrize("mutation", [None, "repository", "namespace", "commit", "pin"])
async def test_repository_and_commit_are_attested(source, monkeypatch, mutation):
    repo = {"id": 42, "path_with_namespace": "group/nested/repo", "default_branch": "main"}
    commit = {"id": "a" * 40}
    if mutation == "repository":
        repo["id"] = 43
    if mutation == "namespace":
        repo["path_with_namespace"] = "other/repo"
    if mutation == "commit":
        commit["id"] = "main"
    if mutation == "pin":
        source.binding.desired = {"source_revision": "b" * 40}

    @asynccontextmanager
    async def client(_):
        yield object(), {}

    monkeypatch.setattr(gitlab, "client_for", client)
    read = AsyncMock(side_effect=[repo, commit])
    monkeypatch.setattr(gitlab, "read_json", read)
    if mutation:
        with pytest.raises(HTTPException):
            await gitlab.describe(source)
    else:
        result = await gitlab.describe(source)
        assert result["source_ref"] == "https://gitlab.example.test/group/nested/repo"
        assert result["source_revision"] == "a" * 40
        assert result["tracks_default_branch"] is True
        assert read.call_args.args[1].endswith("/repository/commits/main")


@pytest.mark.parametrize("field", ["binding_generation", "connection_id", "connection_revision", "instance_url", "repository_id", "relationship_id"])
async def test_stale_grant_rejected(source, monkeypatch, field):
    grant = {**gitlab.identity(source), "authorized_by": "owner"}
    grant[field] = "changed"
    resolve = AsyncMock(return_value=source)
    monkeypatch.setattr(gitlab, "resolve", resolve)
    with pytest.raises(HTTPException):
        await gitlab.current(object(), "tenant", "product", grant)
    assert resolve.call_args.kwargs["actor_id"] == "owner"


async def test_pinned_source_remains_pinned(source, monkeypatch):
    source.binding.desired = {"source_revision": "a" * 40}

    @asynccontextmanager
    async def client(_):
        yield object(), {}

    monkeypatch.setattr(gitlab, "client_for", client)
    monkeypatch.setattr(
        gitlab,
        "read_json",
        AsyncMock(side_effect=[{"id": 42, "path_with_namespace": "group/nested/repo", "default_branch": "main"}, {"id": "a" * 40}]),
    )
    assert (await gitlab.describe(source))["tracks_default_branch"] is False


async def test_product_indexing_uses_verified_gitlab_commit_not_profile_observation(monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from src.knowledge import product_sources

    source = SimpleNamespace(binding=SimpleNamespace(provider="gitlab", observed={"source_revision": "observation-sha256:" + "a" * 64}))
    describe = AsyncMock(return_value={"source_revision": "b" * 40})
    monkeypatch.setattr(product_sources, "describe_source", describe)
    assert await product_sources.indexing_revision(source) == "b" * 40
    describe.assert_awaited_once_with(source)
    describe.side_effect = HTTPException(409, "source revoked")
    with pytest.raises(HTTPException):
        await product_sources.indexing_revision(source)
