"""SCN-CONT-01: current Product feed state from independent collection receipts."""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from src.insights_results import status
from src.products.models import ProductInsightsPolicy

NOW = datetime(2026, 11, 25, 1, 5, tzinfo=UTC)
PUBLISHED_VERSION = "a" * 64


class FixedDatetime(datetime):
    @classmethod
    def now(cls, tz=None):
        return NOW.astimezone(tz)


def feed(binding_id, mode="repository.story_history.v1"):
    return {"feed": "github", "mode": mode, "binding_id": binding_id, "binding_generation": 1}


def binding(binding_id, state="healthy"):
    return SimpleNamespace(
        id=binding_id,
        project_id="project",
        provider="github",
        kind="repository",
        generation=1,
        unlinked_at=None,
        status=state,
        installation_id=binding_id,
        credential_id=None,
        managed_gitlab_product_id=None,
    )


def job(binding_id, *, published=None, cursor=None, items=0):
    now = NOW
    return SimpleNamespace(
        id=f"job-{binding_id}",
        state="succeeded",
        created_at=now - timedelta(minutes=4),
        completed_at=now - timedelta(minutes=2),
        retry_at=None,
        request={
            "attempt_started_at": (now - timedelta(minutes=3)).isoformat(),
            "cutoff": "2026-11-24T00:00:00Z",
            "published_version": published,
            "continuation_cursor": None,
            "pipeline_publication_required": False,
            "story_publication_required": True,
        },
        receipt={"items": items, "batch_id": binding_id, "continuation_cursor": cursor},
    )


def mounted(monkeypatch, *, enabled=True, selections=None, bindings=None, jobs=None):
    monkeypatch.setattr(status, "datetime", FixedDatetime)
    actor = SimpleNamespace(org_id="tenant", account_type="human")
    policy = SimpleNamespace(enabled=enabled, feeds=selections if selections is not None else [], interval_seconds=300)
    bindings = bindings or {}
    jobs = jobs or {}
    db = SimpleNamespace(get=AsyncMock(), scalar=AsyncMock(side_effect=list(jobs.values())))
    db.get.side_effect = lambda model, key, **_: policy if model is ProductInsightsPolicy else bindings.get(key[1])
    monkeypatch.setenv("INSIGHTS_STORY_TRACE_ENABLED", "true")
    scope = AsyncMock()
    monkeypatch.setattr(status, "scoped_product", scope)
    monkeypatch.setattr(status, "binding_view", lambda source, _: {"status": source.status})
    connection = AsyncMock(return_value=object())
    monkeypatch.setattr(status, "collection_connection_access", connection)
    app = FastAPI()
    app.include_router(status.router)
    app.dependency_overrides[status.get_db] = lambda: db
    app.dependency_overrides[status.get_current_user] = lambda: actor
    return TestClient(app), db, scope, connection


def test_ci_11_01_distinct_feed_receipts_and_missing_connection(monkeypatch):
    ids = ("empty", "backfill", "pending", "missing")
    client, db, _, _ = mounted(
        monkeypatch,
        selections=[feed(binding_id) for binding_id in ids],
        bindings={binding_id: binding(binding_id) for binding_id in ids[:-1]},
        jobs={
            "empty": job("empty", published="version-1", items=0),
            "backfill": job("backfill", cursor="next-page"),
            "pending": job("pending", items=3),
        },
    )
    response = client.get("/engineering-insights/v2/projects/project/sources/status?product_id=product")
    assert response.status_code == 200
    assert response.headers["Cache-Control"] == "no-store"
    rows = response.json()["sources"]
    assert [row["state"] for row in rows] == ["current", "backfilling", "publication_pending", "not_configured"]
    assert rows[0]["published_version"] == "version-1"
    assert rows[0]["collected_watermark"] == rows[0]["published_watermark"]
    assert rows[0]["admitted_at"] is None and rows[0]["published_at"] is None
    assert rows[0]["history_coverage"] == "complete"
    assert rows[1]["history_coverage"] == "partial" and rows[1]["owner_action"].startswith("Continue")
    assert rows[2]["published_watermark"] is None and rows[2]["collected_at"] is not None
    assert rows[3]["binding_id"] is None and rows[3]["last_attempt_at"] is None
    assert db.scalar.await_count == 3


