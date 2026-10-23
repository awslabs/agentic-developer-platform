"""Fixture-backed metadata extraction and publication tests."""

import hashlib
import io
import json
import sqlite3
import tarfile

import pytest
from sqlalchemy import select

from src.crew.checkpoint_identity import CheckpointHelperIdentity
from src.crew.checkpoint_objects import VersionedCheckpointObjects
from src.crew.conversation_index import extract_conversations
from src.crew.targets import CrewOwner
from src.shared.models.crew_conversation import CrewConversation
from tests.crew.test_checkpoint_objects import S3Fixture
from tests.crew.test_checkpoint_store import context  # noqa: F401


def archive_with_conversations(kiro_records=None, include_codex=False):
    files = {
        ".claude/projects/-workspace/claude-1.jsonl": [
            {"type": "ai-title", "aiTitle": "Review plan", "sessionId": "claude-1"},
            {"type": "user", "timestamp": "2026-01-01T10:00:00Z", "message": {"role": "user", "content": "PRIVATE BODY"}},
            {"type": "assistant", "timestamp": "2026-01-01T11:00:00Z", "message": {"role": "assistant", "content": "SECRET REPLY"}},
        ],
        "sessions/dashboard_chat-kiro-1.jsonl": kiro_records
        if kiro_records is not None
        else [
            {"role": "user", "ts": "2026-01-02T12:00:00Z", "title": "Plan delivery", "text": "PRIVATE BODY"},
        ],
    }
    if include_codex:
        session_id = "11111111-2222-3333-4444-555555555555"
        files[".codex/owner-shell/history.jsonl"] = [
            {"session_id": session_id, "ts": 1792713600, "text": "Inspect backup"},
            {"session_id": session_id, "ts": 1792717200, "text": "PRIVATE CODEX FOLLOW-UP"},
        ]
        files[f".codex/owner-shell/sessions/2026/10/23/metadata-2026-10-23T00-00-00-{session_id}.json"] = [
            {"id": session_id, "timestamp": "2026-10-23T00:00:00Z", "cwd": "/workspace"},
        ]
    archive = io.BytesIO()
    manifest_files = {}
    with tarfile.open(fileobj=archive, mode="w") as output:
        for path, records in files.items():
            content = b"".join(json.dumps(record).encode() + b"\n" for record in records)
            member = tarfile.TarInfo(path)
            member.size = len(content)
            output.addfile(member, io.BytesIO(content))
            manifest_files[path] = {"sha256": hashlib.sha256(content).hexdigest(), "size": len(content)}
    body = archive.getvalue()
    manifest = json.dumps(
        {"format": 1, "crew_version": "0.8.0", "archive_sha256": hashlib.sha256(body).hexdigest(), "files": manifest_files}
    ).encode()
    return body, manifest


def test_headers_keep_only_titles_times_counts_and_archive_pointer():
    body, _ = archive_with_conversations()
    rows = extract_conversations(io.BytesIO(body))
    assert [(row["source"], row["title"], row["turn_count"]) for row in rows] == [
        ("claude_code", "Review plan", 2),
        ("kiro_crew", "Plan delivery", 1),
    ]
    assert all(not row["unreadable"] for row in rows)
    assert "PRIVATE BODY" not in repr(rows)
    assert "SECRET REPLY" not in repr(rows)


