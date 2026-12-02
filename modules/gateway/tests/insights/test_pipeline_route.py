"""The Gateway exposes only scoped pipeline pages from the isolated reader."""

import copy
import hashlib
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock

import httpx
import pytest
from sqlalchemy import func, select

from src.insights_results import routes
from src.products.connector_policy import descriptor_digest
from src.products.models import (
    ConnectorCell,
    ConnectorCollectionGrant,
    ConnectorEvidenceDependency,
    ConnectorPolicyRealm,
    ProductInsightsPolicy,
    ProductOperation,
    ProductSourceBinding,
    Project,
)
from src.shared.models.vault import UserCredential
from tests.products import test_i07_api

member = test_i07_api.member


@pytest.fixture
async def history_selection(preparation_selection, db_session, member, monkeypatch):
    product_id, project_id, bindings = preparation_selection
    cell = await db_session.get(ConnectorCell, (member.org_id, "example-cell"))
    cell.audience = "shared"
    realm = await db_session.get(ConnectorPolicyRealm, (member.org_id, project_id, "example-realm", 1))
    realm.descriptor = {
        "version": 1,
        "audience_expression": "current:project-readers",
        "policies": [
            {"ref": reference, "revision": 1, "visibility": "shared", "audience_expression": "current:project-readers"}
            for reference in (realm.source_policy_ref, realm.evidence_policy_ref)
        ],
    }
    realm.descriptor_digest = descriptor_digest(realm.descriptor)
    identity = {
        "tenant_id": member.org_id,
        "project_id": project_id,
        "source_connection_id": bindings[0].credential_id,
        "record_type": "cicd_pipelines",
        "record_id": "7",
        "record_revision": "source-r2",
    }
    dependency = ConnectorEvidenceDependency(
        tenant_id=member.org_id,
        project_id=project_id,
        cell_id=cell.id,
        identity_hash=descriptor_digest(identity),
        identity=identity,
        revision=1,
        policy_refs=[],
        depends_on=[],
        state="active",
    )
    db_session.add(dependency)
    await db_session.commit()
    monkeypatch.setattr(routes, "connection_access", AsyncMock(return_value=object()))
    monkeypatch.setenv("INSIGHTS_PIPELINE_READ_URL", "https://reader.example/internal/v1/pipelines/read")
    return product_id, project_id, bindings, realm, dependency


@pytest.mark.asyncio
@pytest.mark.parametrize("phase", ["before_read", "release"])
@pytest.mark.parametrize("revocation", ["realm", "audience", "policy", "dependency", "dependency_access", "missing_dependency"])
async def test_pipeline_policy_revocation_conceals_history(test_client, db_session, member, monkeypatch, history_selection, phase, revocation):
    product_id, project_id, bindings, realm, root = history_selection
    dependency_identity = {
        **root.identity,
        "source_connection_id": "contributing-connection",
        "record_type": "ci_job",
        "record_id": "contributing-job",
    }
    dependency = ConnectorEvidenceDependency(
        tenant_id=member.org_id,
        project_id=project_id,
        cell_id="example-cell",
        identity_hash=descriptor_digest(dependency_identity),
        identity=dependency_identity,
        revision=1,
        policy_refs=[],
        depends_on=[],
        state="active",
    )
    contributing = ProductSourceBinding(
        tenant_id=member.org_id,
        project_id=project_id,
        installation_id="contributing-connection",
        kind="ci_job",
        provider="github",
        namespace="example",
        native_id="contributing-job",
        desired={},
        observed=bindings[0].observed,
        status="healthy",
    )
    root.depends_on = [dependency_identity]
    db_session.add_all([dependency, contributing])
    await db_session.commit()
    sources = await routes.pipeline_sources(db_session, member, product_id, project_id, references=[root.identity])
    assert sources is not None
    window = {"start": "2026-10-01T00:00:00Z", "end": "2026-10-02T00:00:00Z"}
    body = {
        "schema_version": "pipeline-history/1.0",
        "product_id": product_id,
        "project_id": project_id,
        "window": window,
        "coverage": {"status": "complete", "sources": sources},
        "next_cursor": None,
        "items": [{"provider": "gitlab", "native_id": "7", "source_ref": root.identity}],
    }

    async def revoke():
        if revocation == "realm":
            realm.state = "retired"
        elif revocation in ("audience", "policy"):
            descriptor = copy.deepcopy(realm.descriptor)
            if revocation == "audience":
                descriptor["audience_expression"] = "current:owner"
            else:
                descriptor["policies"][1]["visibility"] = "private"
            realm.descriptor = descriptor
            realm.descriptor_digest = descriptor_digest(descriptor)
        elif revocation == "dependency":
            dependency.policy_refs = ["unregistered-private-policy"]
        elif revocation == "missing_dependency":
            dependency.state = "revoked"
        else:
            monkeypatch.setattr(
                routes, "connection_access", AsyncMock(side_effect=lambda db, actor, binding: None if binding.id == contributing.id else object())
            )
        await db_session.commit()

    calls = []

    class WorkerClient:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *unused):
            return None

        async def get(self, *unused, **options):
            calls.append(options)
            await revoke()
            return httpx.Response(200, json=body)

    monkeypatch.setattr(routes.httpx, "AsyncClient", lambda **options: WorkerClient())
    if phase == "before_read":
        await revoke()
    response = await test_client.get(f"/engineering-insights/v1/projects/{project_id}/pipelines", params={"product_id": product_id, **window})
    assert response.status_code == 404, response.text
    assert response.json()["error"]["code"] == "not_found"
    assert "items" not in response.json() and "source_ref" not in response.text
    assert response.headers["cache-control"] == "no-store"
    # Record-specific dependencies are checked after reading the bounded page;
    # realm-wide revocations are checked before any storage read.
    assert len(calls) == (0 if phase == "before_read" and revocation in ("realm", "audience", "policy") else 1)


