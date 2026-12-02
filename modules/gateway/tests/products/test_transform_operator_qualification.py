"""Normal operator admission, replay and broker fences; all provider evidence is synthetic."""

import io
import json
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException
from l5_services.adapters.transform import isolation_probe
from l5_services.adapters.transform.qualification_candidate import CONTROLS, digest
from l5_services.models.setup import BindingOperation, SetupIntent, SetupWork
from sqlalchemy import select

from src import l5_transform_qualification as candidate
from src.internal.l5_credential_routes import CredentialSessionRequest
from src.internal.l5_transform_qualification_work import verify_candidate_work
from tests.products.test_transform_backend import transform_gateway  # noqa: F401


@pytest.fixture
async def operator_candidate(transform_gateway, monkeypatch, source_member):  # noqa: F811
    source_member.is_admin = True
    scenario = transform_gateway
    image = "registry/example@sha256:" + "b" * 64
    record = {
        "schema": "transform-operator-candidate/v1",
        "native_qualified": False,
        "scope": scenario.records[0]["scope"],
        "operator_ids": [source_member.user_id],
        "expires_at": (datetime.now(UTC) + timedelta(hours=1)).isoformat(),
        "pins": {"provider_image": image, "check_image": image, "node_name": "node-a", "node_uid": "d" * 36, "isolation_sha256": "e" * 64},
        "transform_test_policy": scenario.records[0]["transform_test_policy"],
    }
    monkeypatch.setattr(candidate, "installed_candidate", AsyncMock(return_value=record))
    monkeypatch.setenv(
        "L5_TRANSFORM_OPERATOR_CANDIDATE_REF", json.dumps({"bucket": "private", "key": "candidate", "version": "version-a", "sha256": "c" * 64})
    )
    monkeypatch.setattr("src.internal.l5_transform_qualification_work.installed_candidate", AsyncMock(return_value=record))
    body = {"configuration_revision": 1, "source_ref": scenario.body["sources"][0], "agent_minutes": 1, "deadline_seconds": 240, "max_cost": "1"}
    headers = {"Idempotency-Key": "transform-candidate-0001", "If-Match": '"' + "e" * 64 + '"'}
    return scenario, record, body, headers


async def test_operator_admission_is_durable_and_distinct_from_normal_run(operator_candidate, test_client, db_session):
    scenario, installed, body, headers = operator_candidate
    response = await test_client.post(scenario.path + "/operator-qualification", json=body, headers=headers)
    assert response.status_code == 202, response.text
    replay = await test_client.post(scenario.path + "/operator-qualification", json=body, headers=headers)
    assert replay.status_code == 202 and replay.json()["operation_id"] == response.json()["operation_id"]
    assert scenario.captures == []
    intent = await db_session.get(SetupIntent, (scenario.template.tenant_id, response.json()["operation_id"]))
    assert intent.request["qualified"] is False and intent.request["action"] == "qualify_transform"
    assert len((await db_session.scalars(select(SetupWork).where(SetupWork.operation_id == intent.operation_id))).all()) == 1
    changed = await test_client.post(scenario.path + "/operator-qualification", json={**body, "agent_minutes": 2}, headers=headers)
    assert changed.status_code == 409
    new_key = await test_client.post(
        scenario.path + "/operator-qualification", json=body, headers={**headers, "Idempotency-Key": "transform-candidate-0002"}
    )
    assert new_key.status_code == 409 and new_key.json()["detail"]["operation_id"] == intent.operation_id
    observed = await test_client.get(scenario.path + "/operator-qualification/" + intent.operation_id)
    assert observed.status_code == 200 and observed.json()["normal_run_admitted"] is False
    assert observed.json()["installed_candidate_sha256"] == digest(installed)
    assert observed.json()["installed_candidate_ref_sha256"] == digest(
        {"bucket": "private", "key": "candidate", "version": "version-a", "sha256": "c" * 64}
    )
    from l5_services.workers.transform_candidate_dispatch import REQUEST_KEY, request_from_observation

    dispatch = request_from_observation(observed.json())
    assert dispatch == {
        REQUEST_KEY: {
            "tenant_id": intent.tenant_id,
            "product_id": intent.product_id,
            "project_id": intent.project_id,
            "operation_id": intent.operation_id,
            "request_sha256": digest(intent.request),
        }
    }


