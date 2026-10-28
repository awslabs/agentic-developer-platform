"""Exercise binding operations through the HTTP handler and persisted state."""

import json
from datetime import UTC, datetime
from datetime import timedelta
from pathlib import Path

import pytest
from fastapi import FastAPI, HTTPException
from httpx import ASGITransport, AsyncClient
from jsonschema import Draft202012Validator
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from l5_services.api.bindings import BindingStore
from l5_services.adapters.security.binding import SecurityBindingAdapter
from l5_services.api.router import create_router
from l5_services.models import Binding, BindingOperation, Configuration, SetupIntent, SetupWork
from l5_services.models.base import Base
from l5_services.workers.execution import ExecutionService
from test_configuration import configuration_scenario as _configuration_scenario

gateway_configuration_scenario = _configuration_scenario


@pytest.fixture
async def uncertain_setup_scenario(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'uncertain.db'}")
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    async with sessions() as session:
        for tenant_id in ("tenant-one", "tenant-two"):
            for product_id in ("product-one", "product-two"):
                configuration_id = "config-one" if (tenant_id, product_id) == ("tenant-one", "product-one") else f"{tenant_id}-{product_id}"
                session.add(Configuration(tenant_id=tenant_id, configuration_id=configuration_id,
                                          product_id=product_id, project_id="project-one", service_id="security",
                                          relationship_revision="1", owner_id="owner-one" if tenant_id == "tenant-one" else "owner-two",
                                          current_revision=1, handoff_state="linked"))
        await session.commit()

    connection_ref = {"tenant_id": "tenant-one", "project_id": "project-one", "source_connection_id": "connection-one",
                      "record_type": "connection", "record_id": "connection-one", "record_revision": "1"}
    verified = {"configuration_id": "config-one", "configuration_revision": 1,
                "scope": {"tenant_id": "tenant-one", "product_id": "product-one", "project_id": "project-one",
                          "relationship_revision": "1", "owner_id": "owner-one", "visibility": "only_me"},
                "connection_ref": connection_ref, "account_id": "123456789012", "region": "us-east-1",
                "role_arn": "arn:aws:iam::123456789012:role/FictionalRole",
                "authorization": {"actor_id": "owner-one", "delegation_id": "delegation-one",
                                  "delegation_revision": 1, "authorized_at": "2026-10-26T00:00:00Z"}}
    identity = {"account_id": verified["account_id"], "region": verified["region"],
                "role_arn": verified["role_arn"], "verified_at": "2026-10-26T00:00:00Z"}
    profiles = {("tenant-one", "product-one"): verified}
    for tenant_id in ("tenant-one", "tenant-two"):
        for product_id in ("product-one", "product-two"):
            if (tenant_id, product_id) == ("tenant-one", "product-one"):
                continue
            profiles[(tenant_id, product_id)] = {
                **verified, "configuration_id": f"{tenant_id}-{product_id}",
                "scope": {**verified["scope"], "tenant_id": tenant_id, "product_id": product_id,
                          "owner_id": "owner-one" if tenant_id == "tenant-one" else "owner-two"},
                "connection_ref": {**connection_ref, "tenant_id": tenant_id,
                                   "source_connection_id": "connection-one" if tenant_id == "tenant-one" else "connection-two",
                                   "record_id": "connection-one" if tenant_id == "tenant-one" else "connection-two"},
                "account_id": verified["account_id"] if tenant_id == "tenant-one" else "210987654321",
                "role_arn": verified["role_arn"] if tenant_id == "tenant-one" else
                            "arn:aws:iam::210987654321:role/OtherRole",
                "authorization": {**verified["authorization"],
                                  "actor_id": "owner-one" if tenant_id == "tenant-one" else "owner-two",
                                  "delegation_id": "delegation-one" if tenant_id == "tenant-one" else "delegation-two"},
            }
    active_tenant = {"id": "tenant-one"}

    class NativeClient:
        def __init__(self):
            self.spaces = {}
            self.create_attempts = []
            self.read_attempts = []
            self.visible = True
            self.lost_response = True

        def create_agent_space(self, *, name, description, tags):
            self.create_attempts.append((name, description, tags))
            space_id = "as-first" if len(self.create_attempts) == 1 else f"as-{len(self.create_attempts)}"
            self.spaces[name] = {"agentSpaceId": space_id, "name": name, "description": description,
                                 "createdAt": datetime(2026, 10, 26, 0, 0, tzinfo=UTC)}
            if self.lost_response:
                raise TimeoutError("provider committed, response lost")
            return {"agentSpaceId": space_id}

        def list_agent_spaces(self, **parameters):
            self.read_attempts.append(("list", parameters))
            return {"agentSpaceSummaries": [
                {"name": name, "agentSpaceId": space["agentSpaceId"]}
                for name, space in self.spaces.items()]} if self.visible else {"agentSpaceSummaries": []}

        def batch_get_agent_spaces(self, *, agentSpaceIds):
            self.read_attempts.append(("batch", agentSpaceIds))
            matches = [space for space in self.spaces.values()
                       if self.visible and space["agentSpaceId"] in agentSpaceIds]
            return {"agentSpaces": matches, "notFound": [space_id for space_id in agentSpaceIds
                                                     if space_id not in {space["agentSpaceId"] for space in matches}]}

    natives = {tenant_id: NativeClient() for tenant_id in ("tenant-one", "tenant-two")}
    adapters = {"tenant-one": SecurityBindingAdapter(natives["tenant-one"], identity),
                "tenant-two": SecurityBindingAdapter(natives["tenant-two"], {
                    "account_id": profiles[("tenant-two", "product-one")]["account_id"],
                    "role_arn": profiles[("tenant-two", "product-one")]["role_arn"],
                    "region": verified["region"], "verified_at": identity["verified_at"]})}
    native = natives["tenant-one"]
    adapter = adapters["tenant-one"]
    revoked = set()

    class Backend:
        def __init__(self):
            self.session = None

        def store(self, product_id, project_id, service_id):
            if ((active_tenant["id"], product_id) not in profiles or project_id != "project-one"
                    or service_id != "security"):
                raise HTTPException(404, detail={"code": "not_found"})
            return BindingStore(self.session, active_tenant["id"], product_id, project_id, service_id)

        def authority(self, product_id, project_id, service_id):
            self.store(product_id, project_id, service_id)
            if (active_tenant["id"], product_id) in revoked:
                raise HTTPException(403, detail={"code": "delegation_denied"})
            return profiles[(active_tenant["id"], product_id)]

        async def start_binding(self, product_id, project_id, service_id, request, key, if_match=None):
            store = self.store(product_id, project_id, service_id)
            selected = self.authority(product_id, project_id, service_id)
            if request.get("action") in {"check", "update", "suspend", "resume", "unlink", "cleanup"}:
                return await store.control(request, key, if_match, selected)
            return await store.start(request, key, selected)

        async def reconcile_binding(self, product_id, project_id, service_id, operation_id, reason, key):
            return await self.store(product_id, project_id, service_id).request_reconcile(
                operation_id, reason, key, self.authority(product_id, project_id, service_id))

        async def get_binding_operation(self, product_id, project_id, service_id, operation_id):
            return await self.store(product_id, project_id, service_id).operation(operation_id)

        async def get_binding(self, product_id, project_id, service_id, binding_id):
            return await self.store(product_id, project_id, service_id).binding(binding_id)

        async def list_bindings(self, product_id, project_id, service_id):
            return await self.store(product_id, project_id, service_id).list_bindings()

    backend = Backend()
    app = FastAPI()
    app.include_router(create_router(lambda: backend))

    async def authorize(intent):
        assert intent.authorization["delegation_revision"] == 1
        selected = profiles[(intent.tenant_id, intent.product_id)]
        assert intent.scope == selected["scope"] and intent.configuration_id == selected["configuration_id"]
        if (intent.tenant_id, intent.product_id) in revoked:
            raise HTTPException(403, detail={"code": "delegation_denied"})
        return selected, adapters[intent.tenant_id]

    async with sessions() as session, AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        backend.session = session
        yield {"client": client, "native": native, "adapter": adapter, "natives": natives,
               "profiles": profiles, "active_tenant": active_tenant, "revoked": revoked, "sessions": sessions,
               "verified": verified, "authorize": authorize, "path":
               "/v1/products/product-one/projects/project-one/services/security"}
    await engine.dispose()