@pytest.mark.asyncio
@pytest.mark.parametrize("managed", [False, True])
@pytest.mark.parametrize("selection", ["single", "same_provider", "pair", "legacy", "ongoing"])
async def test_unicode_sources_match_real_published_history(test_client, db_session, member, monkeypatch, history_selection, managed, selection):
    modules = Path(__file__).resolve().parents[3]
    monkeypatch.syspath_prepend(str(modules))
    monkeypatch.syspath_prepend(str(modules / "insights" / "tests"))
    from insights.pipelines import publisher, reader
    from test_pipeline_publication import WINDOW, MemoryStorage, source_page

    product_id, project_id, bindings, realm, root = history_selection
    if managed:
        bindings[0].credential_id = None
        bindings[0].managed_gitlab_product_id = product_id
        root.identity = {**root.identity, "source_connection_id": product_id}
        root.identity_hash = descriptor_digest(root.identity)
    connection_id = bindings[0].credential_id or bindings[0].managed_gitlab_product_id
    bindings[1].native_id = "équipe/<&>\u2028\u2029/build"
    if selection == "same_provider":
        bindings[1].provider = "gitlab"
        bindings[1].kind = "repository"
    if selection == "ongoing":
        bindings = bindings[:1]
        db_session.add(
            ProductInsightsPolicy(
                tenant_id=member.org_id,
                product_id=product_id,
                project_id=project_id,
                enabled=True,
                feeds=[{"feed": "gitlab", "mode": "pipeline.runs.v1", "binding_id": bindings[0].id, "binding_generation": bindings[0].generation}],
            )
        )
        for number in range(105):
            unrelated = {**root.identity, "record_id": f"unrelated-{number}"}
            db_session.add(
                ConnectorEvidenceDependency(
                    tenant_id=member.org_id,
                    project_id=project_id,
                    cell_id="example-cell",
                    identity_hash=descriptor_digest(unrelated),
                    identity=unrelated,
                    revision=1,
                    policy_refs=[],
                    depends_on=[],
                    state="active",
                )
            )
    await db_session.commit()
    if selection == "single":
        bindings = bindings[:1]
    sources = [
        publisher._source_key(
            {
                "CellID": "example-cell",
                "TenantID": member.org_id,
                "ProjectID": project_id,
                "Tool": binding.provider,
                "ConnectionID": binding.credential_id or binding.managed_gitlab_product_id,
                "Scope": binding.native_id,
                **({"FeedMode": "pipeline.runs.v1", "BindingGeneration": binding.generation} if selection == "ongoing" else {}),
            }
        )
        for binding in bindings
    ]
    exported = json.dumps(source_page()[0])
    for original, replacement in (
        ("example-tenant", member.org_id),
        ("example-project", project_id),
        ("example-gitlab", connection_id),
        ("example-scope", bindings[0].native_id),
    ):
        exported = exported.replace(json.dumps(original), json.dumps(replacement))
    exported = json.loads(exported)
    source_bindings = {
        source: {"id": binding.id, "generation": binding.generation, "revision": binding.revision}
        for source, binding in zip(sources, bindings, strict=True)
    }
    exported["page"]["items"][0]["observation"]["binding"] = source_bindings[sources[0]]
    descriptor = exported["policies"][0]
    descriptor["observation_sha256"] = hashlib.sha256(publisher._go_json(exported["page"]["items"][0]["observation"])).hexdigest()
    descriptor["descriptor_sha256"] = ""
    descriptor["descriptor_sha256"] = hashlib.sha256(publisher._go_json(descriptor)).hexdigest()
    storage = MemoryStorage()
    data, manifest = publisher.project_batch(
        [exported],
        tenant_id=member.org_id,
        project_id=project_id,
        cell_id="example-cell",
        generation=2,
        window=WINDOW,
        observed_at=WINDOW["end"],
        source_keys=sources,
        source_bindings=source_bindings if selection != "legacy" else None,
    )
    publisher.store_projected_batch(storage, "example-bucket", parquet_bytes=data, manifest=manifest)
    publisher.publish_version(storage, "example-bucket", manifest=manifest, authorize=lambda: True)
    pipeline_reader = reader.PipelineReader(storage, "example-bucket", "example-test-secret")
    sent_sources = []

    class WorkerClient:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *unused):
            return None

        async def get(self, *unused, **options):
            query = dict(options["params"])
            selected = [value for key, value in options["params"] if key == "source"]
            sent_sources.extend(selected)
            result = pipeline_reader.read(
                tenant_id=query["tenant_id"],
                project_id=query["project_id"],
                product_id=query["product_id"],
                viewer_id=member.user_id,
                sources=selected,
                start=query["start"],
                end=query["end"],
                limit=query["limit"],
                authorized=lambda: True,
            )
            return httpx.Response(200, json=result)

    monkeypatch.setattr(routes.httpx, "AsyncClient", lambda **options: WorkerClient())
    params = [("product_id", product_id), *WINDOW.items()]
    if selection != "legacy":
        params.extend(("binding_id", binding.id) for binding in reversed(bindings))
    response = await test_client.get(f"/engineering-insights/v1/projects/{project_id}/pipelines", params=params)
    assert response.status_code == 200, response.text
    assert sent_sources == sorted(sources)
    assert response.json()["coverage"]["status"] == "complete"
    assert [item["native_id"] for item in response.json()["items"]] == ["7"]
    for source in response.json()["coverage"]["sources"]:
        binding = next(binding for binding in bindings if binding.id == source["binding_id"])
        assert source["binding_generation"] == (None if selection == "legacy" else binding.generation)
        assert source["binding_revision"] == (None if selection == "legacy" else binding.revision)
        assert source["input_receipts"] == ([] if selection == "legacy" else [{"content_digest": "b" * 64, "batch_id": exported["page"]["batch_id"]}])
    if selection == "ongoing":
        policy = await db_session.get(ProductInsightsPolicy, (member.org_id, product_id, project_id))
        policy.feeds = [{**policy.feeds[0], "binding_generation": bindings[0].generation + 1}]
        await db_session.commit()
        assert await routes.pipeline_sources(db_session, member, product_id, project_id, binding_ids=[bindings[0].id]) is None
    if not managed and selection != "ongoing":
        normalized = response.json()
        normalized["dataset_version"] = "0" * 64
        encoded = json.dumps(normalized)
        for original, replacement in (
            (member.org_id, "tenant"),
            (product_id, "product"),
            (project_id, "project"),
            *((binding.id, f"binding-{index}") for index, binding in enumerate(bindings)),
            *((binding.credential_id, f"connection-{index}") for index, binding in enumerate(bindings)),
        ):
            encoded = encoded.replace(original, replacement)
        fixture_path = Path(__file__).resolve().parents[2] / "frontend/src/__tests__/fixtures/pipeline-history-asgi.json"
        normalized = json.loads(encoded)
        normalized["coverage"]["sources"].sort(key=lambda source: source["binding_id"])
        assert normalized == json.loads(fixture_path.read_text())[selection]