@pytest.mark.parametrize("changed", ["record", "reference"])
async def test_owner_observation_binds_current_installation_without_rewriting_original_selection(
    operator_candidate, test_client, monkeypatch, changed
):
    scenario, installed, body, headers = operator_candidate
    response = await test_client.post(scenario.path + "/operator-qualification", json=body, headers=headers)
    assert response.status_code == 202
    path = scenario.path + "/operator-qualification/" + response.json()["operation_id"]
    original = (await test_client.get(path)).json()
    if changed == "record":
        installed["expires_at"] = (datetime.now(UTC) + timedelta(hours=2)).isoformat()
    else:
        monkeypatch.setenv(
            "L5_TRANSFORM_OPERATOR_CANDIDATE_REF", json.dumps({"bucket": "private", "key": "candidate", "version": "version-b", "sha256": "c" * 64})
        )
    current = (await test_client.get(path)).json()
    field = "installed_candidate_sha256" if changed == "record" else "installed_candidate_ref_sha256"
    assert current[field] != original[field]
    assert current["selection"] == original["selection"]
    assert current["qualified"] is False and current["normal_run_admitted"] is False


@pytest.mark.parametrize("terminal,changed_pins,expected", [(False, True, 409), (True, False, 409), (True, True, 202)])
async def test_new_candidate_requires_original_terminal_proof_and_changed_selection(
    operator_candidate, test_client, db_session, terminal, changed_pins, expected
):
    scenario, installed, body, headers = operator_candidate
    response = await test_client.post(scenario.path + "/operator-qualification", json=body, headers=headers)
    assert response.status_code == 202, response.text
    operation = await db_session.get(BindingOperation, (scenario.template.tenant_id, response.json()["operation_id"]))
    operation.state = "succeeded"
    operation.readback_ref = {"terminal_observed": terminal}
    await db_session.commit()
    if changed_pins:
        installed["pins"] = {**installed["pins"], "node_uid": "f" * 36}
    response = await test_client.post(
        scenario.path + "/operator-qualification", json=body, headers={**headers, "Idempotency-Key": "transform-candidate-new-pins"}
    )
    assert response.status_code == expected, response.text


@pytest.mark.parametrize("changed", ["operator", "scope", "source", "budget", "revision", "grant"])
async def test_candidate_admission_denials_create_no_work(operator_candidate, test_client, db_session, changed):
    scenario, installed, body, headers = operator_candidate
    body = deepcopy(body)
    if changed == "operator":
        installed["operator_ids"] = ["another-owner"]
    elif changed == "scope":
        installed["scope"] = {**installed["scope"], "product_id": "foreign"}
    elif changed == "source":
        body["source_ref"]["record_revision"] = "f" * 40
    elif changed == "budget":
        body["max_cost"] = "11"
    elif changed == "revision":
        body["configuration_revision"] = 2
    else:
        scenario.template.revoked_at = datetime.now(UTC)
        await db_session.commit()
    response = await test_client.post(scenario.path + "/operator-qualification", json=body, headers=headers)
    assert response.status_code in {403, 404, 409, 412, 422}, response.text
    assert (await db_session.scalars(select(SetupIntent))).all() == []