def test_ci_11_01_revoked_source_releases_no_job_or_receipt(monkeypatch):
    client, db, _, connection = mounted(monkeypatch, selections=[feed("revoked")], bindings={"revoked": binding("revoked", "revoked")})
    response = client.get("/engineering-insights/v2/projects/project/sources/status?product_id=product")
    row = response.json()["sources"][0]
    assert row["state"] == "authorization_required" and row["error"] == "source_authorization_required"
    assert row["binding_id"] is None and row["source_connection_id"] is None and row["published_version"] is None
    db.scalar.assert_not_awaited()
    connection.assert_not_awaited()


def test_ci_11_01_off_and_denied_scope_do_not_query_optional_sources(monkeypatch):
    client, db, scope, connection = mounted(monkeypatch, selections=[feed("source")], bindings={"source": binding("source")})
    monkeypatch.setenv("INSIGHTS_STORY_TRACE_ENABLED", "false")
    response = client.get("/engineering-insights/v2/projects/project/sources/status?product_id=product")
    assert response.json()["sources"] == [] and response.json()["enabled"] is False
    db.get.assert_not_awaited()
    connection.assert_not_awaited()
    scope.side_effect = HTTPException(403)
    assert client.get("/engineering-insights/v2/projects/project/sources/status?product_id=product").status_code == 403
    db.get.assert_not_awaited()


def test_ci_11_01_disabled_policy_does_not_read_connections_or_jobs(monkeypatch):
    client, db, _, connection = mounted(monkeypatch, enabled=False, selections=[feed("source")], bindings={"source": binding("source")})
    response = client.get("/engineering-insights/v2/projects/project/sources/status?product_id=product")
    assert response.status_code == 200
    assert response.json()["sources"][0]["state"] == "disabled"
    assert response.json()["sources"][0]["binding_id"] is None
    assert db.get.await_count == 1
    db.scalar.assert_not_awaited()
    connection.assert_not_awaited()


def test_ci_11_01_delayed_failed_and_unsupported_feed_have_distinct_actions(monkeypatch):
    now = NOW
    delayed = job("delayed", published="version-1")
    delayed.created_at = now - timedelta(hours=2, minutes=2)
    delayed.completed_at = now - timedelta(hours=2)
    failed = job("failed")
    failed.state = "failed"
    failed.retry_at = now + timedelta(minutes=10)
    client, _, _, _ = mounted(
        monkeypatch,
        selections=[feed("delayed"), feed("failed"), {"feed": "other", "mode": "other.v1", "binding_id": "unknown"}],
        bindings={"delayed": binding("delayed"), "failed": binding("failed")},
        jobs={"delayed": delayed, "failed": failed},
    )
    response = client.get("/engineering-insights/v2/projects/project/sources/status?product_id=product")
    assert response.status_code == 200
    rows = response.json()["sources"]
    assert [row["state"] for row in rows] == ["delayed", "unavailable", "unsupported"]
    assert rows[0]["owner_action"].startswith("Check the collector schedule")
    assert rows[1]["next_retry_at"] == failed.retry_at.isoformat() and rows[1]["error"] == "collection_failed"
    assert rows[2]["error"] == "unsupported_feed" and rows[2]["binding_id"] is None


def test_ci_11_01_published_final_page_does_not_resume_consumed_cursor(monkeypatch):
    completed = job("completed", published=PUBLISHED_VERSION)
    completed.request["continuation_cursor"] = '{"until":"2026-11-25T01:00:00Z","page":2}'
    client, _, _, _ = mounted(
        monkeypatch, selections=[feed("completed")], bindings={"completed": binding("completed")}, jobs={"completed": completed}
    )

    response = client.get("/engineering-insights/v2/projects/project/sources/status?product_id=product")

    assert response.status_code == 200
    row = response.json()["sources"][0]
    assert row["state"] == "current"
    assert row["history_coverage"] == "complete"
    assert row["owner_action"] == "No action needed."
    assert row["published_version"] == PUBLISHED_VERSION


@pytest.mark.parametrize("window_end, expected_state", [(NOW - timedelta(minutes=5), "current"), (NOW - timedelta(hours=2), "delayed")])
def test_ci_11_01_jira_completion_needs_no_publication(monkeypatch, window_end, expected_state):
    completed = job("jira")
    completed.created_at = window_end
    completed.request.update(pipeline_publication_required=False, story_publication_required=False, jira_publication_required=False)
    source = binding("jira")
    source.provider, source.kind = "jira", "tracker"
    selection = {**feed("jira", "backlog.issue_snapshot.v1"), "feed": "jira"}
    client, _, _, _ = mounted(monkeypatch, selections=[selection], bindings={"jira": source}, jobs={"jira": completed})

    response = client.get("/engineering-insights/v2/projects/project/sources/status?product_id=product")

    assert response.status_code == 200
    row = response.json()["sources"][0]
    assert row["state"] == expected_state
    assert row["owner_action"] == ("No action needed." if expected_state == "current" else "Check the collector schedule and retry the feed.")
    assert row["collected_at"] == "2026-11-25T01:03:00+00:00"
    assert row["collected_watermark"] == window_end.isoformat()
    for field in ("admitted_at", "admitted_watermark", "published_at", "published_watermark", "published_version"):
        assert row[field] is None