@pytest.mark.asyncio
async def test_pipeline_history_uses_immutable_pins_and_rejects_foreign_metadata(db_session, member, history_selection):
    product_id, project_id, bindings, _, _ = history_selection
    sources = await routes.pipeline_sources(db_session, member, product_id, project_id)
    pins = {
        source: {"id": binding.id, "generation": binding.generation, "revision": binding.revision}
        for source in sources
        for binding in bindings
        if json.loads(source)["Tool"] == binding.provider
    }
    receipts = [{"content_digest": "b" * 64, "batch_id": "123e4567-e89b-42d3-a456-426614174001"}]
    coverage = {"sources": sources, "source_bindings": pins, "input_receipts": receipts}
    bindings[0].revision += 1
    await db_session.commit()
    response = json.loads(await routes.pipeline_history_response(db_session, member, project_id, json.dumps({"coverage": coverage}).encode()))
    assert all(source["binding_revision"] == 1 for source in response["coverage"]["sources"])
    for corrupted in (
        {**coverage, "source_bindings": {}},
        {**coverage, "source_bindings": {**pins, sources[0]: {**pins[sources[0]], "id": "foreign-binding"}}},
        {**coverage, "source_bindings": {**pins, sources[0]: {**pins[sources[0]], "revision": None}}},
        {**coverage, "input_receipts": []},
        {**coverage, "input_receipts": [{"content_digest": "forged", "batch_id": "batch"}]},
    ):
        with pytest.raises(ValueError):
            await routes.pipeline_history_response(db_session, member, project_id, json.dumps({"coverage": corrupted}).encode())


@pytest.fixture
async def preparation_selection(test_client, db_session, member, monkeypatch):
    monkeypatch.setenv("BG_PRODUCT_PROFILE_ENABLED", "true")
    created = await test_client.post("/v1/products", json=test_i07_api.REQUEST, headers=test_i07_api.HEADERS)
    assert created.status_code == 201, created.text
    product_id, project_id = created.json()["product_id"], created.json()["project_id"]
    now = datetime.now(UTC)
    bindings = []
    for provider, kind in (("gitlab", "repository"), ("jenkins", "ci_job")):
        credential = UserCredential(
            org_id=member.org_id, user_id=member.user_id, service=provider, credential_type="api_key", label=provider, secret_arn="synthetic-test-ref"
        )
        db_session.add(credential)
        await db_session.flush()
        binding = ProductSourceBinding(
            tenant_id=member.org_id,
            project_id=project_id,
            credential_id=credential.id,
            kind=kind,
            provider=provider,
            namespace="example",
            native_id=f"{provider}-source",
            desired={"display_name": f"Example {provider}"},
            observed={
                "observed_at": now.isoformat(),
                "stale_after": (now + timedelta(hours=1)).isoformat(),
                "source_revision": "revision-one",
            },
            status="healthy",
        )
        db_session.add(binding)
        bindings.append(binding)
    db_session.add(
        ConnectorPolicyRealm(
            tenant_id=member.org_id,
            project_id=project_id,
            id="example-realm",
            revision=1,
            descriptor_digest="a" * 64,
            descriptor={},
            source_policy_ref="example-source",
            evidence_policy_ref="example-evidence",
        )
    )
    await db_session.flush()
    db_session.add(
        ConnectorCell(
            tenant_id=member.org_id,
            project_id=project_id,
            id="example-cell",
            realm_id="example-realm",
            realm_revision=1,
            database_ref="example-db",
            role_ref="example-role",
            object_prefix="example/",
            workload_id="example-consumer",
            audience="private",
        )
    )
    await db_session.commit()
    monkeypatch.setattr(routes, "collection_connection_access", AsyncMock(return_value=object()))
    return product_id, project_id, bindings


