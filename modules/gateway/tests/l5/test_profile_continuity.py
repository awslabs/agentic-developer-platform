"""Prove selected inputs across a captured-shaped, mixed Product history."""

import hashlib
import json
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from l5_services.models.base import Base as L5Base
from l5_services.models.configuration import Configuration, ConfigurationVersion
from sqlalchemy import event
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from src.l5_readiness import current_profile_revision
from src.products.models import Product, ProductChange, ProductOperation, ProductProjectBinding, ProductSourceBinding, Project
from src.products.routes import profile
from src.shared.models.base import Base as GatewayBase

TENANT, PRODUCT, PROJECT, SIBLING, OWNER = "example-tenant", "example-product", "example-project", "example-sibling", "example-owner"
STAMP = datetime(2026, 1, 1, tzinfo=UTC)
PROFILE_REF = {
    "tenant_id": TENANT,
    "project_id": PROJECT,
    "source_connection_id": "adp.profile",
    "record_type": "product",
    "record_id": PRODUCT,
    "record_revision": "46",
}
SOURCE = {
    **PROFILE_REF,
    "source_connection_id": "example-installation",
    "record_type": "repository",
    "record_id": "12345",
    "record_revision": "b" * 40,
}
SELECTION = {
    "kind": "repository",
    "provider": "gitlab",
    "namespace": "example-namespace",
    "native_id": "45678",
    "connection_ref": {"kind": "managed_gitlab", "id": PRODUCT},
}


def reference(configuration="example-security", revision=9):
    return {**PROFILE_REF, "record_type": "l5_configuration", "record_id": configuration, "record_revision": str(revision)}


