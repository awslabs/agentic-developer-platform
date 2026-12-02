"""Expired execution authority never becomes permission to run or hides saved history."""

import io
import json
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from pathlib import Path

import pytest
from l5_services.adapters.transform import isolation_probe
from l5_services.adapters.transform.qualification_candidate import CONTROLS, digest
from l5_services.api.bindings import _intent_hash
from l5_services.models.configuration import Configuration
from l5_services.models.setup import BindingOperation, SetupIntent, SetupWork
from sqlalchemy import select

from src import l5_transform_qualification as candidate
from src.l5_transform_qualification import installed_candidate
from src.products.models import ProductProjectBinding, ProductSourceBinding
from src.shared.models.vault import CredentialServiceDelegation, UserCredential
from tests.products.test_transform_backend import transform_gateway  # noqa: F401
from tests.products.test_transform_operator_qualification import operator_candidate  # noqa: F401


def pin_candidate(monkeypatch, record, *, changed=None):
    raw = json.dumps(record).encode()
    reference = {"bucket": "private", "key": "candidate", "version": "version-a", "sha256": sha256(raw).hexdigest()}
    if changed == "hash":
        reference["sha256"] = "0" * 64
    monkeypatch.setenv("L5_TRANSFORM_OPERATOR_CANDIDATE_REF", json.dumps(reference))

    class S3:
        def get_object(self, **kwargs):
            assert kwargs == {"Bucket": reference["bucket"], "Key": reference["key"], "VersionId": reference["version"]}
            return {"VersionId": "another-version" if changed == "version" else reference["version"], "Body": io.BytesIO(raw)}

    monkeypatch.setattr(candidate, "_s3", S3)
    return reference


@pytest.fixture
async def installed_operator_candidate(operator_candidate, monkeypatch):  # noqa: F811
    scenario, record, body, headers = operator_candidate
    proof = {
        "node_name": record["pins"]["node_name"],
        "node_uid": record["pins"]["node_uid"],
        "probes": [
            {
                "kind": kind,
                "image": record["pins"]["provider_image" if kind == "provider" else "check_image"],
                "program_sha256": sha256(Path(isolation_probe.__file__).read_bytes()).hexdigest(),
                "pod_uid": kind + "-uid",
                "output_sha256": "c" * 64,
                "command": ["python", "-m", "l5_services.adapters.transform.isolation_probe"],
                "observations": dict.fromkeys(CONTROLS, True),
            }
            for kind in ("provider", "check")
        ],
    }
    record["isolation"] = proof
    record["pins"]["isolation_sha256"] = digest(proof)
    monkeypatch.setattr(candidate, "installed_candidate", installed_candidate)
    monkeypatch.setattr("src.internal.l5_transform_qualification_work.installed_candidate", installed_candidate)
    pin_candidate(monkeypatch, record)
    return scenario, record, body, headers


def expire_candidate_clock(monkeypatch, installed):
    expired_now = datetime.fromisoformat(installed["expires_at"]) + timedelta(seconds=1)

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return expired_now.astimezone(tz)

    monkeypatch.setattr(candidate, "datetime", Clock)


async def saved_rows(db):
    result = {}
    for model in (SetupIntent, BindingOperation, SetupWork, CredentialServiceDelegation):
        rows = (await db.scalars(select(model).execution_options(populate_existing=True))).all()
        result[model.__tablename__] = [{column.name: deepcopy(getattr(row, column.name)) for column in model.__table__.columns} for row in rows]
    return result


@pytest.mark.parametrize("expired", ["candidate", "grant", "both"])
async def test_expired_execution_authority_keeps_identical_unknown_history_and_cannot_replay(
    installed_operator_candidate, test_client, db_session, monkeypatch, expired
):
    scenario, installed, body, headers = installed_operator_candidate
    submitted = await test_client.post(scenario.path + "/operator-qualification", json=body, headers=headers)
    assert submitted.status_code == 202, submitted.text
    operation_id = submitted.json()["operation_id"]
    operation = await db_session.get(BindingOperation, (scenario.template.tenant_id, operation_id))
    operation.state = "outcome_unknown"
    operation.native_candidate_id = "original-candidate"
    operation.native_resource_ref = {"candidate_id": "original-candidate"}
    operation.readback_ref = {"terminal_observed": False}
    await db_session.commit()
    path = scenario.path + "/operator-qualification/" + operation_id
    before = await test_client.get(path)
    assert before.status_code == 200, before.text
    if expired in {"candidate", "both"}:
        expire_candidate_clock(monkeypatch, installed)
    if expired in {"grant", "both"}:
        scenario.template.expires_at = datetime.now(UTC) - timedelta(seconds=1)
        await db_session.commit()
    retained = await saved_rows(db_session)
    observed = await test_client.get(path)
    assert observed.status_code == 200, observed.text
    assert observed.json() == before.json()
    assert observed.headers["Cache-Control"] == "no-store"
    assert observed.json()["installed_candidate_sha256"] == digest(installed)
    assert observed.json()["installed_candidate_ref_sha256"] == digest(json.loads(candidate.os.environ["L5_TRANSFORM_OPERATOR_CANDIDATE_REF"]))
    assert observed.json()["qualified"] is False and observed.json()["normal_run_admitted"] is False
    replay = await test_client.post(scenario.path + "/operator-qualification", json=body, headers=headers)
    expected = (403, "delegation_denied") if expired == "grant" else (503, "transform_candidate_unavailable")
    assert (replay.status_code, replay.json()["detail"]["code"]) == expected
    assert await saved_rows(db_session) == retained
    assert scenario.captures == []


