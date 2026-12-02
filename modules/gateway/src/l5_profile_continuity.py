"""Read-only proof that unrelated Product revisions preserved L5 inputs.

Historical API projections include live source overlays, so they cannot prove
this. Replay the narrowly supported operations against raw retained snapshots,
then compare to raw current Product/Project rows. Never refresh a configuration
or amend an execution's retained consent to make an old revision current.
"""

import hashlib
import json
from copy import deepcopy
from datetime import UTC

from l5_services.profile_handoff import configuration_patch
from sqlalchemy import select

from src.products.models import Product, ProductChange, ProductProjectBinding, ProductSourceBinding, Project

GLOBAL_FIELDS = {
    "schema_version",
    "tenant_id",
    "product_id",
    "product",
    "delivery_home_repository",
    "delivery_home_implied",
    "product_provenance",
    "profile_configuration",
    "context_status",
    "peer_availability",
}
PROJECT_FIELDS = {"project_id", "project", "configuration", "provenance", "progress"}
PROFILE_FIELDS = GLOBAL_FIELDS | PROJECT_FIELDS | {"revision"}


def _globals(snapshot):
    return {key: value for key, value in snapshot.items() if key not in PROJECT_FIELDS | {"revision", "scope_snapshots"}}


def _selected(snapshot, project_id):
    if not isinstance(snapshot, dict):
        return None
    if "scope_snapshots" in snapshot:
        scopes = snapshot["scope_snapshots"]
        return scopes.get(project_id) if isinstance(scopes, dict) else None
    return snapshot if snapshot.get("project_id") == project_id else None


def _scoped(snapshot, tenant, product, project, revision):
    return (
        isinstance(snapshot, dict)
        and PROFILE_FIELDS <= set(snapshot)
        and set(snapshot) <= PROFILE_FIELDS | {"scope_snapshots", "archived_at"}
        and snapshot.get("schema_version") == "1.0"
        and snapshot.get("tenant_id") == tenant
        and snapshot.get("product_id") == product
        and snapshot.get("project_id") == project
        and snapshot.get("revision") == revision
        and isinstance(snapshot.get("product"), dict)
        and isinstance(snapshot.get("configuration"), dict)
        and isinstance(snapshot.get("project"), dict)
        and isinstance(snapshot.get("provenance"), list)
        and isinstance(snapshot.get("product_provenance"), list)
        and snapshot["project"].get("tenant_id") == tenant
        and snapshot["project"].get("id") == project
    )


def _references(value, connection, native_id):
    if isinstance(value, dict):
        record = value.get("record_id")
        if value.get("source_connection_id") == connection and isinstance(record, str):
            if record == native_id or record.startswith(native_id + ":"):
                return True
        return any(_references(item, connection, native_id) for item in value.values())
    return isinstance(value, list) and any(_references(item, connection, native_id) for item in value)