async def issue_preparation_grant(db_session, member, product_id, project_id, binding, *, state="active", expires=None, revision=1):
    grant = ConnectorCollectionGrant(
        tenant_id=member.org_id,
        project_id=project_id,
        binding_id=binding.id,
        binding_generation=binding.generation,
        cell_id="example-cell",
        consumer="example-consumer",
        purpose="collection",
        source_selections=[
            {
                "tenant_id": member.org_id,
                "project_id": project_id,
                "source_connection_id": binding.credential_id,
                "record_type": binding.kind,
                "record_id": binding.native_id,
                "record_revision": "revision-one",
            }
        ],
        granting_actor_id=member.user_id,
        policy_revision=1,
        state=state,
        expires_at=expires or datetime.now(UTC) + timedelta(minutes=30),
    )
    db_session.add(grant)
    await db_session.flush()
    db_session.add(
        ProductOperation(
            tenant_id=member.org_id,
            actor_id=member.user_id,
            operation="createCollectionGrant",
            key_hash=grant.id,
            request_hash=grant.id,
            request={
                "selection": {
                    "binding_id": binding.id,
                    "binding_generation": binding.generation,
                    "binding_revision": revision,
                    "cell_id": "example-cell",
                    "consumer": "example-consumer",
                    "purpose": "collection",
                },
                "expected_revision": 1,
            },
            receipt={"grant_id": grant.id},
            product_id=product_id,
            project_id=project_id,
            binding_id=binding.id,
            binding_generation=binding.generation,
            expires_at=datetime.now(UTC) + timedelta(days=1),
        )
    )
    await db_session.commit()
    return grant


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("case", "expected", "refresh"),
    [
        ("absent", "absent", "consent_required"),
        ("usable", "usable", "consent_required"),
        ("expired", "expired", "consent_required"),
        ("revoked", "revoked", "blocked"),
        ("stale", "stale", "blocked"),
        ("ready", "usable", "ready"),
        ("disabled", "absent", "blocked"),
        ("runtime", "absent", "blocked"),
    ],
)
async def test_refresh_preparation_states_are_read_only(test_client, db_session, member, monkeypatch, preparation_selection, case, expected, refresh):
    product_id, project_id, bindings = preparation_selection
    grant = None
    if case == "revoked":
        older = await issue_preparation_grant(db_session, member, product_id, project_id, bindings[0])
        older.created_at = datetime.now(UTC) - timedelta(days=1)
        await db_session.commit()
    if case not in ("absent", "disabled", "runtime"):
        grant = await issue_preparation_grant(
            db_session,
            member,
            product_id,
            project_id,
            bindings[0],
            state="revoked" if case == "revoked" else "active",
            expires=datetime.now(UTC) - timedelta(minutes=1) if case == "expired" else None,
            revision=2 if case == "stale" else 1,
        )
    if case == "ready":
        await issue_preparation_grant(db_session, member, product_id, project_id, bindings[1])
    if case == "disabled":
        monkeypatch.setenv("INSIGHTS_PIPELINE_ENABLED", "false")
    if case == "runtime":
        cell = await db_session.get(ConnectorCell, (member.org_id, "example-cell"))
        cell.state = "retired"
        await db_session.commit()
    endpoint = f"/engineering-insights/v1/projects/{project_id}/pipeline-sources"
    params = [("product_id", product_id), *(("binding_id", binding.id) for binding in reversed(bindings))]
    before = (
        await db_session.scalar(select(func.count()).select_from(ConnectorCollectionGrant)),
        await db_session.scalar(select(func.count()).select_from(ProductOperation)),
        await db_session.scalar(select(func.count()).select_from(ProductOperation).where(ProductOperation.operation == "collectConnectorSources")),
    )
    response = await test_client.get(endpoint, params=params)
    assert response.status_code == 200, response.text
    assert response.headers["cache-control"] == "no-store"
    body = response.json()
    assert set(body) == {"schema_version", "product_id", "project_id", "profile_revision", "generated_at", "cell", "sources", "refresh"}
    assert body["schema_version"] == "pipeline-preparation-v1"
    assert body["product_id"] == product_id and body["project_id"] == project_id and body["profile_revision"] == 1
    assert datetime.fromisoformat(body["generated_at"].replace("Z", "+00:00")).tzinfo == UTC
    assert body["cell"] == (None if case == "runtime" else {"id": "example-cell", "consumer": "example-consumer"})
    assert body["refresh"]["state"] == refresh
    assert (
        body["refresh"]["reason"]
        == {
            "absent": "collection_consent_required",
            "usable": "collection_consent_required",
            "expired": "collection_consent_required",
            "revoked": "consent_revoked",
            "stale": "stale_source_or_profile",
            "ready": None,
            "disabled": "disabled",
            "runtime": "runtime_unavailable",
        }[case]
    )
    assert [source["provider"] for source in body["sources"]] == ["gitlab", "jenkins"]
    assert [source["consent"]["state"] for source in body["sources"]] == [expected, "usable" if case == "ready" else "absent"]
    for source, binding in zip(body["sources"], bindings, strict=True):
        assert set(source) == {"provider", "label", "binding_id", "binding_generation", "binding_revision", "status", "consent"}
        assert source["binding_id"] == binding.id and source["label"] == f"Example {binding.provider}"
        assert source["binding_generation"] == source["binding_revision"] == 1 and source["status"] == "healthy"
        assert set(source["consent"]) == {"state", "grant_id", "expires_at"}
    assert body["sources"][0]["consent"]["grant_id"] == (grant.id if case in ("usable", "ready") else None)
    assert (body["sources"][0]["consent"]["expires_at"] is not None) == (case in ("usable", "ready"))
    assert before == (
        await db_session.scalar(select(func.count()).select_from(ConnectorCollectionGrant)),
        await db_session.scalar(select(func.count()).select_from(ProductOperation)),
        await db_session.scalar(select(func.count()).select_from(ProductOperation).where(ProductOperation.operation == "collectConnectorSources")),
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("selection", [("gitlab",), ("jenkins",), ("gitlab", "jenkins")])
async def test_independent_preparation_writes_nothing(test_client, db_session, preparation_selection, selection):
    product_id, project_id, bindings = preparation_selection
    chosen = [binding for binding in reversed(bindings) if binding.provider in selection]
    before = (
        await db_session.scalar(select(func.count()).select_from(ConnectorCollectionGrant)),
        await db_session.scalar(select(func.count()).select_from(ProductOperation)),
    )
    result = await test_client.get(
        f"/engineering-insights/v1/projects/{project_id}/pipeline-sources",
        params=[("product_id", product_id), *(("binding_id", binding.id) for binding in chosen)],
    )
    assert result.status_code == 200, result.text
    assert [source["provider"] for source in result.json()["sources"]] == sorted(selection)
    assert result.json()["refresh"]["state"] == "consent_required"
    if len(selection) == 2:
        fixture = json.loads((Path(__file__).resolve().parents[2] / "frontend/src/__tests__/fixtures/pipeline-preparation-asgi.json").read_text())
        actual = result.json()
        assert actual["profile_revision"] >= 1 and actual["generated_at"].endswith("Z")
        assert all(source["binding_generation"] >= 1 and source["binding_revision"] >= 1 for source in actual["sources"])
        normalized = {
            **actual,
            "product_id": "product",
            "project_id": "project",
            "profile_revision": 1,
            "generated_at": fixture["generated_at"],
            "sources": [
                {**source, "binding_id": f"{source['provider']}-binding", "binding_generation": 1, "binding_revision": 1}
                for source in actual["sources"]
            ],
        }
        assert normalized == fixture
    assert before == (
        await db_session.scalar(select(func.count()).select_from(ConnectorCollectionGrant)),
        await db_session.scalar(select(func.count()).select_from(ProductOperation)),
    )


@pytest.mark.asyncio
async def test_preparation_rejects_invalid_selection_and_release_revocation(test_client, db_session, member, monkeypatch, preparation_selection):
    product_id, project_id, bindings = preparation_selection
    endpoint = f"/engineering-insights/v1/projects/{project_id}/pipeline-sources"
    params = [("product_id", product_id), *(("binding_id", binding.id) for binding in bindings)]
    for invalid in (
        params[:1],
        params + [("sql", "SELECT * FROM secrets")],
        [("product_id", product_id), ("binding_id", bindings[0].id)] * 2,
        [("product_id", product_id), *(("binding_id", f"extra-{index}") for index in range(21))],
    ):
        result = await test_client.get(endpoint, params=invalid)
        assert result.status_code == 422
        assert result.headers["cache-control"] == "no-store"
    foreign = await test_client.get(endpoint, params=[("product_id", product_id), ("binding_id", "foreign"), ("binding_id", bindings[1].id)])
    assert foreign.status_code == 404
    duplicate_provider = ProductSourceBinding(
        tenant_id=member.org_id,
        project_id=project_id,
        credential_id=bindings[0].credential_id,
        kind="repository",
        provider="gitlab",
        namespace="example",
        native_id="another-gitlab-source",
        desired={},
        observed=bindings[0].observed,
        status="healthy",
    )
    db_session.add(duplicate_provider)
    await db_session.commit()
    same_provider = await test_client.get(
        endpoint, params=[("product_id", product_id), ("binding_id", bindings[0].id), ("binding_id", duplicate_provider.id)]
    )
    assert same_provider.status_code == 200
    assert {source["binding_id"] for source in same_provider.json()["sources"]} == {bindings[0].id, duplicate_provider.id}
    bindings[0].status = "revoked"
    await db_session.commit()
    revoked_binding = await test_client.get(endpoint, params=params)
    assert revoked_binding.status_code == 404
    bindings[0].status = "healthy"
    await db_session.commit()
    access = routes.collection_connection_access
    calls = 0

    async def revoke_on_release(*args):
        nonlocal calls
        calls += 1
        return None if calls > 2 else await access(*args)

    monkeypatch.setattr(routes, "collection_connection_access", revoke_on_release)
    denied = await test_client.get(endpoint, params=params)
    assert denied.status_code == 404
    assert bindings[0].id not in denied.text
    assert denied.headers["cache-control"] == "no-store"


@pytest.mark.asyncio
async def test_pipeline_availability_preserves_empty_and_last_good(test_client, member, monkeypatch):
    monkeypatch.setattr(routes, "pipeline_history_response", AsyncMock(side_effect=lambda db, actor, project, body: body))
    sources = [
        '{"CellID":"example-cell","TenantID":"example-tenant","ProjectID":"example-project","Tool":"gitlab","ConnectionID":"source","Scope":"job"}'
    ]
    visible = AsyncMock(return_value=sources)
    monkeypatch.setattr(routes, "pipeline_sources", visible)
    endpoint = "/engineering-insights/v1/projects/example-project/pipelines"
    params = {"product_id": "example-product", "start": "2026-10-01T00:00:00Z", "end": "2026-10-02T00:00:00Z"}
    monkeypatch.setenv("INSIGHTS_PIPELINE_ENABLED", "false")
    monkeypatch.setenv("INSIGHTS_PIPELINE_READ_URL", "https://reader.example/internal/v1/pipelines/read")
    disabled = await test_client.get(endpoint, params=params)
    assert disabled.status_code == 503 and disabled.json()["error"]["code"] == "service_unavailable"
    assert disabled.headers["cache-control"] == "no-store"
    visible.return_value = None
    denied = await test_client.get(endpoint, params=params)
    assert denied.status_code == 404 and denied.json()["error"]["code"] == "not_found"
    visible.return_value = sources
    monkeypatch.setenv("INSIGHTS_PIPELINE_ENABLED", "true")
    body = {
        "schema_version": "pipeline-history/1.0",
        "product_id": "example-product",
        "project_id": "example-project",
        "window": {"start": params["start"], "end": params["end"]},
        "coverage": {"status": "complete", "reasons": [], "sources": sources, "refresh": None},
        "items": [],
        "next_cursor": None,
    }

    class WorkerClient:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *unused):
            return None

        async def get(self, *unused, **options):
            return httpx.Response(200, json=body)

    monkeypatch.setattr(routes.httpx, "AsyncClient", lambda **options: WorkerClient())
    empty = await test_client.get(endpoint, params=params)
    assert empty.status_code == 200 and empty.json()["coverage"]["status"] == "complete"
    body["coverage"] = {
        "status": "stale",
        "reasons": ["refresh_failed"],
        "sources": sources,
        "refresh": {"state": "failed", "content_digest": "f" * 64, "reason": "collection_failed"},
    }
    last_good = await test_client.get(endpoint, params=params)
    assert last_good.status_code == 200 and last_good.json()["coverage"] == body["coverage"]
    assert last_good.headers["cache-control"] == "no-store"


