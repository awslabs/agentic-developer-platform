"""Expiring provider checks use one durable ordinary control operation."""

from copy import deepcopy
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException
from l5_services.api.bindings import BindingStore
from l5_services.api.configuration import view
from l5_services.models.base import Base
from l5_services.models.binding import Binding
from l5_services.models.configuration import Configuration, ConfigurationVersion
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from src import l5_security_remediation_readiness as readiness
from src.auth import l5_owner_delegation


def refreshed(binding, selection, *, minutes=0):
    when = (datetime.now(UTC) - timedelta(minutes=minutes)).isoformat()
    binding.state, binding.gaps = "ready", []
    binding.readiness = [
        {
            "kind": "code_review_source_registration",
            "observed_at": when,
            "registration": {"service_role": "arn:aws:iam::000000000000:role/source", "bucket": "example-source"},
        },
        {"kind": "continuum_integration", "observed_at": when, "selection": selection},
    ]


@pytest.mark.parametrize("remaining", [7400, 7100])
async def test_continuation_caps_new_readiness_consent_without_extending_it(harness, monkeypatch, remaining):
    from src import l5_continuation_context as continuation

    h = harness
    fixed = datetime.now(UTC) + timedelta(seconds=remaining)
    monkeypatch.setattr(continuation, "deadline", lambda: fixed)
    if remaining <= h.version.settings["limits"]["deadline_seconds"]:
        with pytest.raises(HTTPException) as error:
            await readiness.ensure_ready(h.backend, "product", "project", h.plan, h.journal)
        assert error.value.detail["code"] == "remediation_consent_expired"
        h.consent.assert_not_awaited()
        h.backend.start_binding.assert_not_awaited()
    else:
        await readiness.ensure_ready(h.backend, "product", "project", h.plan, h.journal)
        assert h.consent.call_args.args[4].expires_at == fixed
        monkeypatch.setattr(continuation, "deadline", lambda: fixed + timedelta(hours=1))
        await readiness.ensure_ready(h.backend, "product", "project", h.plan, h.journal)
        h.consent.assert_awaited_once()
        h.backend.start_binding.assert_awaited_once()
    assert datetime.fromisoformat(h.workflow["readiness_delegation_input"]["expires_at"]) == fixed


@pytest.mark.parametrize("boundary", ["consent", "check"])
async def test_expired_continuation_cannot_start_readiness_effect(harness, monkeypatch, boundary):
    from src import l5_continuation_context as continuation

    h = harness
    expired = HTTPException(409, detail={"code": "remediation_continuation_expired"})
    fence = AsyncMock(side_effect=[expired] if boundary == "consent" else [None, expired])
    monkeypatch.setattr(continuation, "fence", fence)
    with pytest.raises(HTTPException) as error:
        await readiness.ensure_ready(h.backend, "product", "project", h.plan, h.journal)
    assert error.value.detail["code"] == "remediation_continuation_expired"
    assert h.consent.await_count == int(boundary == "check")
    h.backend.start_binding.assert_not_awaited()