def digest(request):
    return hashlib.sha256(json.dumps(request, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def relationship(revision, change_id):
    source = {**PROFILE_REF, "project_id": SIBLING, "record_revision": change_id}
    target = {**source, "record_type": "project", "record_id": SIBLING}
    result = {
        "relationship_id": "example-sibling-relationship",
        "relationship_type": "product_project",
        "from_ref": source,
        "to_ref": target,
        "source_refs": [source, target],
        "valid_from": STAMP.isoformat().replace("+00:00", "Z"),
        "recorded_at": STAMP.isoformat().replace("+00:00", "Z"),
        "mapping_version": "profile-registry-1",
        "source_connection_id": "adp.profile",
        "relationship_revision": "1",
    }
    if revision == 54:
        result.update(relationship_revision="2", supersedes_revision="1", valid_to=result["recorded_at"])
    return result


@pytest.fixture
async def history():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as connection:
        await connection.run_sync(GatewayBase.metadata.create_all)
        await connection.run_sync(L5Base.metadata.create_all)
    async with async_sessionmaker(engine, expire_on_commit=False)() as db:
        product = Product(
            tenant_id=TENANT,
            id=PRODUCT,
            name="Example product",
            purpose="Example security review",
            intended_users=["Engineers"],
            owner_user_id=OWNER,
            starting_point="running_product",
            created_by=OWNER,
            revision=46,
            lifecycle_status="active",
        )
        project = Project(
            tenant_id=TENANT,
            id=PROJECT,
            name="Example project",
            owner_user_id=OWNER,
            configuration={
                "basic": {"repositories": [SOURCE]},
                "selected_capabilities": [
                    {"capability": "code_review", "ownership_mode": "managed", "configuration_ref": reference()},
                    {"capability": "threat_model", "ownership_mode": "managed", "configuration_ref": reference()},
                    {"capability": "dependency_upgrade", "ownership_mode": "managed", "configuration_ref": reference("example-transform", 2)},
                ],
            },
        )
        sibling = Project(tenant_id=TENANT, id=SIBLING, name="Example temporary project", owner_user_id=OWNER)
        active = ProductProjectBinding(
            tenant_id=TENANT,
            id="example-active-relationship",
            product_id=PRODUCT,
            project_id=PROJECT,
            relationship_revision=1,
            provenance={"actor_id": OWNER, "source": "direct_input"},
        )
        configuration = Configuration(
            tenant_id=TENANT,
            product_id=PRODUCT,
            project_id=PROJECT,
            service_id="security",
            configuration_id="example-security",
            owner_id=OWNER,
            relationship_revision="1",
            current_revision=13,
            handoff_state="linked",
        )
        transform = Configuration(
            tenant_id=TENANT,
            product_id=PRODUCT,
            project_id=PROJECT,
            service_id="transform",
            configuration_id="example-transform",
            owner_id=OWNER,
            relationship_revision="1",
            current_revision=3,
            handoff_state="linked",
        )
        versions = []
        for config, revisions, capabilities in [
            (configuration, [10, 11, 12, 13], ["code_review", "threat_model", "vulnerability_remediation"]),
            (transform, [3], ["dependency_upgrade"]),
        ]:
            for revision in revisions:
                versions.append(
                    ConfigurationVersion(
                        tenant_id=TENANT,
                        configuration_id=config.configuration_id,
                        revision=revision,
                        settings={"profile_ref": PROFILE_REF, "capabilities": capabilities, "source_refs": [SOURCE]},
                        inherited_fields=[],
                        gaps=[],
                        state="ready",
                        hash="a" * 64,
                    )
                )
        db.add_all([product, project, sibling, active, configuration, transform, *versions])
        await db.flush()
        snapshots, operations, changes = {}, {}, {}
        baseline = deepcopy(profile(product, project))
        selected = deepcopy(baseline)
        sibling_snapshot = deepcopy(profile(product, sibling))
        for revision in range(46, 58):
            selected["revision"] = sibling_snapshot["revision"] = revision
            scope = PROJECT
            paths, relationships, sources = [], [], []
            extra = {}
            snapshot = deepcopy(selected)
            if revision in [47, 48, 49, 55, 56]:
                op = "linkL5Configuration"
                linked_revision = {47: 10, 48: 11, 49: 12, 55: 13, 56: 3}[revision]
                config_id = "example-transform" if revision == 56 else "example-security"
                capabilities = ["dependency_upgrade"] if revision == 56 else ["code_review", "threat_model"]
                ref = reference(config_id, linked_revision)
                for entry in selected["configuration"]["selected_capabilities"]:
                    if entry["capability"] in capabilities:
                        entry["configuration_ref"] = deepcopy(ref)
                request = {
                    "product_id": PRODUCT,
                    "project_id": PROJECT,
                    "expected_revision": revision - 1,
                    "configuration_ref": ref,
                    "capabilities": capabilities,
                }
                receipt = {"revision": revision}
                paths = ["/project/configuration/selected_capabilities"]
                snapshot = {**deepcopy(selected), "scope_snapshots": {PROJECT: deepcopy(selected)}}
            elif revision in [50, 54]:
                op = "bindProject" if revision == 50 else "unbindProject"
                scope = SIBLING
                request = {"product_id": PRODUCT, "project_id": None if revision == 50 else SIBLING, "expected_revision": revision - 1}
                if revision == 50:
                    request["name"] = sibling.name
                snapshot = deepcopy(sibling_snapshot)
                receipt = {"revision": revision, "profile": deepcopy(snapshot if revision == 50 else selected)}
                paths = ["/project/binding"]
                relationships = [relationship(revision, f"change-{revision}")]
            elif revision in [51, 57]:
                op = "createBinding"
                scope = SIBLING if revision == 51 else PROJECT
                request = {"selection": SELECTION, "expected_revision": revision - 1}
                receipt = {"binding_id": "example-sibling-source" if revision == 51 else "example-unselected-source"}
                paths = ["/bindings"]
                snapshot = {**deepcopy(sibling_snapshot if revision == 51 else selected), "scope_snapshots": {PROJECT: deepcopy(selected)}}
            elif revision == 52:
                op, scope = "applySourceEnrichment", SIBLING
                request = {"operation_id": "example-discovery", "revision": 51, "session_id": "example-session"}
                extra = {"session_id": "example-session"}
                ref = {
                    **PROFILE_REF,
                    "project_id": SIBLING,
                    "source_connection_id": PRODUCT,
                    "record_id": SELECTION["native_id"],
                    "record_type": "repository",
                    "record_revision": "observation-sha256:" + "c" * 64,
                }
                proof = {
                    "state": "accepted",
                    "binding_id": "example-sibling-source",
                    "binding_generation": 1,
                    "coverage": "complete",
                    "field_map_version": "devlake-profile-v1",
                    "method": "connector",
                    "observed_at": "2026-01-01T00:00:00Z",
                    "paths": ["/configuration/basic/repositories"],
                    "revision_basis": "observation_only",
                    "source_refs": [ref],
                }
                sibling_snapshot["configuration"] = {"basic": {"repositories": [ref]}}
                sibling_snapshot["provenance"] = [proof]
                receipt = {"revision": revision, "coverage": "complete", "applied": [proof], "conflicts": [], "suggestions": []}
                snapshot = deepcopy(sibling_snapshot)
                paths, sources = ["/project/configuration"], [ref]
            elif revision == 53:
                op, scope = "unlinkBinding", SIBLING
                request = {"binding_id": "example-sibling-source"}
                receipt = {**request, "revision": revision}
                extra = {"binding_id": request["binding_id"], "binding_generation": 1, "expected_revision": 52}
                paths = ["/bindings"]
                snapshot = {**deepcopy(sibling_snapshot), "scope_snapshots": {PROJECT: deepcopy(selected)}}
            else:
                op, request, receipt = "updateProject", {}, {"revision": revision}
            hashed = dict(request)
            if op in {"createBinding", "unlinkBinding"}:
                hashed.update(product_id=PRODUCT, project_id=scope, expected_revision=revision - 1)
            operation = ProductOperation(
                tenant_id=TENANT,
                id=f"operation-{revision}",
                product_id=PRODUCT,
                project_id=scope,
                actor_id=OWNER,
                operation=op,
                key_hash=digest({"revision": revision}),
                request_hash=digest(hashed),
                state="succeeded",
                request=deepcopy(request),
                receipt=deepcopy(receipt),
                expires_at=STAMP + timedelta(days=1),
                **extra,
            )
            change = ProductChange(
                tenant_id=TENANT,
                id=f"change-{revision}",
                product_id=PRODUCT,
                project_id=scope,
                revision=revision,
                actor_id=OWNER,
                operation_id=operation.id,
                changed_paths=paths,
                snapshot=deepcopy(snapshot),
                relationship_versions=relationships,
                source_revisions=sources,
                recorded_at=STAMP,
            )
            operations[revision], changes[revision], snapshots[revision] = operation, change, deepcopy(selected)
            db.add_all([operation, change])
        product.revision, project.configuration = 57, deepcopy(selected["configuration"])
        binding = ProductSourceBinding(
            tenant_id=TENANT,
            id="example-unselected-source",
            project_id=PROJECT,
            kind="repository",
            provider="gitlab",
            managed_gitlab_product_id=PRODUCT,
            namespace=SELECTION["namespace"],
            native_id=SELECTION["native_id"],
            desired=deepcopy(SELECTION),
            generation=1,
            revision=57,
            status="healthy",
        )
        db.add(binding)
        await db.commit()
        yield SimpleNamespace(
            db=db,
            engine=engine,
            configuration=configuration,
            version=versions[3],
            product=product,
            project=project,
            active=active,
            binding=binding,
            operations=operations,
            changes=changes,
            snapshots=snapshots,
        )
    await engine.dispose()


async def check(history):
    return await current_profile_revision(history.db, history.configuration, history.version, profile(history.product, history.project))


@pytest.mark.asyncio
async def test_captured_shaped_chain_preserves_inputs_without_writes(history):
    before = deepcopy(
        [
            history.version.settings,
            history.version.hash,
            history.configuration.current_revision,
            [c.snapshot for c in history.changes.values()],
            [o.receipt for o in history.operations.values()],
        ]
    )
    statements = []

    def record(_connection, _cursor, statement, *_args):
        statements.append(statement)

    event.listen(history.engine.sync_engine, "before_cursor_execute", record)
    try:
        assert await check(history)
    finally:
        event.remove(history.engine.sync_engine, "before_cursor_execute", record)
    assert all(statement.lstrip().upper().startswith("SELECT") for statement in statements)
    assert not history.db.dirty and not history.db.new and not history.db.deleted
    assert before == [
        history.version.settings,
        history.version.hash,
        history.configuration.current_revision,
        [c.snapshot for c in history.changes.values()],
        [o.receipt for o in history.operations.values()],
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "boundary",
    [
        "missing_original",
        "original_change_schema",
        "intermediate_change_schema",
        "duplicate_unlink",
        "enrichment_after_unlink",
        "duplicate_create",
        "missing_intermediate",
        "missing_operation",
        "unknown_operation",
        "failed_operation",
        "actor_mismatch",
        "request_digest",
        "receipt_revision",
        "link_configuration",
        "link_version",
        "link_capabilities",
        "link_actor",
        "missing_selected_scope",
        "malformed_scope",
        "malformed_snapshot",
        "conflicting_selected_snapshot",
        "global_metadata",
        "global_owner",
        "global_profile",
        "global_delivery_home",
        "unknown_root_field",
        "selected_source",
        "selected_governance",
        "selected_environment",
        "selected_capability",
        "current_source",
        "current_owner",
        "current_profile",
        "current_archive",
        "project_archive",
        "relationship_revision",
        "relationship_closed",
        "sibling_relationship_identity",
        "sibling_relationship_revision",
        "sibling_relationship_source",
        "sibling_receipt_profile",
        "sibling_binding_identity",
        "sibling_unlink_generation",
        "enrichment_source",
        "enrichment_session",
        "enrichment_receipt",
        "enrichment_malformed",
        "enrichment_selected_project",
        "binding_receipt",
        "binding_connection",
        "binding_desired",
        "binding_generation",
        "binding_unlinked",
        "added_source_selected",
        "added_document_selected",
        "added_profile_source_selected",
    ],
)
async def test_ambiguous_or_meaningful_changes_remain_stale(history, boundary):
    h = history
    if boundary == "missing_original":
        await h.db.delete(h.changes[46])
    elif boundary in {"original_change_schema", "intermediate_change_schema"}:
        h.changes[46 if boundary == "original_change_schema" else 52].schema_version = "future-schema"
    elif boundary in {"duplicate_unlink", "enrichment_after_unlink", "duplicate_create"}:
        # A second syntactically valid transition must not reuse consumed proof.
        target = 52 if boundary == "duplicate_create" else 54
        source = {"duplicate_unlink": 53, "enrichment_after_unlink": 52, "duplicate_create": 51}[boundary]
        operation, change = h.operations[target], h.changes[target]
        prior = h.operations[source]
        operation.operation, operation.request, operation.receipt = prior.operation, deepcopy(prior.request), deepcopy(prior.receipt)
        operation.session_id, operation.binding_id, operation.binding_generation = prior.session_id, prior.binding_id, prior.binding_generation
        operation.expected_revision = target - 1 if boundary == "duplicate_unlink" else None
        if "revision" in operation.request:
            operation.request["revision"] = target - 1
        if "expected_revision" in operation.request:
            operation.request["expected_revision"] = target - 1
        if "revision" in operation.receipt:
            operation.receipt["revision"] = target
        hashed = dict(operation.request)
        if boundary != "enrichment_after_unlink":
            hashed.update(product_id=PRODUCT, project_id=SIBLING, expected_revision=target - 1)
        operation.request_hash = digest(hashed)
        change.changed_paths, change.relationship_versions = deepcopy(h.changes[source].changed_paths), []
        change.source_revisions = deepcopy(h.changes[source].source_revisions)
        snapshot = deepcopy(h.changes[source].snapshot)
        snapshot["revision"] = target
        if "scope_snapshots" in snapshot:
            snapshot["scope_snapshots"][PROJECT] = deepcopy(h.snapshots[target])
        change.snapshot = snapshot
    elif boundary == "missing_intermediate":
        await h.db.delete(h.changes[52])
    elif boundary == "missing_operation":
        await h.db.delete(h.operations[52])
    elif boundary == "unknown_operation":
        h.operations[52].operation = "updateProject"
    elif boundary == "failed_operation":
        h.operations[52].state = "failed"
    elif boundary == "actor_mismatch":
        h.operations[52].actor_id = "another-owner"
    elif boundary == "request_digest":
        h.operations[51].request_hash = "0" * 64
    elif boundary == "receipt_revision":
        h.operations[55].receipt = {"revision": 56}
    elif boundary.startswith("link_"):
        operation = h.operations[55]
        request = deepcopy(operation.request)
        if boundary == "link_configuration":
            request["configuration_ref"]["record_id"] = "unknown-configuration"
        elif boundary == "link_version":
            request["configuration_ref"]["record_revision"] = "999"
        elif boundary == "link_capabilities":
            request["capabilities"] = ["code_review"]
        else:
            operation.actor_id = h.changes[55].actor_id = "another-owner"
        operation.request, operation.request_hash = request, digest(request)
    elif boundary == "conflicting_selected_snapshot":
        snapshot = deepcopy(h.changes[57].snapshot)
        snapshot["configuration"]["basic"]["repositories"] = []
        h.changes[57].snapshot = snapshot
    elif boundary in {"missing_selected_scope", "malformed_scope", "malformed_snapshot", "unknown_root_field"}:
        snapshot = deepcopy(h.changes[52].snapshot)
        if boundary == "missing_selected_scope":
            snapshot["scope_snapshots"] = {SIBLING: deepcopy(snapshot)}
        elif boundary == "malformed_scope":
            snapshot["scope_snapshots"] = []
        elif boundary == "malformed_snapshot":
            snapshot = {}
        else:
            snapshot["future_global_input"] = {"classification": "restricted"}
        h.changes[52].snapshot = snapshot
    elif boundary.startswith("global_"):
        snapshot = deepcopy(h.changes[52].snapshot)
        if boundary == "global_metadata":
            snapshot["product"]["purpose"] = "Changed temporarily"
        elif boundary == "global_owner":
            snapshot["product"]["owner_ref"]["id"] = "another-owner"
        elif boundary == "global_profile":
            snapshot["profile_configuration"] = {"classification": "restricted"}
        else:
            snapshot["delivery_home_repository"] = {"repository_id": 98765}
        h.changes[52].snapshot = snapshot
    elif boundary.startswith("selected_"):
        snapshot = deepcopy(h.changes[51].snapshot)
        configuration = snapshot["scope_snapshots"][PROJECT]["configuration"]
        if boundary == "selected_source":
            configuration["basic"]["repositories"][0]["record_revision"] = "f" * 40
        elif boundary == "selected_capability":
            configuration["selected_capabilities"].pop()
        else:
            configuration[boundary] = {"changed": True}
        h.changes[51].snapshot = snapshot
    elif boundary.startswith("current_") or boundary == "project_archive":
        if boundary == "current_source":
            configuration = deepcopy(h.project.configuration)
            configuration["basic"]["repositories"][0]["record_revision"] = "e" * 40
            h.project.configuration = configuration
        elif boundary == "current_owner":
            h.product.owner_user_id = "another-owner"
        elif boundary == "current_profile":
            h.product.profile_configuration = {"classification": "restricted"}
        elif boundary == "project_archive":
            h.project.archived_at = STAMP
        else:
            h.product.archived_at = STAMP
    elif boundary.startswith("relationship_"):
        if boundary == "relationship_revision":
            h.active.relationship_revision = 2
        else:
            h.active.valid_to = h.active.valid_from + timedelta(seconds=1)
    elif boundary.startswith("sibling_relationship_"):
        relationships = deepcopy(h.changes[54].relationship_versions)
        field = {
            "sibling_relationship_identity": "relationship_id",
            "sibling_relationship_revision": "supersedes_revision",
            "sibling_relationship_source": "source_connection_id",
        }[boundary]
        relationships[0][field] = "another-value"
        h.changes[54].relationship_versions = relationships
    elif boundary == "sibling_receipt_profile":
        receipt = deepcopy(h.operations[54].receipt)
        receipt["profile"]["configuration"]["basic"]["repositories"] = []
        h.operations[54].receipt = receipt
    elif boundary == "sibling_binding_identity":
        h.operations[51].receipt = {"binding_id": "another-binding"}
    elif boundary == "sibling_unlink_generation":
        h.operations[53].binding_generation = 3
    elif boundary.startswith("enrichment_"):
        operation, change = h.operations[52], h.changes[52]
        receipt = deepcopy(operation.receipt)
        if boundary == "enrichment_source":
            change.source_revisions = []
        elif boundary == "enrichment_session":
            operation.session_id = "another-session"
        elif boundary == "enrichment_receipt":
            receipt["applied"][0]["source_refs"][0]["project_id"] = PROJECT
        elif boundary == "enrichment_malformed":
            receipt["applied"][0]["source_refs"] = "invalid"
        else:
            operation.project_id = change.project_id = PROJECT
            change.snapshot = deepcopy(h.snapshots[52])
        operation.receipt = receipt
    elif boundary.startswith("binding_"):
        if boundary == "binding_receipt":
            h.operations[57].receipt = {"binding_id": "another-binding"}
        elif boundary == "binding_connection":
            h.binding.managed_gitlab_product_id = "another-product"
        elif boundary == "binding_desired":
            h.binding.desired = {**SELECTION, "native_id": "98765"}
        elif boundary == "binding_generation":
            h.binding.generation = 2
        else:
            h.binding.status, h.binding.unlinked_at = "unlinked", STAMP
    else:
        source = {**SOURCE, "source_connection_id": PRODUCT, "record_id": SELECTION["native_id"]}
        if boundary == "added_document_selected":
            source.update(record_type="document", record_id=SELECTION["native_id"] + ":README.md")
        if boundary == "added_profile_source_selected":
            # Preserve snapshot and raw equality so only selected-source proof rejects it.
            for change in h.changes.values():
                snapshot = deepcopy(change.snapshot)
                if snapshot["project_id"] == PROJECT:
                    snapshot["configuration"]["basic"]["repositories"].append(source)
                if PROJECT in snapshot.get("scope_snapshots", {}):
                    snapshot["scope_snapshots"][PROJECT]["configuration"]["basic"]["repositories"].append(source)
                change.snapshot = snapshot
            configuration = deepcopy(h.project.configuration)
            configuration["basic"]["repositories"].append(source)
            h.project.configuration = configuration
        else:
            h.version.settings = {**h.version.settings, "source_refs": [SOURCE, source]}
    await h.db.commit()
    assert await check(h) is False, boundary
