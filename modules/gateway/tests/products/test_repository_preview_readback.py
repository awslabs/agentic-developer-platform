"""A lost repository confirmation can be located without replaying its write."""

import json
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator

from src.products.models import ProductOperation
from tests.products.test_i01 import HEADERS, REQUEST
from tests.products.test_i08_api import mutation


@pytest.fixture
async def linked_preview(test_client, db_session, source_member):
    created = await test_client.post("/v1/products", json=REQUEST, headers=HEADERS)
    assert created.status_code == 201
    product_id, project_id = created.json()["product_id"], created.json()["project_id"]
    root = f"/v1/products/{product_id}/projects/{project_id}"
    response = await test_client.post(root + "/onboarding-sessions", json={}, headers=mutation(1, "preview_readback_session"))
    assert response.status_code == 201
    session_id = response.json()["id"]
    reference = {
        "tenant_id": source_member.org_id,
        "project_id": project_id,
        "source_connection_id": "installation-owned",
        "record_type": "repository",
        "record_id": "42",
        "record_revision": "a" * 40,
    }
    plan = {
        "connection_ref": {"kind": "github_installation", "id": "installation-owned"},
        "owner_native_id": "27",
        "name": "owned-repository",
        "visibility": "private",
        "template_ref": reference,
        "protections_ref": {**reference, "record_type": "repository_protections"},
        "confirmed": False,
    }
    common = {
        "tenant_id": source_member.org_id,
        "product_id": product_id,
        "project_id": project_id,
        "session_id": session_id,
        "actor_id": source_member.user_id,
        "expected_revision": 1,
        "state": "succeeded",
        "expires_at": datetime.now(UTC) + timedelta(days=1),
    }
    preview = ProductOperation(
        **common,
        id="preview-owned",
        operation="repositoryPreview",
        key_hash="b" * 64,
        request_hash="c" * 64,
        request={"product_id": product_id, "project_id": project_id, "session_id": session_id, "plan": plan},
        provider_operation_id="handoff-owned",
    )
    handoff = ProductOperation(
        **common,
        id="handoff-owned",
        operation="startHandoff",
        key_hash="d" * 64,
        request_hash="e" * 64,
        request={"request": {"target": "repository_create", "preview_id": preview.id, "repository_plan": {**plan, "confirmed": True}}},
        provider_operation_id="91",
    )
    db_session.add_all((preview, handoff))
    await db_session.commit()
    return root, preview, handoff


async def test_preview_readback_returns_local_handoff_identity(linked_preview, test_client):
    root, preview, handoff = linked_preview
    response = await test_client.get(root + "/operations/" + preview.id)
    assert response.status_code == 200, response.text
    assert response.json()["handoff_operation_id"] == handoff.id
    assert response.json()["handoff_operation_id"] != handoff.provider_operation_id
    assert response.json()["repository_plan"]["confirmed"] is False
    assert "peer_receipt" not in response.json()
    schema = json.loads((Path(__file__).resolve().parents[4] / "docs/product-onboarding/design/schemas.json").read_text())
    Draft202012Validator({"$ref": "#/$defs/Operation", "$defs": schema["$defs"]}).validate(response.json())


@pytest.mark.parametrize(
    "change", ("actor_id", "product_id", "project_id", "session_id", "expected_revision", "preview_id", "repository_plan", "missing")
)
async def test_preview_readback_refuses_a_mismatched_committed_link(linked_preview, test_client, db_session, change):
    root, preview, handoff = linked_preview
    if change == "missing":
        preview.provider_operation_id = "missing-handoff"
    elif change in ("preview_id", "repository_plan"):
        body = deepcopy(handoff.request)
        body["request"][change] = "different" if change == "preview_id" else {**body["request"][change], "name": "another-repository"}
        handoff.request = body
    else:
        setattr(handoff, change, 2 if change == "expected_revision" else "different")
    await db_session.commit()
    response = await test_client.get(root + "/operations/" + preview.id)
    assert response.status_code == 409, response.text
    assert response.json()["detail"]["code"] == "effect_identity_conflict"


async def test_preview_readback_requires_current_scope_and_initiator(linked_preview, test_client, db_session):
    root, preview, _ = linked_preview
    preview.actor_id = "another-actor"
    await db_session.commit()
    assert (await test_client.get(root + "/operations/" + preview.id)).status_code == 404
    assert (await test_client.get(root.replace(preview.product_id, "another-product") + "/operations/" + preview.id)).status_code == 404