@pytest.mark.asyncio
async def test_uncertain_setup(uncertain_setup_scenario, monkeypatch):
    from l5_services.api import bindings as binding_api

    fixed_time = datetime(2026, 10, 26, tzinfo=UTC)

    class FrozenDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return fixed_time if tz is not None else fixed_time.replace(tzinfo=None)

    monkeypatch.setattr(binding_api, "datetime", FrozenDateTime)
    scenario = uncertain_setup_scenario
    client, path = scenario["client"], scenario["path"]
    body = {"action": "create", "configuration_revision": 1}
    headers = {"Idempotency-Key": "one_create_setup_000001"}
    started = await client.post(path + "/binding-operations", json=body, headers=headers)
    assert started.status_code == 202 and started.json()["state"] == "accepted"
    operation_id = started.json()["operation_id"]
    async with scenario["sessions"]() as reader:
        work = await reader.scalar(select(SetupWork).where(SetupWork.operation_id == operation_id))
        intent = await reader.get(SetupIntent, ("tenant-one", operation_id))
        assert work is not None and intent.request == body and intent.binding_generation == 1
        envelope = {"schema_version": "1.0", "work_id": work.work_id, "generation": work.generation}
    worker = ExecutionService(scenario["sessions"], None, None, None, None,
                              binding_authorize=scenario["authorize"], clock=lambda: fixed_time)
    assert await worker.execute(envelope)
    unknown = await client.get(path + "/binding-operations/" + operation_id)
    assert unknown.status_code == 200 and unknown.json()["state"] == "outcome_unknown"
    assert (await client.post(path + "/binding-operations", json=body, headers=headers)).json() == unknown.json()
    assert len(scenario["native"].create_attempts) == 1
    restarted = ExecutionService(scenario["sessions"], None, None, None, None,
                                 binding_authorize=scenario["authorize"],
                                 clock=lambda: fixed_time + timedelta(minutes=6))
    assert await restarted.execute(envelope)
    completed = await client.get(path + "/binding-operations/" + operation_id)
    assert completed.status_code == 200 and completed.json()["state"] == "succeeded"
    binding = await client.get(path + "/bindings/" + completed.json()["binding_id"])
    first_binding_id = binding.json()["binding_id"]
    assert binding.json()["ownership"] == "adp_created" and binding.json()["state"] == "blocked"
    assert binding.json()["native_resource_ref"]["record_id"] == "as-first"
    assert len(scenario["native"].create_attempts) == 1
    assert scenario["native"].read_attempts
    async with scenario["sessions"]() as reader:
        operation = await reader.get(BindingOperation, ("tenant-one", operation_id))
        owned = await reader.get(Binding, ("tenant-one", completed.json()["binding_id"]))
        assert operation.attempts == 1 and operation.reconcile_checks == 1
        assert operation.creation_receipt == owned.creation_receipt
        assert operation.creation_receipt["intent_hash"] == intent.intent_hash

    profiles = scenario["profiles"]
    native_clients = scenario["natives"]
    for tenant_id, product_id in (("tenant-one", "product-two"),
                                  ("tenant-two", "product-one"), ("tenant-two", "product-two")):
        scenario["active_tenant"]["id"] = tenant_id
        scoped_path = f"/v1/products/{product_id}/projects/project-one/services/security"
        selected = profiles[(tenant_id, product_id)]
        native = native_clients[tenant_id]
        before_creates = len(native.create_attempts)
        before_reads = len(native.read_attempts)
        assert (await client.get(scoped_path + "/bindings")).json()["items"] == []
        accepted = await client.post(scoped_path + "/binding-operations", json=body, headers=headers)
        assert accepted.status_code == 202 and accepted.json()["state"] == "accepted"
        operation_id = accepted.json()["operation_id"]
        async with scenario["sessions"]() as reader:
            persisted_intent = await reader.get(SetupIntent, (tenant_id, operation_id))
            work = await reader.scalar(select(SetupWork).where(
                SetupWork.tenant_id == tenant_id, SetupWork.operation_id == operation_id))
            assert persisted_intent.request == body and persisted_intent.scope == selected["scope"]
            assert persisted_intent.configuration_id == selected["configuration_id"]
            assert persisted_intent.authorization["delegation_id"] == selected["authorization"]["delegation_id"]
            assert persisted_intent.binding_generation == 1 and work.due_at == fixed_time.replace(tzinfo=None)
            envelope = {"schema_version": "1.0", "work_id": work.work_id, "generation": work.generation}
        assert await worker.execute(envelope)
        unknown = await client.get(scoped_path + "/binding-operations/" + operation_id)
        assert unknown.status_code == 200 and unknown.json()["state"] == "outcome_unknown"
        assert (await client.post(scoped_path + "/binding-operations", json=body,
                                  headers=headers)).json() == unknown.json()
        assert len(native.create_attempts) == before_creates + 1 and len(native.spaces) == before_creates + 1
        assert len(native.read_attempts) == before_reads
        async with scenario["sessions"]() as reader:
            assert (await reader.scalars(select(Binding).where(
                Binding.tenant_id == tenant_id, Binding.configuration_id == selected["configuration_id"]))).all() == []
        assert not await worker.execute(envelope)
        assert await restarted.execute(envelope)
        completed = await client.get(scoped_path + "/binding-operations/" + operation_id)
        assert completed.status_code == 200 and completed.json()["state"] == "succeeded"
        binding_id = completed.json()["binding_id"]
        own_space = native.spaces["adp-" + operation_id]
        readback = await client.get(scoped_path + "/bindings/" + binding_id)
        assert readback.json()["ownership"] == "adp_created"
        assert readback.json()["native_resource_ref"]["record_id"] == own_space["agentSpaceId"]
        assert readback.json()["state"] == "blocked" and readback.json()["gaps"] == ["source_readiness_unverified"]
        async with scenario["sessions"]() as reader:
            outcome = await reader.get(BindingOperation, (tenant_id, operation_id))
            binding = await reader.get(Binding, (tenant_id, binding_id))
            saved_work = await reader.get(SetupWork, (tenant_id, work.work_id))
            assert outcome.attempts == 1 and outcome.reconcile_checks == 1
            assert outcome.creation_receipt == binding.creation_receipt
            assert binding.creation_receipt["intent_hash"] == persisted_intent.intent_hash
            assert binding.configuration_id == selected["configuration_id"] and binding.scope == selected["scope"]
            assert binding.provider_identity["account_id"] == selected["account_id"]
            assert saved_work.completed_at is not None and saved_work.generation == 1
        assert len(native.create_attempts) == before_creates + 1 and len(native.read_attempts) > before_reads
        other_product = "product-two" if product_id == "product-one" else "product-one"
        wrong_product_path = f"/v1/products/{other_product}/projects/project-one/services/security"
        assert (await client.get(wrong_product_path + "/bindings/" + binding_id)).status_code == 404
        assert (await client.get(wrong_product_path + "/binding-operations/" + operation_id)).status_code == 404

    scenario["active_tenant"]["id"] = "tenant-two"
    assert (await client.get(path + "/bindings/" + first_binding_id)).status_code == 404
    assert (await client.get(path + "/binding-operations/" + started.json()["operation_id"])).status_code == 404
    assert len(native_clients["tenant-one"].create_attempts) == 2
    assert len(native_clients["tenant-two"].create_attempts) == 2
    async with scenario["sessions"]() as reader:
        assert len((await reader.scalars(select(Binding))).all()) == 4
        assert len((await reader.scalars(select(SetupIntent))).all()) == 4