@pytest.mark.parametrize("malformed", [False, True])
@pytest.mark.parametrize("extra_body", [False, True])
async def test_verified_archive_publishes_owner_scoped_newest_first_rows(context, malformed, extra_body):  # noqa: F811
    store, factory = context
    async with factory.kw["bind"].begin() as connection:
        await connection.run_sync(CrewConversation.__table__.create)
    owner = CrewOwner("tenant-a", "user-a")
    candidate = await store.admit(owner, "conversations", expected_predecessor_id=None, now=100)
    identity = CheckpointHelperIdentity("pod", "a" * 52, hashlib.sha256(candidate.id.encode()).hexdigest(), "sha256:" + "f" * 64, candidate.id)
    s3 = S3Fixture()
    storage = VersionedCheckpointObjects(s3, "fixture-bucket")
    archive, manifest = archive_with_conversations(kiro_records=[{"role": "user", "ts": None}] if malformed else None)
    objects = {
        label: {"sha256": hashlib.sha256(content).hexdigest(), "size": len(content)}
        for label, content in (("archive", archive), ("manifest", manifest))
    }
    grants = await store.grant(candidate.id, identity, objects, storage, now=100)
    for label, content in (("archive", archive), ("manifest", manifest)):
        objects[label].update(bucket=grants[label]["bucket"], key=grants[label]["key"], version_id="fixture-version")
        s3.objects[(objects[label]["bucket"], objects[label]["key"], "fixture-version")] = content
    if extra_body:
        original_headers = storage.conversation_headers
        storage.conversation_headers = lambda items: [dict(header, body="SECRET_MATERIAL_SHOULD_NOT_PERSIST") for header in original_headers(items)]
    published = await store.complete(candidate.id, identity, objects, storage, now=100)
    assert published.status == "verified"
    result = await store.list_conversations(owner)
    if malformed:
        assert [(row["source"], row["unreadable"]) for row in result] == [("claude_code", False), ("kiro_crew", True)]
        assert result[1]["turn_count"] == 0
    else:
        assert [(row["source"], row["title"], row["turn_count"]) for row in result] == [
            ("kiro_crew", "Plan delivery", 1),
            ("claude_code", "Review plan", 2),
        ]
    assert all(row["checkpoint_id"] == candidate.id for row in result)
    assert len(await store.list_conversations(CrewOwner("tenant-a", "other"))) == 0
    assert len(await store.list_conversations(owner, source="claude_code")) == 1
    await store.complete(candidate.id, identity, objects, storage, now=100)
    async with factory() as session:
        assert len((await session.scalars(select(CrewConversation))).all()) == 2
    with sqlite3.connect(factory.kw["bind"].url.database) as database:
        columns = {column[1] for column in database.execute("PRAGMA table_info(crew_conversations)")}
        stored = repr(database.execute("SELECT * FROM crew_conversations").fetchall())
    assert not columns.intersection({"body", "text", "content", "message"})
    assert "PRIVATE BODY" not in stored
    assert "SECRET REPLY" not in stored
    assert "SECRET_MATERIAL_SHOULD_NOT_PERSIST" not in stored


def test_codex_history_joins_session_metadata_without_rollout_payloads():
    session_id = "11111111-2222-3333-4444-555555555555"
    history = [
        {"session_id": session_id, "ts": 1792713600, "text": "Explain the backup"},
        {"session_id": session_id, "ts": 1792717200, "text": "PRIVATE FOLLOW-UP BODY"},
    ]
    metadata_path = f".codex/owner-shell/sessions/2026/10/23/metadata-2026-10-23T00-00-00-{session_id}.json"
    metadata = {"id": session_id, "timestamp": "2026-10-23T00:00:00Z", "cwd": "/workspace", "cli_version": "1.0"}
    archive = io.BytesIO()
    with tarfile.open(fileobj=archive, mode="w") as output:
        for path, content in (
            (".codex/owner-shell/history.jsonl", b"".join(json.dumps(entry).encode() + b"\n" for entry in history)),
            (metadata_path, json.dumps(metadata).encode()),
        ):
            member = tarfile.TarInfo(path)
            member.size = len(content)
            output.addfile(member, io.BytesIO(content))
    rows = extract_conversations(io.BytesIO(archive.getvalue()))
    assert len(rows) == 1
    assert rows[0]["source"] == "codex"
    assert rows[0]["conversation_id"] == session_id
    assert rows[0]["archive_path"] == metadata_path
    assert rows[0]["title"] == "Explain the backup"
    assert rows[0]["turn_count"] == 2
    assert rows[0]["started_at"].isoformat() == "2026-10-23T00:00:00+00:00"
    assert rows[0]["last_activity_at"].isoformat() == "2026-10-23T01:00:00+00:00"
    assert rows[0]["unreadable"] is False
    assert "PRIVATE FOLLOW-UP BODY" not in repr(rows)


def test_unknown_kiro_record_is_unreadable_without_hiding_claude():
    body, _ = archive_with_conversations(kiro_records=[{"role": "new-vendor-shape", "other": "not a conversation"}])
    rows = extract_conversations(io.BytesIO(body))
    assert [(row["source"], row["unreadable"]) for row in rows] == [("claude_code", False), ("kiro_crew", True)]
    assert rows[1]["turn_count"] == 0
    assert rows[1]["title"] == "Untitled conversation"