@pytest.mark.asyncio
async def test_paged_pipeline_history(test_client, member, monkeypatch):
    monkeypatch.setattr(routes, "pipeline_history_response", AsyncMock(side_effect=lambda db, actor, project, body: body))
    sources = [
        '{"CellID":"example-cell","TenantID":"example-tenant","ProjectID":"example-project",'
        '"Tool":"gitlab","ConnectionID":"example-source","Scope":"example-scope"}',
        '{"CellID":"example-cell","TenantID":"example-tenant","ProjectID":"example-project",'
        '"Tool":"jenkins","ConnectionID":"example-other","Scope":"example-job"}',
    ]
    visible = AsyncMock(return_value=sources)
    monkeypatch.setattr(routes, "pipeline_sources", visible)
    monkeypatch.setenv("INSIGHTS_PIPELINE_READ_URL", "http://insights-worker.adp-insights.svc.cluster.local:8080/internal/v1/pipelines/read")
    sent = []
    body = {
        "schema_version": "pipeline-history/1.0",
        "product_id": "example-product",
        "project_id": "example-project",
        "window": {"start": "2026-10-01T00:00:00Z", "end": "2026-10-02T00:00:00Z"},
        "coverage": {"status": "complete", "reasons": [], "sources": sources},
        "items": [
            {
                "provider": "gitlab",
                "native_id": "7",
                "source_ref": {"tenant_id": member.org_id, "project_id": "example-project", "source_connection_id": "example-source"},
            }
        ],
        "next_cursor": None,
    }

    class WorkerClient:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *unused):
            return None

        async def get(self, url, *, params, headers):
            sent.append((url, params, headers))
            return httpx.Response(200, json=body)

    monkeypatch.setattr(routes.httpx, "AsyncClient", lambda **options: WorkerClient())
    endpoint = "/engineering-insights/v1/projects/example-project/pipelines"
    response = await test_client.get(
        endpoint,
        params={"product_id": "example-product", "start": "2026-10-01T00:00:00Z", "end": "2026-10-02T00:00:00Z"},
        headers={"Authorization": "Bearer example-token"},
    )
    assert response.status_code == 200, response.text
    assert response.json()["items"] == body["items"]
    assert response.headers["cache-control"] == "no-store"
    assert [value for key, value in sent[0][1] if key == "source"] == sources
    assert visible.await_count == 2
    assert sent[0][2]["Authorization"] == "Bearer example-token"
    foreign = await test_client.get(
        endpoint,
        params={"product_id": "example-product", "start": "2026-10-01T00:00:00Z", "end": "2026-10-02T00:00:00Z", "sql": "SELECT * FROM secrets"},
    )
    assert foreign.status_code == 422
    assert len(sent) == 1

    visible.side_effect = [sources, None]
    revoked = await test_client.get(
        endpoint, params={"product_id": "example-product", "start": body["window"]["start"], "end": body["window"]["end"]}
    )
    assert revoked.status_code == 404
    assert "7" not in revoked.text
    visible.side_effect = None
    body["items"][0]["source_ref"]["project_id"] = "foreign-project"
    forged = await test_client.get(endpoint, params={"product_id": "example-product", "start": body["window"]["start"], "end": body["window"]["end"]})
    assert forged.status_code == 404
    assert "7" not in forged.text
    assert visible.await_count == 5