@pytest.mark.asyncio
async def test_scope_and_cleanup(uncertain_setup_scenario, monkeypatch):
    from l5_services.api import bindings as binding_api

    fixed_time = datetime(2026, 10, 26, tzinfo=UTC)

    class FrozenDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return fixed_time if tz is not None else fixed_time.replace(tzinfo=None)

    monkeypatch.setattr(binding_api, "datetime", FrozenDateTime)
    scenario = uncertain_setup_scenario
    client, path, native = scenario["client"], scenario["path"], scenario["native"]
    native.lost_response = False
    worker = ExecutionService(scenario["sessions"], None, None, None, None,
                              binding_authorize=scenario["authorize"], clock=lambda: fixed_time)

    async def run(operation_id, *, tenant_id="tenant-one", scoped_path=path):
        async with scenario["sessions"]() as reader:
            work = await reader.scalar(select(SetupWork).where(
                SetupWork.tenant_id == tenant_id, SetupWork.operation_id == operation_id))
            envelope = {"schema_version": "1.0", "work_id": work.work_id, "generation": work.generation}
        assert await worker.execute(envelope)
        return (await client.get(scoped_path + "/binding-operations/" + operation_id)).json()

    created = await client.post(path + "/binding-operations", json={"action": "create", "configuration_revision": 1},
                                headers={"Idempotency-Key": "owned_fixture_0000000001"})
    owned = await run(created.json()["operation_id"])
    owned_id = owned["binding_id"]
    first_owned_id = owned_id
    assert owned["state"] == "succeeded"
    created_at = datetime(2026, 10, 26, 0, 0, tzinfo=UTC)
    native.spaces["foreign"] = {"agentSpaceId": "foreign-space", "name": "customer-owned",
                                "description": "not an ADP setup", "createdAt": created_at}
    reference = {**scenario["verified"]["connection_ref"], "record_type": "security_space",
                 "record_id": "foreign-space", "record_revision": created_at.isoformat()}
    linked = await client.post(path + "/binding-operations", json={"action": "link", "configuration_revision": 1,
                               "native_resource_ref": reference}, headers={"Idempotency-Key": "linked_fixture_000000001"})
    linked_id = (await run(linked.json()["operation_id"]))["binding_id"]
    assert linked_id != owned_id

    async def control(action, binding_id, key, *, scoped_path=path, **extra):
        current = await client.get(scoped_path + "/bindings/" + binding_id)
        body = {"action": action, "binding_id": binding_id, "configuration_revision": 1, **extra}
        return await client.post(scoped_path + "/binding-operations", json=body,
                                 headers={"Idempotency-Key": key, "If-Match": current.headers["ETag"]})

    for number, action in enumerate(("check", "update", "suspend", "resume", "unlink")):
        admitted = await control(action, linked_id, f"linked_control_{number}_00000001")
        assert admitted.status_code == 202, admitted.text
        assert (await run(admitted.json()["operation_id"]))["state"] == "succeeded"
        current = (await client.get(path + "/bindings/" + linked_id)).json()
        assert current["generation"] == number + 2
        if action == "suspend":
            assert current["state"] == "suspended"
        if action == "unlink":
            assert current["state"] == "unlinked" and "foreign" in native.spaces

    denied = await control("cleanup", linked_id, "linked_cleanup_000000001", owned_cleanup_confirmed=True)
    assert denied.status_code == 403 and "foreign" in native.spaces

    def unchanged_delete(*, agentSpaceId):
        assert agentSpaceId == "as-first"
        return {}

    native.delete_agent_space = unchanged_delete
    failed = await control("cleanup", owned_id, "owned_cleanup_fail_000001", owned_cleanup_confirmed=True)
    assert failed.status_code == 202
    assert (await run(failed.json()["operation_id"]))["state"] == "failed"
    async with scenario["sessions"]() as reader:
        work = await reader.scalar(select(SetupWork).where(SetupWork.operation_id == failed.json()["operation_id"]))
        intent = await reader.get(SetupIntent, ("tenant-one", failed.json()["operation_id"]))
        assert work.blocked_at is not None and work.last_error == "native_absence_unverified"
        assert intent.owned_resource_receipt["operation_id"] == created.json()["operation_id"]
    assert (await client.get(path + "/bindings/" + owned_id)).json()["state"] == "cleanup_failed"

    def remove_owned(*, agentSpaceId):
        assert agentSpaceId == "as-first"
        native.spaces.pop("adp-" + created.json()["operation_id"])
        return {}

    native.delete_agent_space = remove_owned
    scenario["adapter"].provider_identity = {**scenario["adapter"].provider_identity,
                                             "verified_at": "2026-10-26T01:00:00Z"}
    cleaned = await control("cleanup", owned_id, "owned_cleanup_retry_00001", owned_cleanup_confirmed=True)
    assert cleaned.status_code == 202
    assert (await run(cleaned.json()["operation_id"]))["state"] == "succeeded"
    assert "foreign" in native.spaces and (await client.get(path + "/bindings/" + owned_id)).json()["state"] == "cleaned"

    for tenant_id, product_id in (("tenant-one", "product-two"),
                                  ("tenant-two", "product-one"), ("tenant-two", "product-two")):
        scenario["active_tenant"]["id"] = tenant_id
        scoped_path = f"/v1/products/{product_id}/projects/project-one/services/security"
        selected = scenario["profiles"][(tenant_id, product_id)]
        native_client = scenario["natives"][tenant_id]
        native_client.lost_response = False
        customer_name = f"customer-{product_id}"
        customer_id = f"as-customer-{product_id}"
        native_client.spaces[customer_name] = {"agentSpaceId": customer_id, "name": customer_name,
                                               "description": "Customer-managed", "createdAt": fixed_time}
        customer_ref = {**selected["connection_ref"], "record_type": "security_space",
                        "record_id": customer_id, "record_revision": fixed_time.isoformat()}
        linked_operation = await client.post(scoped_path + "/binding-operations", json={
            "action": "link", "configuration_revision": 1, "native_resource_ref": customer_ref},
            headers={"Idempotency-Key": f"link_{tenant_id}_{product_id}_scope_01"})
        assert linked_operation.status_code == 202
        linked_id = (await run(linked_operation.json()["operation_id"], tenant_id=tenant_id,
                               scoped_path=scoped_path))["binding_id"]
        before_creates = len(native_client.create_attempts)
        owned_operation = await client.post(scoped_path + "/binding-operations", json={
            "action": "create", "configuration_revision": 1},
            headers={"Idempotency-Key": f"create_{tenant_id}_{product_id}_scope_01"})
        assert owned_operation.status_code == 202
        created_operation_id = owned_operation.json()["operation_id"]
        owned_id = (await run(created_operation_id, tenant_id=tenant_id, scoped_path=scoped_path))["binding_id"]
        space_name = "adp-" + created_operation_id
        native_space = native_client.spaces[space_name]
        assert len(native_client.create_attempts) == before_creates + 1
        assert linked_id != owned_id and native_space["name"] == space_name
        async with scenario["sessions"]() as reader:
            owned_binding = await reader.get(Binding, (tenant_id, owned_id))
            source_intent = await reader.get(SetupIntent, (tenant_id, created_operation_id))
            assert owned_binding.configuration_id == selected["configuration_id"]
            assert owned_binding.scope == source_intent.scope == selected["scope"]
            assert owned_binding.creation_receipt["intent_hash"] == source_intent.intent_hash
            assert owned_binding.native_resource_ref["record_id"] == native_space["agentSpaceId"]

        other_product = "product-two" if product_id == "product-one" else "product-one"
        wrong_path = f"/v1/products/{other_product}/projects/project-one/services/security"
        assert (await client.get(wrong_path + "/bindings/" + owned_id)).status_code == 404
        assert (await client.get(wrong_path + "/binding-operations/" + created_operation_id)).status_code == 404
        foreign_cleanup = await client.post(wrong_path + "/binding-operations", json={
            "action": "cleanup", "configuration_revision": 1, "binding_id": owned_id,
            "owned_cleanup_confirmed": True}, headers={"If-Match": '"1"',
                                                      "Idempotency-Key": f"foreign_{tenant_id}_{product_id}_cleanup_01"})
        assert foreign_cleanup.status_code == 404 and space_name in native_client.spaces
        linked_cleanup = await control("cleanup", linked_id, f"linked_{tenant_id}_{product_id}_denied_01",
                                       scoped_path=scoped_path, owned_cleanup_confirmed=True)
        assert linked_cleanup.status_code == 403 and customer_name in native_client.spaces

        if (tenant_id, product_id) == ("tenant-two", "product-one"):
            checking = await control("check", owned_id, "revoked_scope_check_00001", scoped_path=scoped_path)
            assert checking.status_code == 202
            async with scenario["sessions"]() as reader:
                revoked_work = await reader.scalar(select(SetupWork).where(
                    SetupWork.tenant_id == tenant_id,
                    SetupWork.operation_id == checking.json()["operation_id"]))
                revoked_envelope = {"schema_version": "1.0", "work_id": revoked_work.work_id,
                                    "generation": revoked_work.generation}
            reads_before = len(native_client.read_attempts)
            scenario["revoked"].add((tenant_id, product_id))
            assert (await control("unlink", linked_id, "revoked_scope_unlink_00001",
                                  scoped_path=scoped_path)).status_code == 403
            assert not await worker.execute(revoked_envelope)
            async with scenario["sessions"]() as reader:
                blocked = await reader.get(SetupWork, (tenant_id, revoked_work.work_id))
                outcome = await reader.get(BindingOperation, (tenant_id, checking.json()["operation_id"]))
                assert blocked.blocked_at is not None and blocked.last_error == "setup_authority_denied"
                assert outcome.state == "accepted" and outcome.attempts == 0
            assert len(native_client.read_attempts) == reads_before
            scenario["revoked"].remove((tenant_id, product_id))

        deletion_attempts = []
        inject_failure = (tenant_id, product_id) == ("tenant-two", "product-two")

        def delete_owned(*, agentSpaceId):
            deletion_attempts.append(agentSpaceId)
            assert agentSpaceId == native_space["agentSpaceId"]
            if not inject_failure or len(deletion_attempts) > 1:
                native_client.spaces.pop(space_name)
            return {"agentSpaceId": agentSpaceId}

        native_client.delete_agent_space = delete_owned
        cleanup = await control("cleanup", owned_id, f"cleanup_{tenant_id}_{product_id}_scope_01",
                                scoped_path=scoped_path, owned_cleanup_confirmed=True)
        assert cleanup.status_code == 202
        cleanup_result = await run(cleanup.json()["operation_id"], tenant_id=tenant_id, scoped_path=scoped_path)
        if inject_failure:
            assert cleanup_result["state"] == "failed" and cleanup_result["gaps"] == ["native_absence_unverified"]
            async with scenario["sessions"]() as reader:
                failed_work = await reader.scalar(select(SetupWork).where(
                    SetupWork.tenant_id == tenant_id, SetupWork.operation_id == cleanup.json()["operation_id"]))
                assert failed_work.blocked_at is not None and failed_work.last_error == "native_absence_unverified"
            assert space_name in native_client.spaces
            cleanup = await control("cleanup", owned_id, f"retry_{tenant_id}_{product_id}_cleanup_01",
                                    scoped_path=scoped_path, owned_cleanup_confirmed=True)
            assert cleanup.status_code == 202
            cleanup_result = await run(cleanup.json()["operation_id"], tenant_id=tenant_id,
                                       scoped_path=scoped_path)
        assert cleanup_result["state"] == "succeeded"
        assert deletion_attempts == [native_space["agentSpaceId"]] * (2 if inject_failure else 1)
        assert space_name not in native_client.spaces and native_client.spaces[customer_name]["agentSpaceId"] == customer_id
        final = await client.get(scoped_path + "/bindings/" + owned_id)
        assert final.json()["state"] == "cleaned"
        async with scenario["sessions"]() as reader:
            final_binding = await reader.get(Binding, (tenant_id, owned_id))
            final_operation = await reader.get(BindingOperation, (tenant_id, cleanup.json()["operation_id"]))
            final_work = await reader.scalar(select(SetupWork).where(
                SetupWork.tenant_id == tenant_id, SetupWork.operation_id == cleanup.json()["operation_id"]))
            final_intent = await reader.get(SetupIntent, (tenant_id, cleanup.json()["operation_id"]))
            assert final_operation.attempts == 1 and final_work.completed_at is not None
            assert final_intent.binding_generation == final_binding.generation
            assert final_intent.owned_resource_receipt == final_binding.creation_receipt
            assert final_binding.configuration_id == selected["configuration_id"]
        listing = await client.get(scoped_path + "/bindings")
        assert {item["binding_id"] for item in listing.json()["items"]} == {linked_id, owned_id}

    scenario["active_tenant"]["id"] = "tenant-two"
    assert (await client.get(path + "/bindings/" + first_owned_id)).status_code == 404
    assert (await client.get(path + "/binding-operations/" + created.json()["operation_id"])).status_code == 404
    assert "foreign" in scenario["natives"]["tenant-one"].spaces