def _request_digest(operation, change):
    body = dict(operation.request)
    if operation.operation in {"createBinding", "unlinkBinding"}:
        body.update(product_id=change.product_id, project_id=change.project_id, expected_revision=change.revision - 1)
    return hashlib.sha256(json.dumps(body, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _relationship_change(operation, change, relationships):
    request, receipt = operation.request, operation.receipt
    rows = change.relationship_versions
    if (
        request.get("expected_revision") != change.revision - 1
        or receipt.get("revision") != change.revision
        or request.get("product_id") != change.product_id
        or set(receipt) != {"revision", "profile"}
        or not isinstance(receipt.get("profile"), dict)
        or not isinstance(rows, list)
        or len(rows) != 1
        or not isinstance(rows[0], dict)
    ):
        return False
    row = rows[0]
    fields = {
        "relationship_id",
        "relationship_type",
        "from_ref",
        "to_ref",
        "valid_from",
        "recorded_at",
        "mapping_version",
        "source_refs",
        "source_connection_id",
        "relationship_revision",
    }
    if set(row) != fields | ({"valid_to", "supersedes_revision"} if operation.operation == "unbindProject" else set()):
        return False
    source = {
        "tenant_id": change.tenant_id,
        "project_id": change.project_id,
        "source_connection_id": "adp.profile",
        "record_type": "product",
        "record_id": change.product_id,
        "record_revision": change.id,
    }
    target = {**source, "record_type": "project", "record_id": change.project_id}
    if (
        row.get("relationship_type") != "product_project"
        or row.get("source_connection_id") != "adp.profile"
        or row.get("from_ref") != source
        or row.get("to_ref") != target
        or row.get("source_refs") != [source, target]
        or not isinstance(row.get("relationship_id"), str)
        or not row["relationship_id"]
        or row.get("mapping_version") != "profile-registry-1"
        or row.get("recorded_at") != change.recorded_at.replace(tzinfo=UTC).isoformat().replace("+00:00", "Z")
    ):
        return False
    if operation.operation == "bindProject":
        valid = (
            {"expected_revision", "product_id", "project_id"} <= set(request) <= {"expected_revision", "product_id", "project_id", "name"}
            and request.get("project_id") in (None, change.project_id)
            and not row.get("valid_to")
            and (request["project_id"] is not None or request.get("name") == change.snapshot["project"].get("name"))
            and receipt["profile"] == change.snapshot
            and row.get("relationship_revision") == "1"
            and row.get("valid_from") == row["recorded_at"]
            and "supersedes_revision" not in row
            and change.project_id not in relationships
        )
        if valid:
            relationships[change.project_id] = row
        return valid
    previous = relationships.get(change.project_id)
    valid = bool(previous) and (
        set(request) == {"expected_revision", "product_id", "project_id"}
        and request["project_id"] == change.project_id
        and bool(row.get("valid_to"))
        and receipt["profile"].get("project_id") != change.project_id
        and row.get("relationship_id") == previous["relationship_id"]
        and row.get("valid_from") == previous["valid_from"]
        and row.get("valid_to") == row["recorded_at"]
        and row.get("relationship_revision") == "2"
        and row.get("supersedes_revision") == "1"
    )
    if valid:
        relationships.pop(change.project_id)
    return valid


async def _side_transition(db, configuration, version, operation, change, previous, selected, relationships, created):
    """Each supported operation has its own scope and durable receipt proof."""
    request, receipt = operation.request, operation.receipt
    sibling = change.project_id != configuration.project_id
    if operation.actor_id != configuration.owner_id:
        return False
    if operation.operation in {"bindProject", "unbindProject"}:
        return sibling and change.changed_paths == ["/project/binding"] and _relationship_change(operation, change, relationships)
    if operation.operation == "applySourceEnrichment":
        applied = receipt.get("applied")
        if not (
            sibling
            and change.changed_paths == ["/project/configuration"]
            and set(request) == {"operation_id", "revision", "session_id"}
            and bool(request["operation_id"])
            and bool(request["session_id"])
            and request["revision"] == change.revision - 1
            and operation.session_id == request["session_id"]
            and set(receipt) == {"revision", "coverage", "conflicts", "suggestions", "applied"}
            and receipt.get("revision") == change.revision
            and receipt.get("coverage") == "complete"
            and receipt.get("conflicts") == []
            and receipt.get("suggestions") == []
            and isinstance(applied, list)
            and bool(applied)
        ):
            return False
        sources = []
        for item in applied:
            if (
                not isinstance(item, dict)
                or not isinstance(item.get("binding_id"), str)
                or not isinstance(item.get("source_refs"), list)
                or len(item["source_refs"]) != 1
            ):
                return False
            selection = created.get((change.project_id, item.get("binding_id")))
            ref = item["source_refs"][0]
            if (
                selection is None
                or not isinstance(ref, dict)
                or item.get("state") != "accepted"
                or item.get("binding_generation") != 1
                or item.get("paths") != ["/configuration/basic/repositories"]
                or item.get("coverage") != "complete"
                or item.get("method") != "connector"
                or item.get("revision_basis") != "observation_only"
                or ref.get("tenant_id") != change.tenant_id
                or ref.get("project_id") != change.project_id
                or ref.get("source_connection_id") != selection["connection_ref"]["id"]
                or ref.get("record_type") != "repository"
                or ref.get("record_id") != selection["native_id"]
                or not isinstance(ref.get("record_revision"), str)
                or not ref["record_revision"]
                or item not in change.snapshot["provenance"]
            ):
                return False
            sources.append(ref)
        return change.source_revisions == sources
    # Both source-binding routes retain all active project snapshots. Missing
    # selected-project evidence is not permission to infer a harmless change.
    if selected is None or change.changed_paths != ["/bindings"]:
        return False
    if operation.operation == "unlinkBinding":
        valid = (
            sibling
            and set(request) == {"binding_id"}
            and isinstance(request["binding_id"], str)
            and bool(request["binding_id"])
            and operation.binding_id == request["binding_id"]
            and operation.expected_revision == change.revision - 1
            and operation.binding_generation == 1
            and (change.project_id, request["binding_id"]) in created
            and receipt == {"binding_id": request["binding_id"], "revision": change.revision}
        )
        if valid:
            created.pop((change.project_id, request["binding_id"]))
        return valid
    if operation.operation != "createBinding":
        return False
    selection = request.get("selection")
    if (
        set(request) != {"expected_revision", "selection"}
        or request["expected_revision"] != change.revision - 1
        or not isinstance(selection, dict)
        or selection.get("kind") != "repository"
        or not isinstance(selection.get("connection_ref"), dict)
        or not isinstance(selection.get("native_id"), str)
        or set(selection["connection_ref"]) != {"kind", "id"}
        or not selection["connection_ref"].get("id")
        or set(receipt) != {"binding_id"}
        or not isinstance(receipt["binding_id"], str)
        or not receipt["binding_id"]
    ):
        return False
    if sibling:
        if (change.project_id, receipt["binding_id"]) in created:
            return False
        created[(change.project_id, receipt["binding_id"])] = selection
        return True
    binding = await db.get(ProductSourceBinding, (change.tenant_id, receipt["binding_id"]), populate_existing=True)
    if (
        binding is None
        or binding.project_id != configuration.project_id
        or binding.kind != "repository"
        or binding.desired != selection
        or binding.provider != selection.get("provider")
        or binding.native_id != selection.get("native_id")
        or binding.namespace != selection.get("namespace")
        or binding.generation != 1
        or binding.unlinked_at is not None
        or binding.status not in {"healthy", "degraded"}
    ):
        return False
    connection = binding.installation_id or binding.credential_id or binding.managed_gitlab_product_id
    connection_kind = "github_installation" if binding.installation_id else "credential" if binding.credential_id else "managed_gitlab"
    return (
        binding.revision == change.revision
        and selection["connection_ref"] == {"id": connection, "kind": connection_kind}
        and bool(connection and binding.native_id)
        and not _references([previous, version.settings], connection, binding.native_id)
    )


async def unchanged_profile_inputs(db, configuration, version, current, rows, verify_links):
    from src.products.routes import profile as raw_profile

    saved = int(version.settings["profile_ref"]["record_revision"])
    revision = current["revision"]
    if not 0 < revision - saved <= 128 or len(rows) != revision - saved:
        return False
    tenant, product_id, project_id = configuration.tenant_id, configuration.product_id, configuration.project_id
    original = await db.scalar(
        select(ProductChange)
        .where(
            ProductChange.tenant_id == tenant,
            ProductChange.product_id == product_id,
            ProductChange.revision == saved,
        )
        .execution_options(populate_existing=True)
    )
    expected = _selected(original.snapshot, project_id) if original is not None else None
    if original is None or original.schema_version != "1.0" or not _scoped(expected, tenant, product_id, project_id, saved):
        return False
    expected = deepcopy(expected)
    relationships, created = {}, {}
    for number, (operation, change) in enumerate(rows, start=saved + 1):
        if (
            change.revision != number
            or change.schema_version != "1.0"
            or change.tenant_id != tenant
            or change.product_id != product_id
            or operation.tenant_id != tenant
            or operation.product_id != product_id
            or operation.id != change.operation_id
            or operation.project_id != change.project_id
            or not change.project_id
            or operation.actor_id != change.actor_id
            or operation.state != "succeeded"
            or not isinstance(operation.request, dict)
            or not isinstance(operation.receipt, dict)
            or operation.request_hash != _request_digest(operation, change)
            or not _scoped(change.snapshot, tenant, product_id, change.project_id, number)
            or _globals(change.snapshot) != _globals(expected)
        ):
            return False
        selected = _selected(change.snapshot, project_id)
        if "scope_snapshots" in change.snapshot and selected is None:
            return False
        if change.project_id == project_id and selected != {key: value for key, value in change.snapshot.items() if key != "scope_snapshots"}:
            return False
        if selected is not None and not _scoped(selected, tenant, product_id, project_id, number):
            return False
        if operation.operation == "linkL5Configuration":
            if not await verify_links(db, configuration, [(operation, change)], number - 1):
                return False
            if change.project_id == project_id:
                try:
                    patch = configuration_patch(expected, operation.request["configuration_ref"], operation.request["capabilities"], number - 1)
                except (KeyError, TypeError, ValueError):
                    return False
                if patch is None or selected is None:
                    return False
                expected.update(patch)
        elif not await _side_transition(db, configuration, version, operation, change, expected, selected, relationships, created):
            return False
        expected["revision"] = number
        if selected is not None and selected != expected:
            return False
        if operation.operation in {"bindProject", "unbindProject"}:
            receipt_profile = operation.receipt["profile"]
            if (
                not _scoped(receipt_profile, tenant, product_id, receipt_profile.get("project_id"), number)
                or _globals(receipt_profile) != _globals(expected)
                or receipt_profile.get("project_id") == project_id
                and receipt_profile != expected
            ):
                return False
    product = await db.get(Product, (tenant, product_id), populate_existing=True)
    project = await db.get(Project, (tenant, project_id), populate_existing=True)
    relationship = (
        await db.scalars(
            select(ProductProjectBinding)
            .where(
                ProductProjectBinding.tenant_id == tenant,
                ProductProjectBinding.product_id == product_id,
                ProductProjectBinding.project_id == project_id,
                ProductProjectBinding.valid_to.is_(None),
            )
            .execution_options(populate_existing=True)
        )
    ).all()
    return (
        product is not None
        and project is not None
        and product.archived_at is None
        and project.archived_at is None
        and len(relationship) == 1
        and str(relationship[0].relationship_revision) == configuration.relationship_revision
        and raw_profile(product, project) == expected
        and current.get("configuration") == expected["configuration"]
    )