@pytest.fixture
async def harness(monkeypatch):
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    async with async_sessionmaker(engine, expire_on_commit=False)() as db:
        source = {
            "tenant_id": "tenant",
            "project_id": "project",
            "record_id": "repo",
            "record_type": "repository_commit",
            "record_revision": "b" * 40,
            "source_connection_id": "git",
        }
        connection = {**source, "record_id": "aws", "source_connection_id": "aws", "record_type": "connection", "record_revision": "1"}
        settings = {
            "source_refs": [source],
            "connection_ref": connection,
            "enabled": True,
            "capabilities": ["vulnerability_remediation"],
            "visibility": "only_me",
            "region": "us-east-1",
            "continuum": {"integration": "selected"},
            "limits": {"deadline_seconds": 7200},
        }
        config = Configuration(
            tenant_id="tenant",
            configuration_id="config",
            product_id="product",
            project_id="project",
            service_id="security",
            relationship_revision="1",
            owner_id="owner",
            current_revision=2,
            handoff_state="linked",
        )
        version = ConfigurationVersion(
            tenant_id="tenant", configuration_id="config", revision=2, settings=settings, hash="a" * 64, inherited_fields=[], gaps=[], state="ready"
        )
        binding = Binding(
            tenant_id="tenant",
            binding_id="binding",
            configuration_id="config",
            product_id="product",
            project_id="project",
            service_id="security",
            scope=view(config, version)["scope"],
            revision=3,
            generation=2,
            state="ready",
            ownership="customer_linked",
            connection_ref=connection,
            connection_key="connection-key",
            native_key="space-key",
            native_resource_ref={**connection, "record_type": "security_space", "record_id": "space"},
            provider_identity={"account_id": "000000000000", "role_arn": "arn:aws:iam::000000000000:role/execution", "region": "us-east-1"},
            readiness=[],
            gaps=[],
        )
        refreshed(binding, settings["continuum"], minutes=20)
        db.add_all([config, version, binding])
        await db.commit()
        store = BindingStore(db, "tenant", "product", "project", "security")
        backend = SimpleNamespace(db=db, actor=SimpleNamespace(account_type="human", user_id="owner", org_id="tenant"))
        backend.current = AsyncMock(return_value=(config, version))
        original = SimpleNamespace(
            tenant_id="tenant",
            product_id="product",
            project_id="project",
            service_id="security",
            configuration_id="config",
            binding_id="binding",
            admission={
                "scope": {"owner_id": "owner"},
                "connection_ref": deepcopy(binding.connection_ref),
                "native_space_ref": deepcopy(binding.native_resource_ref),
                "provider_identity": deepcopy(binding.provider_identity),
                "continuum": deepcopy(settings["continuum"]),
            },
        )
        backend.get_run = AsyncMock(return_value=original)

        async def get_binding(*_):
            return await store.binding("binding")

        async def get_operation(*args):
            return await store.operation(args[-1])

        backend.get_binding = AsyncMock(side_effect=get_binding)
        backend.get_binding_operation = AsyncMock(side_effect=get_operation)
        workflow = {"configuration": {"revision": 2, "hash": version.hash}, "initial": {"desired_settings": deepcopy(settings)}}

        class Journal:
            async def read(self):
                return deepcopy(workflow)

            async def once(self, name, value):
                workflow.setdefault(name, deepcopy(value))
                return deepcopy(workflow[name])

        verified = {
            "configuration_id": "config",
            "configuration_revision": 2,
            "scope": binding.scope,
            "connection_ref": connection,
            **binding.provider_identity,
            "authorization": {"actor_id": "owner", "delegation_id": "grant", "delegation_revision": 1},
        }

        async def start(_, __, service, request, key, etag):
            assert service == "security"
            return await store.control(request, key, etag, verified)

        backend.start_binding = AsyncMock(side_effect=start)
        scope = {
            "binding_generation": 3,
            "configuration_hash": version.hash,
            "provider_account_id": "000000000000",
            "provider_role_arn": binding.provider_identity["role_arn"],
            "region": "us-east-1",
        }
        preview = AsyncMock(return_value={"scope": scope, "scope_digest": "c" * 64})

        async def authorize(_, product, project, service, body, key, etag):
            assert (product, project, service) == ("product", "project", "security")
            assert body.for_control is True and body.binding_id == "binding"
            assert body.scope_digest == "c" * 64 and etag == f'"{version.hash}"'
            assert datetime.now(UTC) + timedelta(hours=2) < body.expires_at < datetime.now(UTC) + timedelta(hours=3)
            return {"delegation_id": "grant", "expires_at": body.expires_at.isoformat()}

        consent = AsyncMock(side_effect=authorize)
        monkeypatch.setattr(l5_owner_delegation, "delegation_scope", preview)
        monkeypatch.setattr(l5_owner_delegation, "authorize", consent)
        yield SimpleNamespace(
            backend=backend,
            journal=Journal(),
            workflow=workflow,
            version=version,
            config=config,
            binding=binding,
            plan={"binding_id": "binding", "source_run_id": "original", "source_ref": source, "idempotency_key": "rescan-key"},
            preview=preview,
            consent=consent,
            store=store,
            start=start,
        )
    await engine.dispose()


async def advance(h):
    return await readiness.ensure_ready(h.backend, "product", "project", h.plan, h.journal)


async def test_fresh_native_readiness_starts_no_operation_or_consent(harness):
    h = harness
    refreshed(h.binding, h.version.settings["continuum"])
    await h.backend.db.commit()
    assert await advance(h) is True
    h.backend.start_binding.assert_not_awaited()
    h.consent.assert_not_awaited()
    assert "readiness_input" not in h.workflow


async def test_expired_check_is_queued_once_then_same_generation_grant_is_reused(harness):
    h = harness
    before = deepcopy(h.binding.readiness)
    pending = await advance(h)
    assert pending["state"] == "rescan_preparing"
    assert pending["rescan_readiness"]["binding_generation"] == 3
    assert pending["rescan_readiness"]["state"] == "accepted"
    assert h.binding.readiness == before  # only the ordinary worker can refresh evidence
    assert await advance(h) == pending
    h.consent.assert_awaited_once()
    h.backend.start_binding.assert_awaited_once()
    h.preview.assert_awaited_once_with(h.backend, "product", "project", "security", binding_id="binding", for_control=True)
    operation = await h.store.operation(pending["rescan_readiness"]["operation_id"])
    operation.state = "succeeded"
    refreshed(h.binding, h.version.settings["continuum"])
    await h.backend.db.commit()
    assert await advance(h) is True
    assert h.workflow["readiness_delegation"]["binding_generation"] == h.binding.generation == 3
    assert h.workflow["readiness_delegation"]["delegation_id"] == "grant"
    h.consent.assert_awaited_once()
    h.backend.start_binding.assert_awaited_once()