@pytest.mark.parametrize("readback_issue", ("missing_not_found", "stale_list"))
@pytest.mark.asyncio
async def test_cleanup_requires_proof_and_confirmed_absence(uncertain_setup_scenario, readback_issue):
    scenario = uncertain_setup_scenario
    client, path, native = scenario["client"], scenario["path"], scenario["native"]
    native.lost_response = False
    worker = ExecutionService(scenario["sessions"], None, None, None, None,
                              binding_authorize=scenario["authorize"])

    async def finish(operation_id):
        async with scenario["sessions"]() as reader:
            work = await reader.scalar(select(SetupWork).where(SetupWork.operation_id == operation_id))
            envelope = {"schema_version": "1.0", "work_id": work.work_id, "generation": work.generation}
        assert await worker.execute(envelope)
        return (await client.get(path + "/binding-operations/" + operation_id)).json()

    created = await client.post(path + "/binding-operations", json={"action": "create", "configuration_revision": 1},
                                headers={"Idempotency-Key": "proof_fixture_create_0001"})
    assert created.status_code == 202
    owned_id = (await finish(created.json()["operation_id"]))["binding_id"]
    created_at = datetime(2026, 10, 26, 0, 0, tzinfo=UTC)
    native.spaces["customer"] = {"agentSpaceId": "as-customer", "name": "customer-space",
                                 "description": "Customer setup", "createdAt": created_at}
    reference = {**scenario["verified"]["connection_ref"], "record_type": "security_space",
                 "record_id": "as-customer", "record_revision": created_at.isoformat()}
    linked = await client.post(path + "/binding-operations", json={"action": "link", "configuration_revision": 1,
                               "native_resource_ref": reference}, headers={"Idempotency-Key": "proof_fixture_link_00001"})
    assert linked.status_code == 202
    linked_id = (await finish(linked.json()["operation_id"]))["binding_id"]
    assert linked_id != owned_id and len(native.create_attempts) == 1

    deletion_attempts = []

    def delete_space(*, agentSpaceId):
        deletion_attempts.append(agentSpaceId)
        native.spaces.pop("adp-" + created.json()["operation_id"])
        return {}

    native.delete_agent_space = delete_space

    async def request_cleanup(binding_id, key, *, confirmed=True, etag=True):
        binding = await client.get(path + "/bindings/" + binding_id)
        headers = {"Idempotency-Key": key}
        if etag:
            headers["If-Match"] = binding.headers["ETag"]
        body = {"action": "cleanup", "configuration_revision": 1, "binding_id": binding_id}
        if confirmed:
            body["owned_cleanup_confirmed"] = True
        return await client.post(path + "/binding-operations", json=body, headers=headers)

    assert (await request_cleanup(owned_id, "missing_confirmation_0001", confirmed=False)).status_code == 422
    assert (await request_cleanup(owned_id, "missing_etag_0000000001", etag=False)).status_code == 428
    assert (await request_cleanup(linked_id, "linked_not_owned_0000001")).status_code == 403
    assert "customer" in native.spaces and deletion_attempts == []

    async with scenario["sessions"]() as reader:
        owned = await reader.get(Binding, ("tenant-one", owned_id))
        receipt = owned.creation_receipt
        owned.creation_receipt = None
        await reader.commit()
    assert (await request_cleanup(owned_id, "missing_receipt_00000001")).status_code == 403
    async with scenario["sessions"]() as reader:
        owned = await reader.get(Binding, ("tenant-one", owned_id))
        owned.creation_receipt = {**receipt, "operation_id": "not-the-original-operation"}
        await reader.commit()
    assert (await request_cleanup(owned_id, "forged_receipt_00000001")).status_code == 403
    async with scenario["sessions"]() as reader:
        owned = await reader.get(Binding, ("tenant-one", owned_id))
        owned.creation_receipt = receipt
        await reader.commit()
    assert deletion_attempts == []

    original_batch_get = native.batch_get_agent_spaces

    def incomplete_readback(*, agentSpaceIds):
        response = original_batch_get(agentSpaceIds=agentSpaceIds)
        if readback_issue == "missing_not_found" and agentSpaceIds == ["as-first"] and deletion_attempts:
            response["notFound"] = []
        return response

    native.batch_get_agent_spaces = incomplete_readback
    original_list = native.list_agent_spaces

    def stale_list(**parameters):
        if readback_issue == "stale_list" and deletion_attempts:
            return {"agentSpaceSummaries": [{"agentSpaceId": "as-first",
                                              "name": "adp-" + created.json()["operation_id"]}]}
        return original_list(**parameters)

    native.list_agent_spaces = stale_list
    requested = await request_cleanup(owned_id, "absence_unknown_00000001")
    assert requested.status_code == 202
    operation_id = requested.json()["operation_id"]
    failed = await finish(operation_id)
    assert failed["state"] == "failed" and failed["gaps"] == ["native_absence_unverified"]
    assert deletion_attempts == ["as-first"] and "customer" in native.spaces
    assert "adp-" + created.json()["operation_id"] not in native.spaces
    async with scenario["sessions"]() as reader:
        work = await reader.scalar(select(SetupWork).where(SetupWork.operation_id == operation_id))
        intent = await reader.get(SetupIntent, ("tenant-one", operation_id))
        operation = await reader.get(BindingOperation, ("tenant-one", operation_id))
        binding = await reader.get(Binding, ("tenant-one", owned_id))
        assert work.blocked_at is not None and work.last_error == "native_absence_unverified"
        assert operation.attempts == 1 and intent.owned_resource_receipt == receipt
        assert binding.state == "cleanup_failed" and binding.generation == 2
    replay = await client.post(path + "/binding-operations", json={"action": "cleanup", "configuration_revision": 1,
                                "binding_id": owned_id, "owned_cleanup_confirmed": True},
                               headers={"Idempotency-Key": "absence_unknown_00000001", "If-Match": '"1"'})
    assert replay.status_code == 202 and replay.json() == failed and deletion_attempts == ["as-first"]
    assert (await client.get(path + "/bindings/" + linked_id)).json()["state"] == "blocked"