@pytest.mark.parametrize("changed", [None, "fence", "owner", "deadline", "connection", "grant", "pins"])
async def test_candidate_broker_revalidates_original_scope_and_deadline(operator_candidate, test_client, db_session, changed):
    scenario, installed, body, headers = operator_candidate
    response = await test_client.post(scenario.path + "/operator-qualification", json=body, headers=headers)
    assert response.status_code == 202, response.text
    operation_id = response.json()["operation_id"]
    work = await db_session.scalar(select(SetupWork).where(SetupWork.operation_id == operation_id))
    work.lease_owner, work.fence, work.lease_until = "lease-owner", 1, datetime.now(UTC) + timedelta(minutes=5)
    await db_session.commit()
    request = CredentialSessionRequest(
        delegation_id=scenario.template.id,
        delegation_revision=scenario.template.revision,
        operation_id=operation_id,
        attempt_id=work.work_id,
        lease_owner="lease-owner",
        lease_fence=1,
        connection_ref={**scenario.binding.connection_ref, "record_type": "credential"},
    )
    if changed == "fence":
        request.lease_fence = 2
    elif changed == "owner":
        request.lease_owner = "foreign"
    elif changed == "deadline":
        work.lease_until = datetime.now(UTC) - timedelta(seconds=1)
    elif changed == "connection":
        request.connection_ref.record_revision = "another"
    elif changed == "grant":
        scenario.template.revoked_at = datetime.now(UTC)
    elif changed == "pins":
        installed["pins"] = {**installed["pins"], "node_uid": "f" * 36}
    await db_session.commit()
    if changed:
        with pytest.raises(HTTPException):
            await verify_candidate_work(db_session, scenario.template, request)
    else:
        permit = await verify_candidate_work(db_session, scenario.template, request)
        assert permit.setup_verified["transform_candidate"]["qualified"] is False
        assert permit.expires_at < candidate.aware(work.lease_until)
        policy = json.loads(permit.session_policy)
        assert policy["Statement"][0]["Resource"].endswith("package/definition-a")
        assert all(action.startswith("transform-custom:") for statement in policy["Statement"] for action in statement["Action"])


@pytest.mark.parametrize("changed", [None, "program", "node", "image", "control", "command", "expired", "native_claim"])
async def test_installation_requires_current_independent_component_receipts(monkeypatch, changed):
    image = "registry/image@sha256:" + "b" * 64
    proof = {
        "node_name": "node-a",
        "node_uid": "d" * 36,
        "probes": [
            {
                "kind": kind,
                "image": image,
                "program_sha256": sha256(Path(isolation_probe.__file__).read_bytes()).hexdigest(),
                "pod_uid": kind + "-uid",
                "output_sha256": "c" * 64,
                "command": ["python", "-m", "l5_services.adapters.transform.isolation_probe"],
                "observations": dict.fromkeys(CONTROLS, True),
            }
            for kind in ("provider", "check")
        ],
    }
    record = {
        "schema": "transform-operator-candidate/v1",
        "native_qualified": False,
        "operator_ids": ["owner"],
        "expires_at": (datetime.now(UTC) + timedelta(hours=1)).isoformat(),
        "isolation": proof,
        "pins": {"provider_image": image, "check_image": image, "node_name": "node-a", "node_uid": "d" * 36, "isolation_sha256": digest(proof)},
    }
    if changed == "program":
        proof["probes"][0]["program_sha256"] = "f" * 64
    elif changed == "node":
        record["pins"]["node_uid"] = "e" * 36
    elif changed == "image":
        proof["probes"][0]["image"] = "registry/image@sha256:" + "e" * 64
    elif changed == "control":
        proof["probes"][0]["observations"]["credential_free"] = False
    elif changed == "command":
        proof["probes"][0]["command"] = ["python", "-c", "injected probe"]
    elif changed == "expired":
        record["expires_at"] = (datetime.now(UTC) - timedelta(seconds=1)).isoformat()
    elif changed == "native_claim":
        record["native_qualified"] = True
    record["pins"]["isolation_sha256"] = digest(proof)
    raw = json.dumps(record).encode()
    monkeypatch.setenv(
        "L5_TRANSFORM_OPERATOR_CANDIDATE_REF",
        json.dumps({"bucket": "qualified-artifacts", "key": "operator-candidate.json", "version": "1", "sha256": sha256(raw).hexdigest()}),
    )

    class S3:
        def get_object(self, **kwargs):
            return {"VersionId": "1", "Body": io.BytesIO(raw)}

    monkeypatch.setattr(candidate, "_s3", S3)
    if changed:
        with pytest.raises(HTTPException):
            await candidate.installed_candidate()
    else:
        assert (await candidate.installed_candidate())["native_qualified"] is False