async def test_lost_start_response_recovers_retained_intent_without_another_check(harness):
    h = harness

    async def lost(*args):
        await h.start(*args)
        raise ConnectionError("response lost after durable acceptance")

    h.backend.start_binding.side_effect = lost
    with pytest.raises(ConnectionError):
        await advance(h)
    assert "readiness_operation" not in h.workflow
    recovered = await advance(h)
    assert recovered["rescan_readiness"]["state"] == "accepted"
    h.backend.start_binding.assert_awaited_once()
    h.consent.assert_awaited_once()


@pytest.mark.parametrize("state", ["failed", "blocked", "outcome_unknown", "cancelled"])
async def test_failed_or_uncertain_check_never_starts_a_second_generation(harness, state):
    h = harness
    pending = await advance(h)
    operation = await h.store.operation(pending["rescan_readiness"]["operation_id"])
    operation.state = state
    await h.backend.db.commit()
    for _ in range(2):
        with pytest.raises(HTTPException) as error:
            await advance(h)
        assert error.value.detail["code"] == "remediation_readiness_check_failed"
    h.backend.start_binding.assert_awaited_once()


async def test_completed_but_stale_readback_is_not_extended_or_rechecked(harness):
    h = harness
    pending = await advance(h)
    operation = await h.store.operation(pending["rescan_readiness"]["operation_id"])
    operation.state = "succeeded"
    h.binding.state = "ready"
    await h.backend.db.commit()
    with pytest.raises(HTTPException) as error:
        await advance(h)
    assert error.value.detail["code"] == "remediation_readiness_unverified"
    h.backend.start_binding.assert_awaited_once()


@pytest.mark.parametrize("change", ["provider", "space", "generation", "configuration", "continuum", "owner"])
async def test_pending_check_cannot_follow_different_scope(harness, change):
    h = harness
    await advance(h)
    if change == "provider":
        h.binding.provider_identity = {**h.binding.provider_identity, "role_arn": "arn:aws:iam::000000000000:role/other"}
    elif change == "space":
        h.binding.native_resource_ref = {**h.binding.native_resource_ref, "record_id": "other"}
    elif change == "generation":
        h.binding.generation += 1
    elif change == "configuration":
        h.version.hash = "b" * 64
    elif change == "continuum":
        h.version.settings = {**h.version.settings, "continuum": {"integration": "different"}}
    else:
        h.backend.actor.user_id = "other"
    await h.backend.db.commit()
    with pytest.raises(HTTPException) as error:
        await advance(h)
    assert error.value.detail["code"] == "remediation_readiness_scope_changed"
    h.backend.start_binding.assert_awaited_once()


async def test_different_provider_in_ordinary_consent_preview_is_rejected(harness):
    h = harness
    h.preview.return_value["scope"]["provider_account_id"] = "111111111111"
    with pytest.raises(HTTPException) as error:
        await advance(h)
    assert error.value.detail["code"] == "remediation_readiness_scope_changed"
    h.consent.assert_not_awaited()
    h.backend.start_binding.assert_not_awaited()


async def test_existing_ordinary_grant_is_never_replaced_to_refresh_readiness(harness):
    h = harness
    h.workflow["delegation"] = {"delegation_id": "already-admitted"}
    with pytest.raises(HTTPException) as error:
        await advance(h)
    assert error.value.detail["code"] == "remediation_readiness_authority_conflict"
    h.consent.assert_not_awaited()
    h.backend.start_binding.assert_not_awaited()


@pytest.mark.parametrize("change", ["role", "continuum"])
async def test_current_self_consistency_cannot_replace_original_admitted_selection(harness, change):
    h = harness
    if change == "role":
        replacement = "arn:aws:iam::000000000000:role/replacement"
        h.binding.provider_identity = {**h.binding.provider_identity, "role_arn": replacement}
        h.preview.return_value["scope"]["provider_role_arn"] = replacement
    else:
        h.version.settings = {**h.version.settings, "continuum": {"integration": "replacement"}}
        h.workflow["initial"]["desired_settings"]["continuum"] = h.version.settings["continuum"]
    refreshed(h.binding, h.version.settings["continuum"])
    await h.backend.db.commit()
    with pytest.raises(HTTPException) as error:
        await advance(h)
    assert error.value.detail["code"] == "remediation_readiness_scope_changed"
    h.consent.assert_not_awaited()
    h.backend.start_binding.assert_not_awaited()


async def test_check_pins_existing_expired_threat_model_on_multi_capability_configuration(harness):
    h = harness
    h.version.settings = {**h.version.settings, "capabilities": ["threat_model", "code_review", "vulnerability_remediation"]}
    model = {**h.binding.native_resource_ref, "record_type": "threat_model", "record_id": "model", "record_revision": "created-at"}
    h.binding.readiness = [
        *h.binding.readiness,
        {"kind": "threat_model", "native_model_ref": model, "observed_at": (datetime.now(UTC) - timedelta(hours=1)).isoformat()},
    ]
    await h.backend.db.commit()
    pending = await advance(h)
    assert pending["state"] == "rescan_preparing"
    assert h.backend.start_binding.await_args.args[3]["native_model_ref"] == model