@pytest.mark.asyncio
async def test_uncertain_create_never_retries(uncertain_setup_scenario):
    scenario = uncertain_setup_scenario
    scenario["native"].visible = False
    client, path = scenario["client"], scenario["path"]
    body = {"action": "create", "configuration_revision": 1}
    headers = {"Idempotency-Key": "uncertain_create_000001"}
    started = await client.post(path + "/binding-operations", json=body, headers=headers)
    operation_id = started.json()["operation_id"]
    async with scenario["sessions"]() as reader:
        work = await reader.scalar(select(SetupWork).where(SetupWork.operation_id == operation_id))
        envelope = {"schema_version": "1.0", "work_id": work.work_id, "generation": 1}
    worker = ExecutionService(scenario["sessions"], None, None, None, None,
                              binding_authorize=scenario["authorize"])
    assert await worker.execute(envelope)
    restarted = ExecutionService(scenario["sessions"], None, None, None, None,
                                 binding_authorize=scenario["authorize"],
                                 clock=lambda: datetime.now(UTC) + timedelta(minutes=6))
    assert await restarted.execute(envelope)
    unknown = await client.get(path + "/binding-operations/" + operation_id)
    assert unknown.json()["state"] == "outcome_unknown" and "binding_id" not in unknown.json()
    assert (await client.post(path + "/binding-operations", json=body, headers=headers)).json() == unknown.json()
    assert len(scenario["native"].create_attempts) == 1
    scenario["native"].visible = True
    for space in scenario["native"].spaces.values():
        space["description"] = "not the original creation receipt"
    async with scenario["sessions"]() as reader:
        await reader.execute(update(SetupWork).where(SetupWork.operation_id == operation_id).values(
            lease_until=datetime.now(UTC) - timedelta(seconds=1)))
        await reader.commit()
    reconcile_path = path + "/binding-operations/" + operation_id + "/reconcile"
    reconciling = await client.post(reconcile_path, json={"reason": "Check original setup"},
                                    headers={"Idempotency-Key": "explicit_reconcile_000001"})
    assert reconciling.status_code == 202 and reconciling.json()["state"] == "waiting"
    replay = await client.post(reconcile_path, json={"reason": "Check original setup"},
                               headers={"Idempotency-Key": "explicit_reconcile_000001"})
    assert replay.status_code == 202 and replay.json() == reconciling.json()
    async with scenario["sessions"]() as reader:
        next_work = await reader.scalar(select(SetupWork).where(
            SetupWork.operation_id == operation_id, SetupWork.generation == 2))
        assert next_work is not None
    assert await worker.execute({"schema_version": "1.0", "work_id": next_work.work_id, "generation": 2})
    async with scenario["sessions"]() as reader:
        operation = await reader.get(BindingOperation, ("tenant-one", operation_id))
        assert operation.attempts == 1 and operation.reconcile_checks == 2
        assert (await reader.scalars(select(Binding))).all() == []


@pytest.mark.asyncio
async def test_create_readback_loss_retains_native_candidate(uncertain_setup_scenario):
    scenario = uncertain_setup_scenario
    scenario["native"].lost_response = False
    scenario["native"].visible = False
    client, path = scenario["client"], scenario["path"]
    started = await client.post(path + "/binding-operations", json={
        "action": "create", "configuration_revision": 1},
        headers={"Idempotency-Key": "readback_lost_create_00001"})
    assert started.status_code == 202
    async with scenario["sessions"]() as reader:
        work = await reader.scalar(select(SetupWork).where(
            SetupWork.operation_id == started.json()["operation_id"]))
        envelope = {"schema_version": "1.0", "work_id": work.work_id, "generation": 1}
    worker = ExecutionService(scenario["sessions"], None, None, None, None,
                              binding_authorize=scenario["authorize"])
    assert await worker.execute(envelope)
    async with scenario["sessions"]() as reader:
        operation = await reader.get(BindingOperation, ("tenant-one", started.json()["operation_id"]))
        assert operation.state == "outcome_unknown" and operation.native_candidate_id == "as-first"
    scenario["native"].visible = True
    restarted = ExecutionService(scenario["sessions"], None, None, None, None,
                                 binding_authorize=scenario["authorize"],
                                 clock=lambda: datetime.now(UTC) + timedelta(minutes=6))
    assert await restarted.execute(envelope)
    assert (await client.get(path + "/binding-operations/" + started.json()["operation_id"])).json()["state"] == "succeeded"
    assert len(scenario["native"].create_attempts) == 1
    assert scenario["native"].read_attempts[0][0] == "batch"


@pytest.mark.asyncio
async def test_ambiguous_native_match_never_retries(uncertain_setup_scenario):
    scenario = uncertain_setup_scenario
    client, path = scenario["client"], scenario["path"]
    body = {"action": "create", "configuration_revision": 1}
    headers = {"Idempotency-Key": "ambiguous_native_00000001"}
    started = await client.post(path + "/binding-operations", json=body, headers=headers)
    assert started.status_code == 202
    async with scenario["sessions"]() as reader:
        work = await reader.scalar(select(SetupWork).where(
            SetupWork.operation_id == started.json()["operation_id"]))
        envelope = {"schema_version": "1.0", "work_id": work.work_id, "generation": 1}
    worker = ExecutionService(scenario["sessions"], None, None, None, None,
                              binding_authorize=scenario["authorize"])
    assert await worker.execute(envelope)

    def ambiguous_list(**parameters):
        space = next(iter(scenario["native"].spaces.values()))
        return {"agentSpaceSummaries": [
            {"name": space["name"], "agentSpaceId": space["agentSpaceId"]},
            {"name": space["name"], "agentSpaceId": "as-another"},
        ]}

    scenario["native"].list_agent_spaces = ambiguous_list
    restarted = ExecutionService(scenario["sessions"], None, None, None, None,
                                 binding_authorize=scenario["authorize"],
                                 clock=lambda: datetime.now(UTC) + timedelta(minutes=6))
    assert await restarted.execute(envelope)
    unknown = await client.get(path + "/binding-operations/" + started.json()["operation_id"])
    assert unknown.json()["state"] == "outcome_unknown"
    assert len(scenario["native"].create_attempts) == 1
    async with scenario["sessions"]() as reader:
        assert (await reader.scalars(select(Binding))).all() == []


