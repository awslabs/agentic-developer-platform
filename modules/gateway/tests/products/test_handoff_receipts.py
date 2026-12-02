"""Committed callback readback uses existing Product/actor access, without writes."""

import asyncio
import importlib.util
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace

import pytest
from sqlalchemy import event, select
from sqlalchemy.orm.attributes import flag_modified

from src.products.models import ProductOperation
from src.shared.models.organization import TeamMembership
from tests.products.test_handoff_regressions import connection_fixture


@pytest.fixture
async def completed_handoff(test_client, db_session, source_member):
    operation_id, path, _ = await connection_fixture(test_client, db_session, source_member, "aws_connection")
    operation = await db_session.get(ProductOperation, (source_member.org_id, operation_id))
    operation.provider_operation_id = "zzz-intended-effect"
    await db_session.commit()
    result = await test_client.post(path + "/reconcile", headers={"Idempotency-Key": "receipt_reconcile_key_123", "If-Profile-Revision": "1"})
    assert result.status_code == 202 and result.json()["state"] == "succeeded", result.text
    await db_session.refresh(operation)
    return operation, path


async def test_read_committed_callback_has_no_mutation_or_token_issuance(completed_handoff, test_client, test_engine, monkeypatch):
    operation, path = completed_handoff
    statements = []

    def record_statement(_conn, _cursor, statement, _parameters, _context, _many):
        statements.append(statement.lstrip().split()[0].upper())

    def reject_issuance(*_args):
        pytest.fail("Receipt observation must not issue callback authority")

    monkeypatch.setattr("src.product_onboarding.recovery.mint_callback_token", reject_issuance)
    event.listen(test_engine.sync_engine, "before_cursor_execute", record_statement)
    try:
        first = await test_client.get(path)
        second = await test_client.get(path)
    finally:
        event.remove(test_engine.sync_engine, "before_cursor_execute", record_statement)
    assert first.status_code == second.status_code == 200
    assert first.json() == second.json()
    assert first.json()["peer_receipt"] == operation.receipt["peer_receipt"]
    assert first.json()["callback_sequence"] == operation.callback_sequence == 1
    assert not {"INSERT", "UPDATE", "DELETE"}.intersection(statements)
    for hidden in ("callback_scope", "callback_producer", "token", "secret_arn", "receipt_reconcile_key_123"):
        assert hidden not in first.text


@pytest.mark.parametrize("corruption", ["no_callback", "sequence", "boolean_sequence", "tenant", "revision", "effect", "credential"])
async def test_readback_never_invents_or_exposes_invalid_receipt(completed_handoff, test_client, db_session, corruption):
    operation, path = completed_handoff
    receipt = deepcopy(operation.receipt)
    if corruption == "no_callback":
        receipt = {"coverage": "complete", "provider_operation_id": operation.provider_operation_id}
    elif corruption == "sequence":
        receipt["sequence"] += 1
    elif corruption == "boolean_sequence":
        receipt["sequence"] = True
    else:
        key, value = {
            "tenant": ("tenant_id", "another-tenant"),
            "revision": ("profile_revision", operation.expected_revision + 1),
            "effect": ("provider_operation_id", "another-effect"),
            "credential": ("access_token", "must-not-be-visible"),
        }[corruption]
        receipt["peer_receipt"][key] = value
    operation.receipt = receipt
    flag_modified(operation, "receipt")
    await db_session.commit()
    response = await test_client.get(path)
    assert response.status_code == 200, response.text
    assert response.json()["state"] == "succeeded"
    assert "peer_receipt" not in response.json() and "callback_sequence" not in response.json()
    assert "must-not-be-visible" not in response.text


async def test_committed_callback_is_hidden_after_product_membership_revocation(completed_handoff, test_client, db_session):
    operation, path = completed_handoff
    memberships = (await db_session.scalars(select(TeamMembership).where(TeamMembership.user_id == operation.actor_id))).all()
    assert memberships
    for membership in memberships:
        await db_session.delete(membership)
    await db_session.commit()
    response = await test_client.get(path)
    assert response.status_code == 404, response.text
    assert "peer_receipt" not in response.text


async def test_live_driver_reads_the_real_committed_callback(completed_handoff, test_client):
    """Local API contract; no deployed provider or live acceptance is claimed."""
    operation, path = completed_handoff
    source = Path(__file__).resolve().parents[4] / "tests/e2e/cli_uplift/product_handoffs.py"
    spec = importlib.util.spec_from_file_location("product_handoff_receipt_driver", source)
    driver = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(driver)
    loop = asyncio.get_running_loop()
    reads = []

    def get(url, *, headers, timeout):
        assert url == "https://example.test" + path and timeout == 30_000
        assert headers == {"Authorization": "Bearer independent-observer-session"}
        reads.append(url)
        response = asyncio.run_coroutine_threadsafe(test_client.get(path, headers=headers), loop).result(timeout=30)
        return SimpleNamespace(status=response.status_code, json=response.json)

    fixture = {
        "tenant_id": operation.tenant_id,
        "product_id": operation.product_id,
        "project_id": operation.project_id,
        "observer": {"access_token": "independent-observer-session"},
    }
    started = {
        "operation_id": operation.id,
        "operation_url": "https://example.test" + path,
        "before": {
            "revision": operation.expected_revision,
            "resume_path": f"/products/{operation.product_id}/projects/{operation.project_id}/onboarding-sessions/{operation.session_id}",
        },
    }
    result = await asyncio.to_thread(driver.observe_callback_receipt, SimpleNamespace(get=get), fixture, started, operation.provider_operation_id)
    assert result == {**operation.receipt["peer_receipt"], "operation_id": operation.id, "sequence": operation.callback_sequence}
    assert len(reads) == 1
