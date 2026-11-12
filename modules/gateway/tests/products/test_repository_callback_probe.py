"""Run the protected probe against real local Product HTTP/database handlers."""

import asyncio
import importlib.util
from pathlib import Path

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker

from src.product_onboarding import callback_auth
from tests.products import test_i13

spec = importlib.util.spec_from_file_location(
    "repository_callback_probe",
    Path(__file__).resolve().parents[4] / "tests/e2e/product_onboarding/product_v08_callback_probe.py",
)
probe = importlib.util.module_from_spec(spec)
spec.loader.exec_module(probe)


@pytest.mark.asyncio
async def test_owned_probe_uses_real_callback_auth_and_preserves_persisted_state(
    test_client,
    db_session,
    test_engine,
    source_member,
    monkeypatch,
):
    run_id = "product-42-1"
    monkeypatch.setattr(
        test_i13,
        "REQUEST",
        {
            **test_i13.REQUEST,
            "name": "eval-product-" + run_id + "-repository_recovery",
        },
    )
    attempt = await test_i13._confirmed_repository_attempt(
        test_client,
        db_session,
        source_member,
        monkeypatch,
        True,
        False,
        False,
        False,
    )
    monkeypatch.setattr("src.shared.database.get_session_factory", lambda: async_sessionmaker(test_engine, expire_on_commit=False))
    # The local test uses a one-second producer lifetime to exercise actual JWT
    # expiry quickly. The deployed probe always uses the deployed constant (60s).
    monkeypatch.setattr(callback_auth, "TOKEN_LIFETIME_SECONDS", 1)
    intent = {
        "run_id": run_id,
        "tenant_id": source_member.org_id,
        "actor_id": source_member.user_id,
        **{key: attempt[key] for key in ("product_id", "project_id", "session_id", "operation_id")},
        "plan": {**attempt["plan"], "confirmed": False},
        "native_id": "91",
    }
    operation, before = await probe.read_owned(intent)
    loop = asyncio.get_running_loop()
    observed = []

    async def request(identifier, token, payload):
        response = await test_client.post("/v1/product-callbacks/" + identifier, json=payload, headers={"Authorization": "Bearer " + token})
        value = response.status_code, response.json().get("detail", {}).get("code")
        observed.append(value)
        return value

    def send(*args):
        return asyncio.run_coroutine_threadsafe(request(*args), loop).result(timeout=10)

    result = await asyncio.to_thread(
        probe.exercise, operation, mint=callback_auth.mint_callback_token, lifetime=callback_auth.TOKEN_LIFETIME_SECONDS, send=send
    )
    _, after = await probe.read_owned(intent)
    assert before == after
    assert observed == [
        (409, "operation_resolved"),
        (409, "operation_resolved"),
        (409, "callback_scope_mismatch"),
        (403, "callback_audience_denied"),
        (409, "operation_resolved"),
    ]
    assert len(result) == 5