@pytest.mark.asyncio
async def test_link_and_replay(tmp_path, monkeypatch):
    from l5_services.api import bindings as binding_api

    fixed_time = datetime(2026, 1, 1, tzinfo=UTC)

    class FrozenDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return fixed_time if tz is not None else fixed_time.replace(tzinfo=None)

    monkeypatch.setattr(binding_api, "datetime", FrozenDateTime)
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'bindings.db'}")
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    async with sessions() as session:
        for tenant_id in ("tenant-one", "tenant-two"):
            for product_id in ("product-one", "product-two"):
                configuration_id = "config-one" if (tenant_id, product_id) == ("tenant-one", "product-one") else f"{tenant_id}-{product_id}"
                session.add(Configuration(tenant_id=tenant_id, configuration_id=configuration_id,
                                          product_id=product_id, project_id="project-one", service_id="security",
                                          relationship_revision="1", owner_id="owner-one" if tenant_id == "tenant-one" else "owner-two",
                                          current_revision=1, handoff_state="linked"))
        await session.commit()

    connection_ref = {"tenant_id": "tenant-one", "project_id": "project-one",
                      "source_connection_id": "connection-one", "record_type": "connection",
                      "record_id": "connection-one", "record_revision": "1"}
    verified = {"configuration_id": "config-one", "configuration_revision": 1,
                "scope": {"tenant_id": "tenant-one", "product_id": "product-one", "project_id": "project-one",
                          "relationship_revision": "1", "owner_id": "owner-one", "visibility": "only_me"},
                "connection_ref": connection_ref, "account_id": "123456789012", "region": "us-east-1",
                "role_arn": "arn:aws:iam::123456789012:role/example",
                "authorization": {"actor_id": "owner-one", "delegation_id": "delegation-one",
                                  "delegation_revision": 1, "authorized_at": datetime(2026, 1, 1, tzinfo=UTC).isoformat()}}
    profiles = {("tenant-one", "product-one"): verified}
    for tenant_id in ("tenant-one", "tenant-two"):
        for product_id in ("product-one", "product-two"):
            if (tenant_id, product_id) == ("tenant-one", "product-one"):
                continue
            profiles[(tenant_id, product_id)] = {
                **verified, "configuration_id": f"{tenant_id}-{product_id}",
                "scope": {**verified["scope"], "tenant_id": tenant_id, "product_id": product_id,
                          "owner_id": "owner-one" if tenant_id == "tenant-one" else "owner-two"},
                "connection_ref": {**connection_ref, "tenant_id": tenant_id,
                                   "source_connection_id": "connection-one" if tenant_id == "tenant-one" else "connection-two",
                                   "record_id": "connection-one" if tenant_id == "tenant-one" else "connection-two"},
                "account_id": verified["account_id"] if tenant_id == "tenant-one" else "210987654321",
                "role_arn": verified["role_arn"] if tenant_id == "tenant-one" else
                            "arn:aws:iam::210987654321:role/other-example",
                "authorization": {**verified["authorization"],
                                  "actor_id": "owner-one" if tenant_id == "tenant-one" else "owner-two",
                                  "delegation_id": "delegation-one" if tenant_id == "tenant-one" else "delegation-two"},
            }
    active_tenant = {"id": "tenant-one"}

    class Provider:
        def __init__(self):
            self.reads = []
            self.creates = []
            self.spaces = {}
            self.read_fault = ("tenant-one", "product-two", "space-one")

        async def read(self, reference, authority):
            self.reads.append((reference, authority["scope"]))
            if self.read_fault == (reference["tenant_id"], authority["scope"]["product_id"],
                                   reference["record_id"]):
                self.read_fault = None
                raise TimeoutError("native read response lost")
            native = self.spaces.get((reference["tenant_id"], reference["source_connection_id"],
                                      reference["record_id"]))
            if native is None or native["provider_identity"]["account_id"] != authority["account_id"]:
                raise ValueError("native_scope_mismatch")
            return native

    provider = Provider()
    for (tenant_id, _product_id), profile in profiles.items():
        for space in ("space-one", "space-two"):
            native_ref = {**profile["connection_ref"], "record_type": "security_space",
                          "record_id": space, "record_revision": "1"}
            provider.spaces[(tenant_id, native_ref["source_connection_id"], space)] = {
                "native_resource_ref": native_ref,
                "provider_identity": {"account_id": profile["account_id"], "region": profile["region"],
                                      "role_arn": profile["role_arn"],
                                      "verified_at": datetime(2026, 1, 1, tzinfo=UTC).isoformat()},
                "state": "blocked", "gaps": ["source_unavailable"], "readiness": []}

    class Backend:
        def __init__(self):
            self.session = None

        def store(self, product_id, project_id, service_id):
            if ((active_tenant["id"], product_id) not in profiles or project_id != "project-one"
                    or service_id != "security"):
                raise HTTPException(404, detail={"code": "not_found"})
            return BindingStore(self.session, active_tenant["id"], product_id, project_id, service_id)

        def authority(self, product_id, project_id, service_id):
            self.store(product_id, project_id, service_id)
            return profiles[(active_tenant["id"], product_id)]

        async def start_binding(self, product_id, project_id, service_id, request, key, if_match=None):
            store = self.store(product_id, project_id, service_id)
            selected = self.authority(product_id, project_id, service_id)
            if request.get("action") in {"check", "update", "suspend", "resume", "unlink", "cleanup"}:
                return await store.control(request, key, if_match, selected)
            return await store.start(request, key, selected)

        async def list_bindings(self, product_id, project_id, service_id):
            return await self.store(product_id, project_id, service_id).list_bindings()

        async def get_binding(self, product_id, project_id, service_id, binding_id):
            return await self.store(product_id, project_id, service_id).binding(binding_id)

        async def get_binding_operation(self, product_id, project_id, service_id, operation_id):
            return await self.store(product_id, project_id, service_id).operation(operation_id)

    backend = Backend()
    app = FastAPI()
    app.include_router(create_router(lambda: backend))
    path = "/v1/products/product-one/projects/project-one/services/security"

    async def authorize(intent):
        selected = profiles[(intent.tenant_id, intent.product_id)]
        assert intent.scope == selected["scope"] and intent.request["action"] == "link"
        assert intent.request["native_resource_ref"]["tenant_id"] == intent.tenant_id
        return selected, provider

    worker = ExecutionService(sessions, None, None, None, None,
                              binding_authorize=authorize, clock=lambda: fixed_time)

    async with sessions() as session, AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        backend.session = session
        for space in ("space-one", "space-two"):
            reference = {"tenant_id": "tenant-one", "project_id": "project-one",
                         "source_connection_id": "connection-one", "record_type": "security_space",
                         "record_id": space, "record_revision": "1"}
            body = {"action": "link", "configuration_revision": 1, "native_resource_ref": reference}
            headers = {"Idempotency-Key": f"link_{space}_0000000001"}
            before_reads = len(provider.reads)
            original = await client.post(path + "/binding-operations", json=body, headers=headers)
            assert original.status_code == 202, original.text
            assert original.json()["state"] == "accepted" and len(provider.reads) == before_reads
            replay = await client.post(path + "/binding-operations", json=body, headers=headers)
            assert replay.status_code == 202 and replay.json() == original.json()
            work = await session.scalar(select(SetupWork).where(
                SetupWork.operation_id == original.json()["operation_id"]))
            assert await worker.execute({"schema_version": "1.0", "work_id": work.work_id,
                                         "generation": work.generation})
            session.expire_all()
            completed = await client.get(path + "/binding-operations/" + original.json()["operation_id"])
            assert completed.status_code == 200 and completed.json()["state"] == "succeeded"
            original = completed
            binding = await client.get(path + "/bindings/" + original.json()["binding_id"])
            assert binding.status_code == 200
            assert binding.json()["native_resource_ref"] == reference
            assert binding.json()["state"] == "blocked" and binding.json()["gaps"] == ["source_unavailable"]
            assert binding.json()["ownership"] == "customer_linked"
        listed = await client.get(path + "/bindings")
        assert listed.status_code == 200 and len(listed.json()["items"]) == 2
        assert listed.headers["ETag"]
        assert len(provider.reads) == 2 and provider.creates == []
        intents = (await session.scalars(select(SetupIntent))).all()
        bindings = (await session.scalars(select(Binding))).all()
        operations = (await session.scalars(select(BindingOperation))).all()
        work = (await session.scalars(select(SetupWork))).all()
        assert len(intents) == len(bindings) == len(operations) == 2
        assert len(work) == 2 and all(item.completed_at is not None for item in work)
        assert {intent.request["native_resource_ref"]["record_id"] for intent in intents} == {"space-one", "space-two"}
        assert all(intent.binding_generation == 1 and intent.authorization["delegation_revision"] == 1 for intent in intents)
        assert all(binding.revision == binding.generation == 1 for binding in bindings)
        assert all(operation.attempts == 1 for operation in operations)
        replay = await client.post(path + "/binding-operations", json={
            "action": "link", "configuration_revision": 1,
            "native_resource_ref": {"tenant_id": "tenant-one", "project_id": "project-one",
                                    "source_connection_id": "connection-one", "record_type": "security_space",
                                    "record_id": "space-one", "record_revision": "2"}},
            headers={"Idempotency-Key": "link_space-one_0000000001"})
        assert replay.status_code == 409
        assert len(provider.reads) == 2
        foreign = await client.post(path + "/binding-operations", json={
            "action": "link", "configuration_revision": 1,
            "native_resource_ref": {"tenant_id": "tenant-other", "project_id": "project-one",
                                    "source_connection_id": "connection-one", "record_type": "security_space",
                                    "record_id": "space-one", "record_revision": "1"}},
            headers={"Idempotency-Key": "link_foreign_space_00000001"})
        assert foreign.status_code == 404 and len(provider.reads) == 2
        await session.execute(update(SetupIntent).where(
            SetupIntent.operation_id == intents[0].operation_id).values(request={"action": "create"}))
        await session.commit()
        changed = await client.get(path + "/binding-operations/" + intents[0].operation_id)
        assert changed.status_code == 409 and changed.json()["detail"]["code"] == "setup_intent_changed"

        isolated_bindings = {}
        for tenant_id, product_id in (("tenant-one", "product-two"),
                                      ("tenant-two", "product-one"), ("tenant-two", "product-two")):
            active_tenant["id"] = tenant_id
            selected = profiles[(tenant_id, product_id)]
            scoped_path = f"/v1/products/{product_id}/projects/project-one/services/security"
            empty = await client.get(scoped_path + "/bindings")
            assert empty.status_code == 200 and empty.json()["items"] == []
            for space in ("space-one", "space-two"):
                native = provider.spaces[(tenant_id, selected["connection_ref"]["source_connection_id"], space)]
                request = {"action": "link", "configuration_revision": 1,
                           "native_resource_ref": native["native_resource_ref"]}
                headers = {"Idempotency-Key": f"link_{space}_0000000001"}
                reads_before = len(provider.reads)
                admitted = await client.post(scoped_path + "/binding-operations", json=request, headers=headers)
                assert admitted.status_code == 202 and admitted.json()["state"] == "accepted", admitted.text
                assert (await client.post(scoped_path + "/binding-operations", json=request,
                                          headers=headers)).json() == admitted.json()
                assert len(provider.reads) == reads_before
                operation_id = admitted.json()["operation_id"]
                async with sessions() as reader:
                    pending = await reader.get(SetupIntent, (tenant_id, operation_id))
                    work = await reader.scalar(select(SetupWork).where(
                        SetupWork.tenant_id == tenant_id, SetupWork.operation_id == operation_id))
                    assert pending.request == request and pending.binding_generation == 1
                    assert pending.authorization["delegation_id"] == selected["authorization"]["delegation_id"]
                    assert work.due_at == fixed_time.replace(tzinfo=None)
                    envelope = {"schema_version": "1.0", "work_id": work.work_id,
                                "generation": work.generation}
                assert await worker.execute(envelope)
                faulted = (tenant_id, product_id, space) == ("tenant-one", "product-two", "space-one")
                if faulted:
                    waiting = await client.get(scoped_path + "/binding-operations/" + operation_id)
                    assert waiting.json()["state"] == "waiting"
                    assert waiting.json()["gaps"] == ["native_readback_unavailable"]
                    async with sessions() as reader:
                        assert (await reader.scalars(select(Binding).where(
                            Binding.tenant_id == tenant_id, Binding.configuration_id == selected["configuration_id"]))).all() == []
                    assert not await worker.execute(envelope)
                    restarted = ExecutionService(sessions, None, None, None, None,
                                                 binding_authorize=authorize,
                                                 clock=lambda: fixed_time + timedelta(minutes=6))
                    assert await restarted.execute(envelope)
                completed = await client.get(scoped_path + "/binding-operations/" + operation_id)
                assert completed.status_code == 200 and completed.json()["state"] == "succeeded"
                assert completed.json()["gaps"] == []
                binding_id = completed.json()["binding_id"]
                isolated_bindings[(tenant_id, product_id, space)] = binding_id
                scoped_binding = await client.get(scoped_path + "/bindings/" + binding_id)
                assert scoped_binding.json()["native_resource_ref"] == native["native_resource_ref"]
                assert scoped_binding.json()["gaps"] == native["gaps"] and scoped_binding.json()["readiness"] == []
                async with sessions() as reader:
                    persisted = await reader.get(Binding, (tenant_id, binding_id))
                    outcome = await reader.get(BindingOperation, (tenant_id, operation_id))
                    saved_work = await reader.get(SetupWork, (tenant_id, work.work_id))
                    assert persisted.configuration_id == selected["configuration_id"]
                    assert persisted.provider_identity == native["provider_identity"]
                    assert persisted.scope == selected["scope"] and persisted.generation == 1
                    assert persisted.ownership == "customer_linked" and persisted.creation_receipt is None
                    assert outcome.attempts == (2 if faulted else 1) and saved_work.completed_at is not None
                assert len(provider.reads) == reads_before + (2 if faulted else 1)
                assert provider.reads[-1] == (native["native_resource_ref"], selected["scope"])
            listing = await client.get(scoped_path + "/bindings")
            assert {item["binding_id"] for item in listing.json()["items"]} == {
                isolated_bindings[(tenant_id, product_id, space)] for space in ("space-one", "space-two")}

        active_tenant["id"] = "tenant-one"
        wrong_product = await client.get(path + "/bindings/" + isolated_bindings[("tenant-one", "product-two", "space-one")])
        assert wrong_product.status_code == 404
        active_tenant["id"] = "tenant-two"
        assert (await client.get(path + "/bindings/" + bindings[0].binding_id)).status_code == 404
        assert (await client.get(path + "/binding-operations/" + operations[1].operation_id)).status_code == 404
        cross_tenant = await client.post(path + "/binding-operations", json={
            "action": "link", "configuration_revision": 1,
            "native_resource_ref": provider.spaces[("tenant-one", "connection-one", "space-one")]["native_resource_ref"]},
            headers={"Idempotency-Key": "foreign_tenant_link_00001"})
        assert cross_tenant.status_code == 404 and len(provider.reads) == 9
        assert len((await session.scalars(select(BindingOperation))).all()) == 8
        assert provider.creates == []
    await engine.dispose()