@pytest.mark.asyncio
async def test_missing_scope_never_contacts_reader(test_client, member, monkeypatch):
    monkeypatch.setattr(routes, "pipeline_sources", AsyncMock(return_value=None))
    endpoint = "/engineering-insights/v1/projects/foreign-project/pipelines"
    response = await test_client.get(
        endpoint, params={"product_id": "example-product", "start": "2026-10-01T00:00:00Z", "end": "2026-10-02T00:00:00Z"}
    )
    assert response.status_code == 404
    assert response.headers["cache-control"] == "no-store"


@pytest.mark.asyncio
async def test_real_product_project_scope_conceals_unbound_and_missing_projects(test_client, db_session, member, monkeypatch):
    monkeypatch.setenv("BG_PRODUCT_PROFILE_ENABLED", "true")
    created = await test_client.post("/v1/products", json=test_i07_api.REQUEST, headers=test_i07_api.HEADERS)
    assert created.status_code == 201, created.text
    db_session.add(Project(id="unbound-project", tenant_id=member.org_id, name="Other", owner_user_id=member.user_id))
    await db_session.commit()
    monkeypatch.setenv("INSIGHTS_PIPELINE_READ_URL", "https://reader.example/internal/v1/pipelines/read")
    responses = []
    for project_id in ("unbound-project", "missing-project"):
        responses.append(
            await test_client.get(
                f"/engineering-insights/v1/projects/{project_id}/pipelines",
                params={"product_id": created.json()["product_id"], "start": "2026-10-01T00:00:00Z", "end": "2026-10-02T00:00:00Z"},
            )
        )
    assert [response.status_code for response in responses] == [404, 404]
    assert responses[0].content == responses[1].content


