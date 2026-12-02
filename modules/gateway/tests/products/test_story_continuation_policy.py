"""A source continuation retains its collected parents without reviving denied evidence."""

import base64
from datetime import UTC, datetime, timedelta

import pytest
from fastapi import HTTPException
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from src.internal.connector_source_broker import story_native_rows
from src.internal.connector_story_policy import register_story_page, register_story_source
from src.products.connector_policy import descriptor_digest
from src.products.models import ConnectorEvidenceDependency, ProductOperation


@pytest.fixture
async def continuation():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as connection:
        for table in (ProductOperation.__table__, ConnectorEvidenceDependency.__table__):
            await connection.run_sync(table.create)
    async with async_sessionmaker(engine, expire_on_commit=False)() as db:
        now = datetime.now(UTC)
        source = dict(
            tenant_id="tenant",
            project_id="project",
            source_connection_id="connection",
            record_type="repository",
            record_id="8",
            record_revision="source-revision",
        )
        parent = {**source, "record_type": "story_merge", "record_id": "43", "record_revision": "2026-11-28T10:00:00Z"}
        receipt = {"content_digest": "a" * 64, "continuation_cursor": "sealed-cursor"}

        def operation(identifier, kind, state, request, **fields):
            row = ProductOperation(
                id=identifier,
                tenant_id="tenant",
                product_id="product",
                project_id="project",
                actor_id="owner",
                operation=kind,
                key_hash=identifier,
                request_hash=identifier,
                state=state,
                request=request,
                expires_at=now + timedelta(minutes=30),
                **fields,
            )
            db.add(row)
            return row

        scope = {"cell_id": "cell", "cutoff": "2026-11-28T09:00:00Z", "story_history": True, "source_refresh": True}
        previous = operation("previous", "collectConnectorSources", "succeeded", {**scope, "children": ["previous-child"]}, receipt=receipt)
        prior_child = operation(
            "previous-child",
            "collectConnectorSource",
            "succeeded",
            {"job_id": previous.id, "source_ref": source, "story_policy_refs": {"story_merge:43": parent}},
            binding_id="binding",
            binding_generation=2,
            receipt=receipt,
        )
        job = operation("current", "collectConnectorSources", "running", {**scope, "continuation_cursor": "sealed-cursor"})
        child = operation(
            "current-child",
            "collectConnectorSource",
            "running",
            {"job_id": job.id},
            binding_id="binding",
            binding_generation=2,
            lease_owner="attempt",
            lease_until=now + timedelta(minutes=5),
        )
        for identity, parents in ((source, []), (parent, [source])):
            db.add(
                ConnectorEvidenceDependency(
                    tenant_id="tenant",
                    project_id="project",
                    cell_id="cell",
                    identity_hash=descriptor_digest(identity),
                    revision=1,
                    identity=identity,
                    policy_refs=[],
                    depends_on=parents,
                    state="active",
                )
            )
        await db.commit()
        current = dict(tenant_id="tenant", project_id="project", cell_id="cell", source_selections=[source], provider="gitlab", attempt_id="attempt")
        yield db, source, parent, previous, prior_child, job, child, current
    await engine.dispose()


async def collect_note(fixture):
    db, source, _, _, _, _, child, current = fixture
    await register_story_source(db, "tenant", "project", "cell", child.id, source)
    payload = b'{"parent_id":"43","records":[{"id":500,"updated_at":"2026-11-28T10:01:00Z"}]}'
    await register_story_page(
        db, current, child.id, "story_note", {"payload": base64.b64encode(payload).decode(), "private": False}, 100, story_native_rows, "43"
    )


async def test_continuation_admits_notes_with_exact_retained_parent(continuation):
    await collect_note(continuation)
    db, _, parent, _, prior_child, _, child, _ = continuation
    assert child.request["story_parent_operation_id"] == prior_child.id
    assert child.request["story_policy_refs"]["story_merge:43"] == parent
    note = child.request["story_policy_refs"]["story_note:500"]
    from sqlalchemy import select

    admitted = await db.scalar(select(ConnectorEvidenceDependency).where(ConnectorEvidenceDependency.identity_hash == descriptor_digest(note)))
    assert parent in admitted.depends_on


@pytest.mark.parametrize(
    "change",
    ["tenant", "project", "product", "cell", "cutoff", "cursor", "unfinished", "binding", "generation", "source", "child_receipt", "revoked"],
)
async def test_continuation_cannot_import_foreign_or_revoked_parents(continuation, change):
    db, _, parent, previous, prior_child, _, child, _ = continuation
    if change in ("tenant", "project", "product"):
        setattr(previous, change + "_id", "foreign")
    elif change in ("cell", "cutoff"):
        previous.request = {**previous.request, "cell_id" if change == "cell" else "cutoff": "foreign"}
    elif change == "cursor":
        previous.receipt = {**previous.receipt, "continuation_cursor": "other-cursor"}
    elif change == "unfinished":
        previous.state = "running"
    elif change == "binding":
        prior_child.binding_id = "foreign"
    elif change == "generation":
        prior_child.binding_generation = 3
    elif change == "source":
        prior_child.request = {**prior_child.request, "source_ref": {**prior_child.request["source_ref"], "record_id": "9"}}
    elif change == "child_receipt":
        prior_child.receipt = {"content_digest": "b" * 64}
    else:
        db.add(
            ConnectorEvidenceDependency(
                tenant_id="tenant",
                project_id="project",
                cell_id="cell",
                identity_hash=descriptor_digest(parent),
                revision=2,
                identity=parent,
                policy_refs=[],
                depends_on=[],
                state="revoked",
            )
        )
    await db.commit()
    with pytest.raises(HTTPException) as denied:
        await collect_note(continuation)
    assert denied.value.status_code == 409
    assert "story_note:500" not in child.request.get("story_policy_refs", {})