@pytest.mark.asyncio
async def test_gateway_binding_dispatch(gateway_configuration_scenario, app, monkeypatch, request):
    from datetime import timedelta

    from l5_services.dispatcher import repair_owed_work
    from l5_services.models.configuration import ConfigurationVersion
    from src import l5_integration
    from src.auth.aws_connection_authority import connection_binding
    from src.products.models import ProductProjectBinding
    from src.shared.models.vault import CredentialServiceDelegation, UserCredential

    scenario = gateway_configuration_scenario
    actor = scenario["actors"][0]
    product = await scenario["prepare"](actor, "binding-dispatch", "internal", ["code_review"])
    scenario["switch"](actor)
    delivered = []
    fault = {"send": True}

    async def publish(envelope, delay):
        if fault["send"]:
            raise ConnectionError("queue unavailable")
        delivered.append((envelope, delay))

    async with scenario["sessions"]() as session:
        credential = UserCredential(
            org_id=actor.org_id, user_id=actor.user_id, agent_consent=True,
            service="aws", credential_type="aws_role", label="binding-test",
            secret_arn="fictional-secret", aws_external_id="fictional-external",
            aws_verified_at=datetime.now(UTC), aws_verification_attempt="verification-one",
            aws_verified_version_id="version-one",
            scopes={"account_id": "123456789012",
                    "role_arn": "arn:aws:iam::123456789012:role/FictionalRole",
                    "source": "imported_role", "status": "verified"},
        )
        session.add(credential)
        await session.flush()
        credential.aws_verified_binding = connection_binding(credential)
        reference = {"tenant_id": actor.org_id, "project_id": product["project_id"],
                     "source_connection_id": credential.id, "record_type": "connection",
                     "record_id": credential.id, "record_revision": "version-one"}
        relation = await session.scalar(select(ProductProjectBinding).where(
            ProductProjectBinding.product_id == product["product_id"],
            ProductProjectBinding.project_id == product["project_id"]))
        session.add(Configuration(tenant_id=actor.org_id, configuration_id="config-binding-test",
                                  product_id=product["product_id"], project_id=product["project_id"],
                                  service_id="security", relationship_revision=str(relation.relationship_revision),
                                  owner_id=actor.user_id, current_revision=1, handoff_state="linked"))
        session.add(ConfigurationVersion(tenant_id=actor.org_id, configuration_id="config-binding-test",
                                         revision=1, settings={"visibility": "only_me", "source_refs": [],
                                                               "connection_ref": reference, "region": "us-east-1"},
                                         inherited_fields=[], gaps=[], state="disabled", hash="f" * 64))
        grant = CredentialServiceDelegation(tenant_id=actor.org_id, credential_id=credential.id,
                                            service_id="l5-worker", product_id=product["product_id"],
                                            project_id=product["project_id"], created_by=actor.user_id,
                                            operations=["product:read", "credential:session"],
                                            sources=[{**reference, "record_type": "credential"}],
                                            capabilities=[], visibility="restricted",
                                            expires_at=datetime.now(UTC) + timedelta(hours=1))
        session.add(grant)
        await session.commit()
        scenario["permissions"][(actor.org_id, product["project_id"])].add((credential.id, credential.id))

        async def selected_connections(db, current_actor):
            return [({"connection_ref": {"kind": "credential", "id": credential.id},
                      "record_ref": reference}, None)]

        monkeypatch.setattr(l5_integration, "authorized_connections", selected_connections)
        gateway = l5_integration.GatewayConfigurationBackend(session, actor, publish=publish)
        app.dependency_overrides[l5_integration.backend] = lambda: gateway
        path = product["path"].removesuffix("/configuration")
        body = {"action": "link", "configuration_revision": 1,
                "native_resource_ref": {**reference, "record_type": "security_space",
                                        "record_id": "space-one"}}
        try:
            route = next(route for route in app.routes if route.path.endswith("/services/{service_id}/binding-operations"))
            assert any(dependency.call is l5_integration.backend for dependency in route.dependant.dependencies)
            assert (await gateway.current(product["product_id"], product["project_id"], "security"))[0].configuration_id == "config-binding-test"
            response = await scenario["client"].post(path + "/binding-operations", json=body,
                headers={"Idempotency-Key": "gateway_link_test_00000001"})
            assert response.status_code == 202, response.text
            assert response.json()["state"] == "accepted" and delivered == []
            async with scenario["sessions"]() as reader:
                work = await reader.scalar(select(SetupWork).where(
                    SetupWork.operation_id == response.json()["operation_id"]))
                assert work is not None and work.attempts == 1 and work.last_error == "publication_failed", (
                    work.attempts, work.last_error, work.dispatch_owner, work.due_at)
                intent = await reader.get(SetupIntent, (actor.org_id, response.json()["operation_id"]))
                assert intent.request == body and intent.authorization["delegation_id"] == grant.id
            fault["send"] = False
            assert await repair_owed_work(scenario["sessions"], publish, work_model=SetupWork) == 1
            assert delivered == [({"schema_version": "1.0", "work_id": work.work_id, "generation": 1}, 0)]
            replay = await scenario["client"].post(path + "/binding-operations", json=body,
                headers={"Idempotency-Key": "gateway_link_test_00000001"})
            assert replay.status_code == 202 and replay.json() == response.json()
            created = await scenario["client"].post(path + "/binding-operations", json={
                "action": "create", "configuration_revision": 1},
                headers={"Idempotency-Key": "gateway_create_test_00001"})
            assert created.status_code == 202 and created.json()["state"] == "accepted"
            async with scenario["sessions"]() as reader:
                create_intent = await reader.get(SetupIntent, (actor.org_id, created.json()["operation_id"]))
                assert create_intent.request == {"action": "create", "configuration_revision": 1}
            verified = (await gateway.binding_authority(product["product_id"], product["project_id"], "security"))[1]
            binding = Binding(tenant_id=actor.org_id, binding_id="scoped-control-binding",
                              configuration_id="config-binding-test", product_id=product["product_id"],
                              project_id=product["project_id"], service_id="security", scope=verified["scope"],
                              revision=1, generation=1, state="blocked", ownership="customer_linked",
                              connection_ref=reference, connection_key="a" * 64,
                              native_resource_ref=body["native_resource_ref"], native_key="b" * 64,
                              provider_identity={"account_id": verified["account_id"], "role_arn": verified["role_arn"],
                                                 "region": verified["region"], "verified_at": datetime.now(UTC).isoformat().replace("+00:00", "Z")},
                              readiness=[], gaps=["source_readiness_unverified"])
            session.add(binding)
            await session.commit()
            binding_path = path + "/bindings/" + binding.binding_id
            etag = (await scenario["client"].get(binding_path)).headers["ETag"]
            control = {"action": "check", "configuration_revision": 1, "binding_id": binding.binding_id}
            headers = {"If-Match": etag, "Idempotency-Key": "gateway_control_check_0001"}

            foreign_product_path = path.replace(f'/products/{product["product_id"]}/',
                                                "/products/different-product/")
            foreign_read = await scenario["client"].get(foreign_product_path + "/bindings/" + binding.binding_id)
            foreign_write = await scenario["client"].post(foreign_product_path + "/binding-operations",
                                                           json=control, headers=headers)
            assert foreign_read.status_code == foreign_write.status_code == 404
            other_actor = scenario["actors"][1]
            scenario["switch"](other_actor)
            app.dependency_overrides[l5_integration.backend] = lambda: l5_integration.GatewayConfigurationBackend(
                session, other_actor, publish=publish)
            tenant_read = await scenario["client"].get(binding_path)
            tenant_write = await scenario["client"].post(path + "/binding-operations", json=control, headers=headers)
            assert tenant_read.status_code == tenant_write.status_code == 404
            scenario["switch"](actor)
            app.dependency_overrides[l5_integration.backend] = lambda: gateway

            from src.internal import tools_l5

            monkeypatch.setattr(tools_l5, "files", lambda package: Path(__file__).resolve().parents[4] / "docs/l5-services")
            tools_l5.l5_tool_catalogue.cache_clear()
            tools_l5.l5_operations.cache_clear()
            request.addfinalizer(tools_l5.l5_tool_catalogue.cache_clear)
            request.addfinalizer(tools_l5.l5_operations.cache_clear)
            operations = {item["name"]: item["outputSchema"] for item in tools_l5.available_l5_catalogue()["tools"]}
            scope = {"product_id": product["product_id"], "project_id": product["project_id"],
                     "service_id": "security"}
            read = await tools_l5.dispatch_l5("l5___get_binding", {**scope, "binding_id": binding.binding_id}, gateway)
            assert read["structuredContent"]["etag"] == etag
            assert json.loads(read["content"][0]["text"]) == read["structuredContent"]
            Draft202012Validator(operations["l5.get_binding"]).validate(read["structuredContent"])
            required = await tools_l5.dispatch_l5("l5___start_binding_operation", {
                **scope, "input": control, "idempotency_key": "binding_missing_etag_00001",
            }, gateway)
            assert required["structuredContent"]["http_status"] == 428
            assert required["structuredContent"]["error"]["code"] == "precondition_required"
            tool_admitted = await tools_l5.dispatch_l5("l5___start_binding_operation", {
                **scope, "input": control, "idempotency_key": "gateway_control_check_0001", "if_match": etag,
            }, gateway)
            assert json.loads(tool_admitted["content"][0]["text"]) == tool_admitted["structuredContent"]
            Draft202012Validator(operations["l5.start_binding_operation"]).validate(tool_admitted["structuredContent"])
            admitted = await scenario["client"].post(path + "/binding-operations", json=control, headers=headers)
            assert admitted.json() == tool_admitted["structuredContent"]["data"]
            stale = await tools_l5.dispatch_l5("l5___start_binding_operation", {
                **scope, "input": control, "idempotency_key": "gateway_stale_check_0001", "if_match": etag,
            }, gateway)
            direct_stale = await scenario["client"].post(path + "/binding-operations", json=control, headers={
                "If-Match": etag, "Idempotency-Key": "gateway_direct_stale_00001",
            })
            assert direct_stale.status_code == 412
            assert stale["structuredContent"]["http_status"] == 412
            assert stale["structuredContent"]["error"]["code"] == direct_stale.json()["detail"]["code"]
            async with scenario["sessions"]() as independent:
                stored = await independent.get(Binding, (actor.org_id, binding.binding_id))
                assert stored.revision == 2 and stored.generation == 2
            assert admitted.status_code == 202, admitted.text
            assert admitted.json()["state"] == "accepted"
            async with scenario["sessions"]() as reader:
                control_work = await reader.scalar(select(SetupWork).where(
                    SetupWork.operation_id == admitted.json()["operation_id"]))
                envelope = {"schema_version": "1.0", "work_id": control_work.work_id,
                            "generation": control_work.generation}
            before_revoke = await scenario["client"].get(binding_path)
            assert before_revoke.json()["generation"] == 2
            credential.expires_at = datetime.now(UTC) - timedelta(minutes=1)
            await session.commit()
            expired = await scenario["client"].post(path + "/binding-operations", json=control,
                headers={"If-Match": before_revoke.headers["ETag"],
                         "Idempotency-Key": "expired_connection_00001"})
            assert expired.status_code == 503 and expired.json()["detail"]["code"] == "selected_connection_unavailable"
            credential.expires_at = None
            await session.commit()
            grant.revoked_at = datetime.now(UTC)
            await session.commit()
            denied = await scenario["client"].post(path + "/binding-operations", json=body,
                headers={"Idempotency-Key": "gateway_link_other_00000001"})
            assert denied.status_code == 403
            for index, action in enumerate(("check", "update", "suspend", "resume", "unlink", "cleanup")):
                attempt = await scenario["client"].post(path + "/binding-operations", json={
                    "action": action, "configuration_revision": 1, "binding_id": binding.binding_id,
                    **({"owned_cleanup_confirmed": True} if action == "cleanup" else {}),
                }, headers={"If-Match": before_revoke.headers["ETag"],
                            "Idempotency-Key": f"revoked_control_{index}_000001"})
                assert attempt.status_code == 403, (action, attempt.text)

            class ForbiddenProvider:
                async def read(self, *_args):
                    raise AssertionError("revoked worker reached native provider")

            async def authorize(intent):
                async with scenario["sessions"]() as worker_session:
                    worker_gateway = l5_integration.GatewayConfigurationBackend(worker_session, actor)
                    _, authority = await worker_gateway.binding_authority(
                        intent.product_id, intent.project_id, intent.service_id)
                return authority, ForbiddenProvider()

            worker = ExecutionService(scenario["sessions"], None, None, None, None,
                                      binding_authorize=authorize)
            assert not await worker.execute(envelope)
            assert not await worker.execute(envelope)
            async with scenario["sessions"]() as reader:
                blocked = await reader.get(SetupWork, (actor.org_id, control_work.work_id))
                operation = await reader.get(BindingOperation, (actor.org_id, admitted.json()["operation_id"]))
                unchanged = await reader.get(Binding, (actor.org_id, binding.binding_id))
                assert blocked.blocked_at is not None and blocked.last_error == "setup_authority_denied"
                assert operation.state == "accepted" and operation.attempts == 0
                assert unchanged.generation == 2 and unchanged.state == "checking"
                assert len((await reader.scalars(select(BindingOperation).where(
                    BindingOperation.binding_id == binding.binding_id))).all()) == 1
        finally:
            app.dependency_overrides.pop(l5_integration.backend, None)