@pytest.mark.asyncio
async def test_history_selection_forwards_exact_sources_and_requires_unambiguous_default(
    test_client, db_session, member, monkeypatch, history_selection
):
    product_id, project_id, bindings, _, _ = history_selection
    extra = ProductSourceBinding(
        tenant_id=member.org_id,
        project_id=project_id,
        credential_id=bindings[0].credential_id,
        kind="repository",
        provider="gitlab",
        namespace="example",
        native_id="another-repository",
        desired={},
        observed=bindings[0].observed,
        status="healthy",
    )
    db_session.add(extra)
    await db_session.commit()
    endpoint = f"/engineering-insights/v1/projects/{project_id}/pipelines"
    window = {"product_id": product_id, "start": "2026-10-01T00:00:00Z", "end": "2026-10-02T00:00:00Z"}
    calls = []

    class WorkerClient:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *unused):
            return None

        async def get(self, *unused, **options):
            selected = [value for key, value in options["params"] if key == "source"]
            calls.append(selected)
            return httpx.Response(
                200,
                json={
                    "schema_version": "pipeline-history/1.0",
                    "product_id": product_id,
                    "project_id": project_id,
                    "window": {"start": window["start"], "end": window["end"]},
                    "coverage": {"status": "complete", "sources": selected},
                    "items": [],
                },
            )

    monkeypatch.setattr(routes.httpx, "AsyncClient", lambda **options: WorkerClient())
    ambiguous = await test_client.get(endpoint, params=window)
    assert (ambiguous.status_code, ambiguous.json()["error"]["code"]) == (409, "pipeline_selection_required")
    assert calls == []
    for selected_bindings in ([bindings[1]], [bindings[0], extra], [extra, bindings[1], bindings[0]]):
        params = [*window.items(), *(("binding_id", binding.id) for binding in selected_bindings)]
        response = await test_client.get(endpoint, params=params)
        assert response.status_code == 200, response.text
        expected = await routes.pipeline_sources(
            db_session, member, product_id, project_id, binding_ids=[binding.id for binding in selected_bindings]
        )
        assert calls[-1] == sorted(expected)
        assert {source["binding_id"] for source in response.json()["coverage"]["sources"]} == {binding.id for binding in selected_bindings}
    for selection, expected in (
        (["foreign-binding"], 404),
        ([bindings[0].id, bindings[0].id], 422),
        ([f"extra-{index}" for index in range(21)], 422),
    ):
        before = len(calls)
        response = await test_client.get(endpoint, params=[*window.items(), *(("binding_id", identifier) for identifier in selection)])
        assert response.status_code == expected
        assert len(calls) == before
    await db_session.delete(extra)
    await db_session.commit()
    legacy = await test_client.get(endpoint, params=window)
    assert legacy.status_code == 200, legacy.text
    assert len(calls[-1]) == 2


@pytest.mark.asyncio
async def test_history_rejects_foreign_rows_and_coverage_for_explicit_selection(test_client, db_session, member, monkeypatch, history_selection):
    product_id, project_id, bindings, _, root = history_selection
    selected = [bindings[1].id]
    sources = await routes.pipeline_sources(db_session, member, product_id, project_id, binding_ids=selected)
    assert sources is not None
    endpoint = f"/engineering-insights/v1/projects/{project_id}/pipelines"
    params = {"product_id": product_id, "start": "2026-10-01T00:00:00Z", "end": "2026-10-02T00:00:00Z", "binding_id": selected[0]}
    body = {
        "schema_version": "pipeline-history/1.0",
        "product_id": product_id,
        "project_id": project_id,
        "window": {"start": params["start"], "end": params["end"]},
        "coverage": {"status": "complete", "sources": sources},
        "items": [],
    }

    class WorkerClient:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *unused):
            return None

        async def get(self, *unused, **options):
            return httpx.Response(200, json=body)

    monkeypatch.setattr(routes.httpx, "AsyncClient", lambda **options: WorkerClient())
    body["coverage"]["sources"] = await routes.pipeline_sources(db_session, member, product_id, project_id)
    mismatched = await test_client.get(endpoint, params=params)
    assert mismatched.status_code == 404 and "items" not in mismatched.json()
    body["coverage"]["sources"] = sources
    body["items"] = [{"provider": "gitlab", "source_ref": root.identity}]
    foreign = await test_client.get(endpoint, params=params)
    assert foreign.status_code == 404 and "items" not in foreign.json()


@pytest.mark.asyncio
async def test_query_error_statuses_are_exact_and_do_not_return_worker_details(test_client, member, monkeypatch):
    monkeypatch.setattr(routes, "pipeline_sources", AsyncMock(return_value=["source-a", "source-b"]))
    monkeypatch.setenv("INSIGHTS_PIPELINE_READ_URL", "https://reader.example/internal/v1/pipelines/read")
    status_code = None
    detail = None

    class WorkerClient:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *unused):
            return None

        async def get(self, *args, **kwargs):
            if status_code == 200:
                return httpx.Response(200, content=b"x" * ((1 << 20) + 1))
            return httpx.Response(status_code, json={"detail": detail})

    monkeypatch.setattr(routes.httpx, "AsyncClient", lambda **options: WorkerClient())
    endpoint = "/engineering-insights/v1/projects/example-project/pipelines"
    params = {"product_id": "example-product", "start": "2026-10-01T00:00:00Z", "end": "2026-10-02T00:00:00Z"}
    cases = [
        (404, "not_found", "not_found"),
        (409, "cursor_invalidated", "snapshot_invalidated"),
        (409, "snapshot_incomplete", "snapshot_incomplete"),
        (422, "invalid_request", "invalid_query"),
        (422, "query_limit", "query_limit_exceeded"),
        (429, "worker_capacity", "query_capacity_exceeded"),
        (503, "reader_deadline", "query_timeout"),
        (503, "reader_memory", "query_memory_exceeded"),
        (503, "reader_unavailable", "service_unavailable"),
        (503, "sensitive-worker-path", "service_unavailable"),
    ]
    for status_code, detail, expected in cases:
        response = await test_client.get(endpoint, params=params)
        assert response.status_code == status_code
        assert response.json() == {"error": {"code": expected, "message": "Pipeline unavailable"}}
        assert response.headers["cache-control"] == "no-store"
    status_code = 200
    oversized = await test_client.get(endpoint, params=params)
    assert oversized.status_code == 422
    assert oversized.json()["error"]["code"] == "query_limit_exceeded"


