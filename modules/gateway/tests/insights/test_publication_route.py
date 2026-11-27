from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import HTTPException
from starlette.requests import Request

from src.insights_results import publication


def request(kind="stories", body=b"{}"):
    delivered = False

    async def receive():
        nonlocal delivered
        assert not delivered
        delivered = True
        return {"type": "http.request", "body": body, "more_body": False}

    return Request(
        {"type": "http", "method": "POST", "path": f"/internal/v1/{kind}/publish", "scheme": "https", "headers": [], "query_string": b""}, receive
    )


@pytest.fixture
def setup(monkeypatch):
    monkeypatch.setenv("INSIGHTS_ADMISSION_ENABLED", "true")
    verify = AsyncMock(return_value={"story_history": True})
    monkeypatch.setattr(publication, "verify_publication_authority", verify)
    return SimpleNamespace(verify=verify, db=SimpleNamespace(rollback=AsyncMock()), token="Bearer " + "a" * 43)


@pytest.mark.asyncio
@pytest.mark.parametrize("condition,code", [("disabled", 403), ("token", 401), ("revoked", 403), ("wrong_kind", 403), ("large", 413)])
async def test_rejected_before_forwarding(setup, monkeypatch, condition, code):
    if condition == "disabled":
        monkeypatch.delenv("INSIGHTS_ADMISSION_ENABLED")
    elif condition == "token":
        setup.token = "Bearer human-session"
    elif condition == "revoked":
        setup.verify.side_effect = HTTPException(403, detail="publication_revoked")
    elif condition == "wrong_kind":
        setup.verify.return_value = {"story_history": False}
    elif condition == "large":
        monkeypatch.setattr(publication, "MAX_BATCH_BYTES", 1)
    monkeypatch.setattr(publication.httpx, "AsyncClient", lambda **_: pytest.fail("Rejected upload reached the worker"))
    with pytest.raises(HTTPException) as error:
        await publication.publish(request(), "tenant", "job", setup.db, setup.token)
    assert error.value.status_code == code


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["stories", "pipelines", "deployments", "jira-snapshots"])
async def test_forwards_only_selected_job_to_private_worker(setup, monkeypatch, kind):
    setup.verify.return_value = {
        "story_history": kind == "stories",
        "feed_mode": "repository.deployments.v1" if kind == "deployments" else None,
        "jira_snapshot": kind == "jira-snapshots",
    }
    seen = {}

    class Client:
        def __init__(self, **kwargs):
            assert kwargs["follow_redirects"] is False

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

        @asynccontextmanager
        async def stream(self, method, url, **kwargs):
            seen.update(method=method, url=url, **kwargs)
            assert setup.db.rollback.await_count == 1
            yield httpx.Response(200, json={"dataset_version": "f" * 64})

    monkeypatch.setattr(publication.httpx, "AsyncClient", Client)
    result = await publication.publish(request(kind), "tenant", "job", setup.db, setup.token)
    setup.verify.assert_awaited_once_with("tenant", "job", setup.db, setup.token)
    assert seen == {
        "method": "POST",
        "url": publication.WORKER + f"/internal/v1/{kind}/publish",
        "params": {"tenant_id": "tenant", "job_id": "job"},
        "headers": {"Authorization": setup.token, "Content-Type": "application/json"},
        "content": b"{}",
    }
    assert result.status_code == 200 and result.headers["cache-control"] == "no-store"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "kind,authorized_kind",
    [
        (kind, authorized_kind)
        for kind in ("stories", "pipelines", "deployments", "jira-snapshots")
        for authorized_kind in ("stories", "pipelines", "deployments", "jira-snapshots")
        if kind != authorized_kind
    ],
)
async def test_rejects_cross_feed_publication_before_forwarding(setup, monkeypatch, kind, authorized_kind):
    setup.verify.return_value = {
        "story_history": authorized_kind == "stories",
        "feed_mode": "repository.deployments.v1" if authorized_kind == "deployments" else "pipeline.runs.v1",
        "jira_snapshot": authorized_kind == "jira-snapshots",
    }
    monkeypatch.setattr(publication.httpx, "AsyncClient", lambda **_: pytest.fail("Wrong feed reached the worker"))
    with pytest.raises(HTTPException) as error:
        await publication.publish(request(kind), "tenant", "job", setup.db, setup.token)
    assert error.value.status_code == 403