def test_broken_codex_metadata_remains_visible_as_unreadable():
    archive = io.BytesIO()
    path = ".codex/owner-shell/sessions/2026/10/23/metadata-broken.json"
    with tarfile.open(fileobj=archive, mode="w") as output:
        member = tarfile.TarInfo(path)
        member.size = len(b"not-json")
        output.addfile(member, io.BytesIO(b"not-json"))
    rows = extract_conversations(io.BytesIO(archive.getvalue()))
    assert [(row["source"], row["conversation_id"], row["unreadable"]) for row in rows] == [("codex", "metadata-broken", True)]


async def test_three_sources_and_malformed_row_survive_two_verified_checkpoints(context):  # noqa: F811
    store, factory = context
    async with factory.kw["bind"].begin() as connection:
        await connection.run_sync(CrewConversation.__table__.create)
    owner = CrewOwner("tenant-a", "user-a")
    archive, manifest = archive_with_conversations(kiro_records=[{"role": "unknown-vendor-shape"}], include_codex=True)
    s3 = S3Fixture()
    storage = VersionedCheckpointObjects(s3, "fixture-bucket")
    predecessor = None
    for sequence in range(2):
        checkpoint = await store.admit(owner, f"three-source-{sequence}", expected_predecessor_id=predecessor, now=100)
        identity = CheckpointHelperIdentity("pod", "a" * 52, hashlib.sha256(checkpoint.id.encode()).hexdigest(), "sha256:" + "f" * 64, checkpoint.id)
        objects = {
            label: {"sha256": hashlib.sha256(content).hexdigest(), "size": len(content)}
            for label, content in (("archive", archive), ("manifest", manifest))
        }
        grants = await store.grant(checkpoint.id, identity, objects, storage, now=100)
        for label, content in (("archive", archive), ("manifest", manifest)):
            objects[label].update(bucket=grants[label]["bucket"], key=grants[label]["key"], version_id="three-source-version")
            s3.objects[(objects[label]["bucket"], objects[label]["key"], "three-source-version")] = content
        published = await store.complete(checkpoint.id, identity, objects, storage, now=100)
        assert published.status == "verified"
        predecessor = checkpoint.id
    result = await store.list_conversations(owner)
    assert [(row["source"], row["unreadable"]) for row in result] == [
        ("codex", False),
        ("claude_code", False),
        ("kiro_crew", True),
    ]
    assert all(row["checkpoint_id"] == predecessor for row in result)
    assert result[0]["title"] == "Inspect backup"
    assert len(await store.list_conversations(owner, source="codex")) == 1
    with sqlite3.connect(factory.kw["bind"].url.database) as database:
        stored = repr(database.execute("SELECT * FROM crew_conversations").fetchall())
        assert database.execute("SELECT count(*) FROM crew_conversations").fetchone()[0] == 6
    assert "PRIVATE BODY" not in stored
    assert "PRIVATE CODEX FOLLOW-UP" not in stored


def test_oversized_source_fields_mark_rows_unreadable_before_database_insert():
    long_session = "s" * 300
    long_slug = "x" * 1020
    files = {
        f"sessions/dashboard_chat-{long_session}.jsonl": b'{"role":"user","ts":"2026-01-01T00:00:00Z","title":"Safe title"}\n',
        f".claude/projects/{long_slug}/session.jsonl": b'{"type":"user","timestamp":"2026-01-01T00:00:00Z","message":{"content":"body"}}\n',
        ".codex/owner-shell/history.jsonl": (json.dumps({"session_id": long_session, "ts": 1792713600, "text": "Prompt title"}) + "\n").encode(),
        ".codex/owner-shell/sessions/2026/10/23/metadata-session.json": json.dumps(
            {"id": long_session, "timestamp": "2026-10-23T00:00:00Z"}
        ).encode(),
    }
    archive = io.BytesIO()
    with tarfile.open(fileobj=archive, mode="w") as output:
        for path, content in files.items():
            member = tarfile.TarInfo(path)
            member.size = len(content)
            output.addfile(member, io.BytesIO(content))
    rows = extract_conversations(io.BytesIO(archive.getvalue()))
    assert {row["source"] for row in rows} == {"kiro_crew", "claude_code", "codex"}
    assert all(row["unreadable"] for row in rows)
    assert all(len(row["conversation_id"]) == 64 and len(row["archive_path"]) <= 1024 for row in rows)
    assert all("body" not in repr(row) for row in rows)