@pytest.mark.asyncio
async def test_malicious_and_oversized_queries_are_rejected_before_worker(test_client, member, monkeypatch):
    visible = AsyncMock(return_value=["source-a", "source-b"])
    monkeypatch.setattr(routes, "pipeline_sources", visible)
    endpoint = "/engineering-insights/v1/projects/example-project/pipelines"
    valid = {"product_id": "example-product", "start": "2026-10-01T00:00:00Z", "end": "2026-10-02T00:00:00Z"}
    invalid = [
        {**valid, "sql": "SELECT * FROM secrets"},
        {**valid, "path": "file:///etc/passwd"},
        {**valid, "start": "file:///etc/passwd"},
        {**valid, "start": "2026-10-01"},
        {**valid, "end": "2026-11-02T00:00:00Z"},
        {**valid, "end": valid["start"]},
        {**valid, "limit": "101"},
        {**valid, "limit": "0"},
        {**valid, "cursor": "https://foreign.example/read"},
        {**valid, "cursor": "a" * 513},
        [("product_id", "example-product"), ("product_id", "other"), ("start", valid["start"]), ("end", valid["end"])],
    ]
    for params in invalid:
        response = await test_client.get(endpoint, params=params)
        assert response.status_code == 422, (params, response.text)
        assert response.json()["error"]["code"] == "invalid_query"
    assert visible.await_count == 0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "denial",
    [
        None,
        "foreign_product",
        "foreign_project",
        "opaque_audience",
        "retired_realm",
        "shared_policy",
        "revoked_dependency",
        "source_access",
    ],
)
async def test_private_pipeline_history_requires_exact_project_and_current_access(db_session, member, monkeypatch, history_selection, denial):
    product_id, project_id, bindings, realm, root = history_selection
    cell = await db_session.get(ConnectorCell, (member.org_id, "example-cell"))
    cell.audience = "private"
    expression = f"product:{product_id}:project:{project_id}"
    if denial == "foreign_product":
        expression = f"product:other:project:{project_id}"
    elif denial == "foreign_project":
        expression = f"product:{product_id}:project:other"
    elif denial == "opaque_audience":
        expression = "private:other-audience"
    realm.descriptor = {
        "version": 1,
        "audience_expression": expression,
        "policies": [
            {"ref": ref, "revision": 1, "visibility": "shared" if denial == "shared_policy" else "private", "audience_expression": expression}
            for ref in (realm.source_policy_ref, realm.evidence_policy_ref)
        ],
    }
    realm.descriptor_digest = descriptor_digest(realm.descriptor)
    if denial == "retired_realm":
        realm.state = "retired"
    if denial == "revoked_dependency":
        root.state = "revoked"
    if denial == "source_access":
        monkeypatch.setattr(routes, "connection_access", AsyncMock(return_value=None))
    await db_session.commit()
    sources = await routes.pipeline_sources(db_session, member, product_id, project_id, binding_ids=[bindings[0].id], references=[root.identity])
    assert (sources is not None) == (denial is None)


@pytest.mark.asyncio
@pytest.mark.parametrize("provider", ["gitlab", "github"])
async def test_full_pipeline_page_authorizes_each_graph_and_canonical_attempt_identity(db_session, member, monkeypatch, history_selection, provider):
    product_id, project_id, bindings, realm, root = history_selection
    binding = bindings[0]
    binding.provider = provider
    repository = {
        **root.identity,
        "record_type": binding.kind,
        "record_id": binding.native_id,
        "record_revision": binding.observed.get("source_revision") or str(binding.revision),
    }
    db_session.add(
        ConnectorEvidenceDependency(
            tenant_id=member.org_id,
            project_id=project_id,
            cell_id="example-cell",
            identity_hash=descriptor_digest(repository),
            identity=repository,
            revision=1,
            policy_refs=[],
            depends_on=[],
            state="active",
        )
    )
    references = []
    for number in range(1000, 1100):
        identity = {**root.identity, "record_id": f"github:{number}:2" if provider == "github" else str(number)}
        native = {**identity, "record_type": "pipeline" if provider == "gitlab" else "workflow_run"}
        db_session.add(
            ConnectorEvidenceDependency(
                tenant_id=member.org_id,
                project_id=project_id,
                cell_id="example-cell",
                identity_hash=descriptor_digest(native),
                identity=native,
                revision=1,
                policy_refs=[],
                depends_on=[repository],
                state="active",
            )
        )
        db_session.add(
            ConnectorEvidenceDependency(
                tenant_id=member.org_id,
                project_id=project_id,
                cell_id="example-cell",
                identity_hash=descriptor_digest(identity),
                identity=identity,
                revision=1,
                policy_refs=[],
                depends_on=[native],
                state="active",
            )
        )
        references.append({**identity, **({"run_id": str(number), "run_attempt": 2} if provider == "github" else {})})
    await db_session.commit()
    assert await routes.pipeline_sources(db_session, member, product_id, project_id, binding_ids=[binding.id], references=references) is not None
    # A changed immutable revision must still be denied, including on GitHub attempts.
    references[-1] = {**references[-1], "record_revision": "unregistered-revision"}
    assert await routes.pipeline_sources(db_session, member, product_id, project_id, binding_ids=[binding.id], references=references) is None
    references[-1] = {**references[-1], "record_revision": root.identity["record_revision"]}
    binding.native_id = "another-repository"
    await db_session.commit()
    assert await routes.pipeline_sources(db_session, member, product_id, project_id, binding_ids=[binding.id], references=references) is None