@pytest.mark.parametrize(
    "changed",
    [
        "nonhuman",
        "admin",
        "owner",
        "operator",
        "org",
        "product",
        "project",
        "service",
        "installed_scope",
        "source",
        "connection",
        "relationship",
        "intent_actor",
        "intent_action",
        "intent_product",
        "intent_project",
        "intent_service",
        "intent_configuration",
        "intent_hash",
    ],
)
async def test_expired_history_still_requires_current_scoped_owner_and_unchanged_intent(
    installed_operator_candidate, test_client, db_session, source_member, monkeypatch, changed
):
    scenario, installed, body, headers = installed_operator_candidate
    submitted = await test_client.post(scenario.path + "/operator-qualification", json=body, headers=headers)
    assert submitted.status_code == 202, submitted.text
    operation_id = submitted.json()["operation_id"]
    intent = await db_session.get(SetupIntent, (scenario.template.tenant_id, operation_id))
    config = await db_session.get(Configuration, (scenario.template.tenant_id, "config-a"))
    path = scenario.path + "/operator-qualification/" + operation_id
    expire_candidate_clock(monkeypatch, installed)
    scenario.template.expires_at = datetime.now(UTC) - timedelta(seconds=1)
    if changed == "nonhuman":
        source_member.account_type = "service"
    elif changed == "admin":
        source_member.is_admin = False
    elif changed == "owner":
        config.owner_id = "another-owner"
    elif changed == "operator":
        installed["operator_ids"] = ["another-owner"]
    elif changed == "org":
        source_member.org_id = "another-tenant"
    elif changed in {"product", "project"}:
        path = path.replace(getattr(scenario.template, changed + "_id"), "another-" + changed)
    elif changed == "service":
        path = path.replace("/services/transform/", "/services/security/")
    elif changed == "installed_scope":
        installed["scope"] = {**installed["scope"], "project_id": "another-project"}
    elif changed == "source":
        source = await db_session.scalar(select(ProductSourceBinding).where(ProductSourceBinding.native_id == body["source_ref"]["record_id"]))
        source.status = "revoked"
    elif changed == "connection":
        credential = await db_session.get(UserCredential, scenario.template.credential_id)
        credential.user_id = "another-owner"
    elif changed == "relationship":
        relationship = await db_session.scalar(select(ProductProjectBinding).where(ProductProjectBinding.project_id == scenario.template.project_id))
        relationship.valid_to = datetime.now(UTC)
    elif changed == "intent_action":
        intent.request = {**intent.request, "action": "create"}
    elif changed == "intent_configuration":
        db_session.add(
            Configuration(
                tenant_id=config.tenant_id,
                configuration_id="another-config",
                product_id=config.product_id,
                project_id=config.project_id,
                service_id="finops",
                relationship_revision="1",
                owner_id=config.owner_id,
                current_revision=1,
                handoff_state="linked",
            )
        )
        await db_session.flush()
        intent.configuration_id = "another-config"
    elif changed == "intent_hash":
        intent.intent_hash = "0" * 64
    else:
        setattr(intent, changed.removeprefix("intent_") + "_id", "another-value")
    if changed.startswith("intent_") and changed != "intent_hash":
        intent.intent_hash = _intent_hash(intent)
    pin_candidate(monkeypatch, installed)
    await db_session.commit()
    retained = await saved_rows(db_session)
    denied = await test_client.get(path)
    assert denied.status_code == (409 if changed == "intent_hash" else 404), denied.text
    assert await saved_rows(db_session) == retained


@pytest.mark.parametrize("changed", ["hash", "version", "program", "node", "image", "control", "command", "native_claim", "timezone"])
async def test_expired_history_does_not_bypass_installed_evidence_integrity(
    installed_operator_candidate, test_client, db_session, monkeypatch, changed
):
    scenario, installed, body, headers = installed_operator_candidate
    submitted = await test_client.post(scenario.path + "/operator-qualification", json=body, headers=headers)
    assert submitted.status_code == 202, submitted.text
    expire_candidate_clock(monkeypatch, installed)
    if changed == "program":
        installed["isolation"]["probes"][0]["program_sha256"] = "0" * 64
    elif changed == "node":
        installed["pins"]["node_uid"] = "0" * 36
    elif changed == "image":
        installed["isolation"]["probes"][0]["image"] = "registry/other@sha256:" + "0" * 64
    elif changed == "control":
        installed["isolation"]["probes"][0]["observations"]["credential_free"] = False
    elif changed == "command":
        installed["isolation"]["probes"][0]["command"] = ["python", "-c", "unverified"]
    elif changed == "native_claim":
        installed["native_qualified"] = True
    elif changed == "timezone":
        installed["expires_at"] = datetime.fromisoformat(installed["expires_at"]).replace(tzinfo=None).isoformat()
    installed["pins"]["isolation_sha256"] = digest(installed["isolation"])
    pin_candidate(monkeypatch, installed, changed=changed)
    retained = await saved_rows(db_session)
    denied = await test_client.get(scenario.path + "/operator-qualification/" + submitted.json()["operation_id"])
    assert denied.status_code == 503, denied.text
    assert denied.json()["detail"]["code"] == "transform_candidate_unavailable"
    assert await saved_rows(db_session) == retained
