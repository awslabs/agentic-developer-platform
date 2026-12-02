"""Run the V09 preparation adapter through the real local Product/CLI routes.

Only the remote document read and CLI transport are replaced. These tests are
offline contract tests, not evidence of a deployed financial acceptance run.
"""

import asyncio
import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
from urllib.parse import urlsplit

import pytest
from sqlalchemy import select

from src.product_onboarding.financial_documents import FinancialDocument
from src.products.models import ProductChange, ProductOnboardingSession, ProductOperation
from src.shared.models.organization import Organization
from tests.products.test_financial_documents import DOCUMENT
from tests.products.test_i01 import REQUEST
from tests.products.test_i07_api import mutation_headers

pytest_plugins = ("tests.products.test_i07_api",)
ROOT = Path(__file__).resolve().parents[4]


@pytest.fixture
async def preparation(test_client, db_session, member, monkeypatch, tmp_path, request):
    import tests

    # The gateway and repository both have a tests package. Make the maintained
    # repository adapters visible only for this test's import, without changing
    # either package or copying their implementation into the gateway suite.
    monkeypatch.setattr(tests, "__path__", [*tests.__path__, str(ROOT / "tests")])
    monkeypatch.syspath_prepend(str(ROOT))
    import tests.e2e

    monkeypatch.setattr(tests.e2e, "__path__", [*tests.e2e.__path__, str(ROOT / "tests/e2e")])
    from tests.e2e.new_ui import test_product_resume as clients
    from tests.e2e.product_onboarding.product_v02_record import CaseEvidence
    from tests.e2e.product_onboarding.product_v09_live import prepare_financial_import

    connection = SimpleNamespace(
        id="connection-1",
        installation_id="789",
        org_id=member.org_id,
        provider="github",
        ownership_disputed=False,
        provider_scope_id="example",
    )
    monkeypatch.setattr("src.products.source_routes.connection_access", AsyncMock(return_value=connection))
    reader = AsyncMock(return_value=(FinancialDocument.model_validate(DOCUMENT), "a" * 40))
    monkeypatch.setattr("src.product_onboarding.financial_documents.read_document", reader)
    (await db_session.get(Organization, member.org_id)).name = "eval-regression-v09"
    await db_session.commit()
    case = getattr(request, "param", "financial_browser")
    assert case in ("financial_browser", "financial_expired")
    created = await test_client.post(
        "/v1/products", json={**REQUEST, "name": "eval-product-product-42-1-" + case}, headers={"Idempotency-Key": "v09_prepare_create_001"}
    )
    assert created.status_code == 201, created.text
    product = created.json()
    path = f"/v1/products/{product['product_id']}/projects/{product['project_id']}"
    bound = await test_client.post(
        path + "/bindings",
        json={
            "kind": "document",
            "provider": "github",
            "connection_ref": {"kind": "github_installation", "id": connection.id},
            "namespace": "456",
            "native_id": "123:plans/financials.json",
        },
        headers=mutation_headers(1, "v09_prepare_binding_001"),
    )
    assert bound.status_code == 201, bound.text
    binding = {"id": bound.json()["id"], "native_id": "123:plans/financials.json"}
    loop = asyncio.get_running_loop()

    class Request:
        def __getattr__(self, method):
            def send(url, **kwargs):
                parsed = urlsplit(url)
                route = parsed.path.removeprefix("/api") + ("?" + parsed.query if parsed.query else "")
                response = asyncio.run_coroutine_threadsafe(
                    test_client.request(
                        method.upper(),
                        route,
                        json=kwargs.get("data"),
                        headers=kwargs.get("headers"),
                    ),
                    loop,
                ).result(timeout=30)
                return SimpleNamespace(status=response.status_code, headers=response.headers, json=response.json, body=lambda: response.content)

            return send

    owner = {"access_token": "local-contract-token", "actor_id": member.user_id, "tenant_id": member.org_id}
    fixture = {
        "source_revision": "a" * 40,
        "run_id": "product-42-1",
        "tenant_id": member.org_id,
        "actor_id": member.user_id,
        "product_id": product["product_id"],
        "project_id": product["project_id"],
        "owner": owner,
        "observer": owner,
        "state_store": object(),
        "protected_cleanup": lambda: None,
        "evidence_context": {"deployment": {"observed": {"product_onboarding_enabled": True}}},
    }
    record = CaseEvidence()
    record.cli_events = []
    fixture["evidence_record"] = record
    provider = SimpleNamespace(base_url="https://example.test", request=Request())
    spec = importlib.util.spec_from_file_location("v09_contract_cli", ROOT / "modules/gateway/cli/adp-onboard.py")
    cli = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(cli)

    class Client:
        def request(self, method, route, body=None, **kwargs):
            response = getattr(provider.request, method.lower())(route, data=body, headers=kwargs.get("extra_headers"))
            assert 200 <= response.status < 300, response.json()
            return response.json()

    def execute_cli(binary, checksums, owner, base_url, arguments, *, input_body=None, record=None):
        args = list(arguments)
        if input_body is not None:
            payload = tmp_path / ("input-" + str(len(record.cli_events)) + ".json")
            payload.write_text(json.dumps(input_body))
            args[args.index("--input") + 1] = str(payload)
        result = cli.execute(cli.parser().parse_args([*args, "--json"]), Client())
        record.cli_events.append({"command": arguments, "result": result})
        return result["detail"]

    monkeypatch.setattr(clients, "installed_cli", execute_cli)

    async def run():
        return await asyncio.to_thread(prepare_financial_import, provider, fixture, binding, "local-cli", {}, record)

    manifest = {name: fixture[name] for name in ("tenant_id", "actor_id", "run_id", "source_revision", "product_id", "project_id")}
    manifest["idempotency_key"] = "v09_prepare_create_001"
    return SimpleNamespace(run=run, fixture=fixture, binding=binding, reader=reader, path=path, record=record, manifest=manifest, provider=provider)


