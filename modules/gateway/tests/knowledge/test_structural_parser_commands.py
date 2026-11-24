from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException

from src.knowledge import structural_parser_commands as commands
from src.knowledge.structural_parser_runtime import descriptor

IMAGE = "registry.example/parser@sha256:" + "a" * 64


def fixture(monkeypatch):
    authority = SimpleNamespace(asset_id="asset", attempt_id="attempt", product_id="product", tenant_id="tenant", asset_type="repo")
    plan = {
        "attempt_id": "attempt",
        "operation_id": "operation",
        "source_revision": "b" * 40,
        "configuration_revision": 2,
        "binding_generation": 1,
        "configuration": {
            "engines": {"structure": "scip-v1"},
            "capabilities": {"structure": True, "impact": False},
            "limits": {"compute_seconds": 300},
        },
    }
    args = {"source_digest": "c" * 64, "archive_sha256": "d" * 64, "archive_bytes": 10240, "languages": ["python"], "deadline_seconds": 300}
    db, gateway = AsyncMock(), AsyncMock()
    gateway.scalar.return_value = SimpleNamespace(state="running")
    monkeypatch.setenv("PRODUCT_STRUCTURE_PARSER_IMAGE", IMAGE)
    monkeypatch.setattr(commands, "load", AsyncMock(return_value=(2, None)))
    return authority, plan, args, db, gateway


@pytest.mark.asyncio
async def test_reservation_precedes_external_create_and_uncertain_create_is_not_replayed(monkeypatch):
    authority, plan, args, db, gateway = fixture(monkeypatch)
    db.scalar.return_value = plan
    calls = []

    class Runtime:
        def job(self, authority, selected, *, create=False):
            assert db.commit.await_count == 1
            calls.append(create)
            raise HTTPException(503, "Uncertain create")

    with pytest.raises(HTTPException):
        await commands.command(db, gateway, authority, "start", args, runtime_factory=Runtime)
    assert calls == [True]
    persisted = db.execute.call_args.args[1]["record"]
    import json

    plan["parser_runtime"] = json.loads(persisted)
    with pytest.raises(HTTPException):
        await commands.command(db, gateway, authority, "start", args, runtime_factory=Runtime)
    assert calls == [True, False]
    assert db.commit.await_count == 1


@pytest.mark.asyncio
async def test_existing_job_reconciles_exact_uid_without_creation(monkeypatch):
    authority, plan, args, db, gateway = fixture(monkeypatch)
    record = {"state": "creating", "descriptor": descriptor(authority, plan, args, IMAGE)}
    plan["parser_runtime"] = record
    db.scalar.side_effect = [plan, deepcopy(record)]

    class Runtime:
        def job(self, authority, selected, *, create=False):
            assert create is False
            return {"metadata": {"uid": "original-job"}}

    result = await commands.command(db, gateway, authority, "start", args, runtime_factory=Runtime)
    assert result["manifest"]["attempt_id"] == authority.attempt_id
    assert '"uid": "original-job"' in db.execute.call_args.args[1]["record"]


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["terminal", "configuration", "descriptor", "deleting", "uid"])
async def test_changed_or_closed_admission_cannot_launch_parser(monkeypatch, change):
    authority, plan, args, db, gateway = fixture(monkeypatch)
    record = {"state": "created", "descriptor": descriptor(authority, plan, args, IMAGE), "uid": "original-job"}
    plan["parser_runtime"] = record
    db.scalar.return_value = plan
    if change == "terminal":
        gateway.scalar.return_value.state = "succeeded"
    elif change == "configuration":
        commands.load.return_value = (3, None)
    elif change == "descriptor":
        args["source_digest"] = "e" * 64
    elif change == "deleting":
        record["state"] = "deleting"

    class Runtime:
        def job(self, authority, selected, *, create=False):
            assert change == "uid" and create is False
            return {"metadata": {"uid": "replacement"}}

    with pytest.raises(HTTPException):
        await commands.command(db, gateway, authority, "start", args, runtime_factory=Runtime)
    db.execute.assert_not_awaited()
