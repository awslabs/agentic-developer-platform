"""Durable report retries are independent of paid-worker execution."""

import json
from contextlib import asynccontextmanager
from types import SimpleNamespace
from uuid import uuid4

import asyncpg
import pytest
from app.adapters.operation_dispatch import OperationDispatcher
from app.adapters.serving_result_delivery import ServingResultDelivery
from app.models.registered_execution import ControllerOperationReport
from sqlalchemy.dialects import postgresql
from sqlalchemy.schema import CreateTable

from tests.test_operation_budget_ledger_postgres import (
    installation_postgres_url as installation_postgres_url,
)


@pytest.mark.parametrize("spot", [True, False], ids=["spot", "on-demand"])
@pytest.mark.parametrize("failure", ["transport", "response_lost", "wrong_receipt"])
async def test_fresh_reporter_resumes_original_result_without_execution(
    installation_postgres_url, failure, spot
):
    url = installation_postgres_url.replace("postgresql+asyncpg://", "postgresql://", 1)
    schema = "serving_delivery_" + uuid4().hex
    admin = await asyncpg.connect(url)
    await admin.execute(f'CREATE SCHEMA "{schema}"')

    @asynccontextmanager
    async def connect():
        connection = await asyncpg.connect(url, server_settings={"search_path": schema})
        try:
            yield connection
        finally:
            await connection.close()

    try:
        async with connect() as connection:
            await connection.execute(
                str(
                    CreateTable(
                        ControllerOperationReport.__table__,
                        include_foreign_key_constraints=[],
                    ).compile(dialect=postgresql.dialect())
                )
            )
        from harness_jobs.identity import (
            OperationRequest,
            encode_payload,
            payload_digest,
        )

        operations = []
        for operation, run in (
            ("original-operation", "original-run"),
            ("independent-operation", "independent-run"),
        ):
            request = OperationRequest(
                "provision",
                operation,
                {
                    "registered_spot": "true" if spot else "false",
                    "product_run_id": run,
                    "provider": "aws",
                    "registered_execution_mode": "issue-agent",
                    "registered_bootstrap": "skypilot-hybrid",
                    "controller_plan": json.dumps({
                        "version": 4,
                        "aws_native_placement": {"version": 1, "spot": spot},
                    }),
                },
            )
            operations.append(
                dict(
                    operation_id=operation,
                    org_id=str(uuid4()),
                    workspace_id=str(uuid4()),
                    plan_digest=payload_digest(request),
                    request_payload=encode_payload(request),
                )
            )

        async with connect() as connection:
            await connection.execute(
                "CREATE TABLE harness_operations (operation_id text PRIMARY KEY, "
                "org_id text, workspace_id text, plan_digest text, request_payload text); "
                "CREATE TABLE harness_approval_consumption (operation_id text PRIMARY KEY, "
                "org_id text, workspace_id text, plan_digest text)"
            )
            for row in operations:
                await connection.execute(
                    "INSERT INTO harness_operations VALUES ($1,$2,$3,$4,$5)",
                    *(row[key] for key in ("operation_id", "org_id", "workspace_id", "plan_digest", "request_payload")),
                )
                await connection.execute(
                    "INSERT INTO harness_approval_consumption VALUES ($1,$2,$3,$4)",
                    *(row[key] for key in ("operation_id", "org_id", "workspace_id", "plan_digest")),
                )
        operation_connect = connect

        before = {row["operation_id"] for row in operations}

        calls, receipts = [], {}
        broken = True

        class Gateway:
            async def post(self, path, payload):
                nonlocal broken
                assert path == "/serving-result"
                assert set(payload) == {
                    "domain",
                    "operation_id",
                    "org_id",
                    "workspace_id",
                    "sha256",
                }
                calls.append(dict(payload))
                if broken and failure == "transport":
                    raise OSError("isolated transport unavailable")
                receipt = receipts.setdefault(
                    payload["operation_id"],
                    {
                        "operation_id": payload["operation_id"],
                        "sha256": payload["sha256"],
                        "comment_id": len(receipts) + 1,
                        "report_sha256": "b" * 64,
                        "final": True,
                    },
                )
                if broken:
                    if failure == "wrong_receipt":
                        return {**receipt, "operation_id": "foreign-operation"}
                    raise OSError("isolated response lost")
                return receipt

        gateway = Gateway()
        assert (
            await ServingResultDelivery(
                connect, gateway, operation_connect=operation_connect
            ).drain_once()
            == ()
        )
        async with connect() as connection:
            rows = await connection.fetch("SELECT * FROM controller_operation_reports")
            assert all(row["delivery_receipt_json"] is None for row in rows)
            assert all(
                row["delivery_error"] == "publication_deferred"
                and row["delivery_attempts"] == 1
                for row in rows
            )
            await connection.execute(
                "UPDATE controller_operation_reports SET delivery_after=now()-interval '1 second'"
            )
        broken = False
        assert (
            set(
                await ServingResultDelivery(
                    connect, gateway, operation_connect=operation_connect
                ).drain_once()
            )
            == before
        )
        assert (
            await ServingResultDelivery(
                connect, gateway, operation_connect=operation_connect
            ).drain_once()
            == ()
        )
        assert len(calls) == 4 and len(receipts) == 2
        async with connect() as connection:
            delivered = await connection.fetch(
                "SELECT operation_id,delivery_receipt_json,delivery_error FROM controller_operation_reports"
            )
            assert all(
                json.loads(row["delivery_receipt_json"])
                == receipts[row["operation_id"]]
                and row["delivery_error"] is None
                for row in delivered
            )
    finally:
        await admin.execute(f'DROP SCHEMA "{schema}" CASCADE')
        await admin.close()


async def test_paused_paid_dispatch_does_not_pause_report_delivery():
    calls = []

    async def drain():
        calls.append("report")
        return ("original-operation",)

    dispatcher = OperationDispatcher(
        None, None, enabled=False, result_delivery=SimpleNamespace(drain_once=drain)
    )
    assert await dispatcher.settle_once() == ()
    assert calls == ["report"]


@pytest.mark.parametrize(
    "operation_id", ["11111111-1111-4111-8111-111111111111", "unsafe\nvalue"]
)
async def test_deferred_report_log_identifies_operation_without_transport_secrets(
    monkeypatch, caplog, operation_id
):
    row = {
        "operation_id": operation_id,
        "org_id": "org",
        "workspace_id": "workspace",
        "sha256": "a" * 64,
    }

    class Connection:
        async def fetch(self, *args):
            return [row]

        async def execute(self, *args):
            pass

    @asynccontextmanager
    async def connect():
        yield Connection()

    async def enqueue(self):
        pass

    class Transport:
        async def post(self, *args):
            raise OSError("private-token-and-response-body")

    monkeypatch.setattr(ServingResultDelivery, "enqueue", enqueue)
    await ServingResultDelivery(
        connect, Transport(), operation_connect=connect
    ).drain_once()
    expected = "unavailable" if "\n" in operation_id else operation_id
    assert "operation_id=" + expected + " exception_type=OSError" in caplog.text
    assert "private-token-and-response-body" not in caplog.text
    assert "unsafe" not in caplog.text
    assert all(not record.exc_info for record in caplog.records)