@pytest.mark.asyncio
async def test_preparation_uses_cli_and_saved_source_then_confirms_only_date(preparation, test_client, db_session):
    from tests.e2e.cli_uplift.product_financials import DATE_PATH, verify_selective_date_import

    prepared = await preparation.run()
    before = prepared["profile_before_confirmation"]
    pending = prepared["session_before_confirmation"]
    allocation = before["configuration"]["financials"]["allocations"][0]
    assert allocation["amount"] == {"amount": "75.00", "currency": "USD"}
    assert allocation["period_end"] == "2026-12-31"
    target = await db_session.get(ProductChange, (preparation.fixture["tenant_id"], allocation["target_ref"]["record_revision"]))
    assert target.product_id == preparation.fixture["product_id"] and target.revision == 2
    assert [event["command"][0] for event in preparation.record.cli_events] == ["start", "step", "guide"]
    preparation.reader.assert_awaited_once()
    session_path = preparation.path + "/onboarding-sessions/" + prepared["session_id"]
    confirmed = await test_client.put(
        session_path + "/steps/financials",
        json={
            "action": "confirm",
            "proposal_id": prepared["proposal_id"],
            "confirmed_paths": [DATE_PATH],
        },
        headers=mutation_headers(pending["revision"], "v09_prepare_confirmation_001"),
    )
    assert confirmed.status_code == 200, confirmed.text
    after = (await test_client.get(preparation.path)).json()
    resumed = (await test_client.get(session_path)).json()
    verify_selective_date_import(
        before,
        pending,
        confirmed.json(),
        after,
        resumed,
        (await test_client.get(session_path)).json(),
        proposal_id=prepared["proposal_id"],
        expected_date=DOCUMENT["release_target_date"],
        source_ref=prepared["source_ref"],
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("fault", ("foreign_binding", "wrong_document", "revoked_binding"))
async def test_preparation_refuses_wrong_source_before_cli_or_provider_read(preparation, test_client, db_session, fault):
    from src.products.models import ProductSourceBinding

    if fault == "foreign_binding":
        preparation.binding["id"] = "some-other-project-binding"
    elif fault == "wrong_document":
        preparation.binding["native_id"] = "456:private/another-plan.json"
    else:
        row = await db_session.get(ProductSourceBinding, (preparation.fixture["tenant_id"], preparation.binding["id"]))
        row.status = "revoked"
        await db_session.commit()
    with pytest.raises(ValueError, match="accessible binding"):
        await preparation.run()
    preparation.reader.assert_not_awaited()
    assert preparation.record.cli_events == []
    assert (await db_session.scalars(select(ProductOnboardingSession))).all() == []
    assert {row.operation for row in await db_session.scalars(select(ProductOperation))} == {"createProduct", "createBinding"}


@pytest.mark.asyncio
async def test_preparation_requires_both_source_suggestions(preparation):
    preparation.reader.return_value = (FinancialDocument(release_target_date="2027-01-18"), "a" * 40)
    with pytest.raises(AssertionError, match="date-and-allocation"):
        await preparation.run()


@pytest.mark.asyncio
async def test_same_workflow_attempt_prepares_two_projects_without_key_collision(preparation, test_client):
    from tests.e2e.product_onboarding.product_v09_live import prepare_financial_import

    first = await preparation.run()
    created = await test_client.post(
        "/v1/products", json={**REQUEST, "name": "eval-product-product-42-1-financial_cli"}, headers={"Idempotency-Key": "v09_prepare_second_product"}
    )
    assert created.status_code == 201, created.text
    second = created.json()
    path = f"/v1/products/{second['product_id']}/projects/{second['project_id']}"
    selected = await test_client.post(
        path + "/bindings",
        json={
            "kind": "document",
            "provider": "github",
            "namespace": "456",
            "native_id": preparation.binding["native_id"],
            "connection_ref": {"kind": "github_installation", "id": "connection-1"},
        },
        headers=mutation_headers(1, "v09_prepare_second_binding"),
    )
    assert selected.status_code == 201, selected.text
    fixture = {**preparation.fixture, "product_id": second["product_id"], "project_id": second["project_id"]}
    binding = {**preparation.binding, "id": selected.json()["id"]}
    prepared = await asyncio.to_thread(
        prepare_financial_import,
        preparation.provider,
        fixture,
        binding,
        "local-cli",
        {},
        preparation.record,
    )
    assert first["session_id"] != prepared["session_id"]
    assert first["source_ref"]["project_id"] != prepared["source_ref"]["project_id"]
    assert preparation.reader.await_count == 2


@pytest.mark.asyncio
async def test_two_regression_passes_keep_scoped_source_and_model_retry_keys(preparation, test_client, db_session, monkeypatch):
    from src.products.evaluation_cleanup import retire_run_product
    from tests.e2e.cli_uplift.product_guidance import guide_with_installed_cli
    from tests.e2e.product_onboarding.product_v06_live import idempotency_key
    from tests.e2e.product_onboarding.product_v07_live import guidance_key

    monkeypatch.setenv("BG_PRODUCT_ONBOARDING_MODEL_ID", "fixture-model")
    model = AsyncMock(return_value={"model": "fixture-model", "content": [{"type": "text", "text": '{"proposals":[]}'}]})
    monkeypatch.setattr("src.product_onboarding.routes.metered_model_call", model)
    scopes, keys = [], []
    for attempt in range(2):
        for case in ("source_recovery", "guidance_effects"):
            create_key = "repeatability_" + case + "_" + str(attempt)
            created = await test_client.post(
                "/v1/products", json={**REQUEST, "name": "eval-product-product-42-1-" + case}, headers={"Idempotency-Key": create_key}
            )
            assert created.status_code == 201, created.text
            fixture = {**preparation.fixture, **{key: created.json()[key] for key in ("product_id", "project_id")}}
            path = f"/v1/products/{fixture['product_id']}/projects/{fixture['project_id']}"
            scopes.append(fixture["project_id"])
            if case == "source_recovery":
                key = idempotency_key(fixture["run_id"], "source-repository-create", project_id=fixture["project_id"])
                for _ in range(2):
                    selected = await test_client.post(
                        path + "/bindings",
                        json={
                            "kind": "repository",
                            "provider": "github",
                            "namespace": "456",
                            "native_id": "123",
                            "connection_ref": {"kind": "github_installation", "id": "connection-1"},
                        },
                        headers=mutation_headers(1, key),
                    )
                    assert selected.status_code in (200, 201), selected.text
            else:
                key = guidance_key(fixture["run_id"], "start", project_id=fixture["project_id"])
                for _ in range(2):
                    started = await test_client.post(path + "/onboarding-sessions", json={}, headers=mutation_headers(1, key))
                    assert started.status_code in (200, 201), started.text
                for _ in range(2):
                    response = await asyncio.to_thread(
                        guide_with_installed_cli,
                        "local-cli",
                        {},
                        fixture,
                        preparation.provider.base_url,
                        started.json(),
                        preparation.record,
                        mode="model",
                    )
                    assert response["mode"] == "model"
            keys.append(key)
            manifest = {name: fixture[name] for name in ("tenant_id", "actor_id", "run_id", "source_revision", "product_id", "project_id")}
            manifest["idempotency_key"] = create_key
            receipt = await retire_run_product(db_session, manifest)
            await db_session.commit()
            assert receipt["fixture_removed"] is True
    assert len(set(scopes)) == len(set(keys)) == 4
    assert model.await_count == 2  # One metered model turn per pass; replay does not call it again.