def test_ci_11_01_jira_waits_for_required_publication(monkeypatch):
    completed = job("jira")
    completed.request.update(pipeline_publication_required=False, story_publication_required=False, jira_publication_required=True)
    source = binding("jira")
    source.provider, source.kind = "jira", "tracker"
    selection = {**feed("jira", "backlog.issue_snapshot.v1"), "feed": "jira"}
    client, db, _, _ = mounted(monkeypatch, selections=[selection], bindings={"jira": source}, jobs={"jira": completed})
    db.scalar.side_effect = [completed, completed]

    response = client.get("/engineering-insights/v2/projects/project/sources/status?product_id=product")

    assert response.status_code == 200
    pending = response.json()["sources"][0]
    assert pending["state"] == "publication_pending"
    assert pending["owner_action"] == "Check publication of the collected batch."
    assert pending["collected_watermark"] == "2026-11-25T01:01:00+00:00"
    for field in ("admitted_at", "admitted_watermark", "published_at", "published_watermark", "published_version"):
        assert pending[field] is None

    completed.request["published_version"] = PUBLISHED_VERSION
    response = client.get("/engineering-insights/v2/projects/project/sources/status?product_id=product")

    assert response.status_code == 200
    published = response.json()["sources"][0]
    assert published["state"] == "current"
    assert published["owner_action"] == "No action needed."
    assert published["published_version"] == PUBLISHED_VERSION
    for field in ("collected_watermark", "admitted_watermark", "published_watermark"):
        assert published[field] == "2026-11-25T01:01:00+00:00"
    assert published["admitted_at"] is None and published["published_at"] is None


@pytest.mark.parametrize(
    "created_at, cursor, expected_watermark, expected_state",
    [
        ("2026-11-25T01:00:00Z", None, "2026-11-25T01:00:00+00:00", "current"),
        ("2026-11-25T01:01:00Z", '{"until":"2026-11-25T01:00:00Z","page":2}', "2026-11-25T01:00:00+00:00", "current"),
        ("2026-11-24T23:00:00Z", None, "2026-11-24T23:00:00+00:00", "delayed"),
        ("2026-11-25T01:01:00Z", '{"until":"2026-11-24T23:00:00Z","page":2}', "2026-11-24T23:00:00+00:00", "delayed"),
    ],
)
def test_ci_11_01_freshness_uses_covered_window_not_cutoff_or_completion(monkeypatch, created_at, cursor, expected_watermark, expected_state):
    completed = job("window", published=PUBLISHED_VERSION)
    completed.created_at = datetime.fromisoformat(created_at)
    completed.request["continuation_cursor"] = cursor
    client, _, _, _ = mounted(monkeypatch, selections=[feed("window")], bindings={"window": binding("window")}, jobs={"window": completed})

    response = client.get("/engineering-insights/v2/projects/project/sources/status?product_id=product")

    assert response.status_code == 200
    row = response.json()["sources"][0]
    for field in ("collected_watermark", "admitted_watermark", "published_watermark"):
        assert row[field] == expected_watermark
    assert row["collected_at"] == "2026-11-25T01:03:00+00:00"
    assert row["admitted_at"] is None and row["published_at"] is None
    assert row["state"] == expected_state
    assert row["owner_action"] == ("No action needed." if expected_state == "current" else "Check the collector schedule and retry the feed.")


@pytest.mark.parametrize("cursor", ['{"until":"2026-11-25T01:02:00Z"}', '{"until":"2026-11-25T01:00:00"}', "not-json", "[]"])
def test_ci_11_01_invalid_collection_window_releases_no_status(monkeypatch, cursor):
    completed = job("invalid", published=PUBLISHED_VERSION)
    completed.request["continuation_cursor"] = cursor
    client, _, _, _ = mounted(monkeypatch, selections=[feed("invalid")], bindings={"invalid": binding("invalid")}, jobs={"invalid": completed})

    response = client.get("/engineering-insights/v2/projects/project/sources/status?product_id=product")

    assert response.status_code == 409
    assert response.json() == {"detail": {"code": "invalid_collection_window"}}
