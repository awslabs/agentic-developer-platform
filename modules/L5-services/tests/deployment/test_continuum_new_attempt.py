"""Explicit corrected attempts preserve every terminal/uncertain submission fence."""

from copy import deepcopy
from datetime import datetime, timezone
from hashlib import sha256
import json
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace

from botocore.exceptions import ClientError
import pytest

from test_continuum_submission_recovery import (
    DRIVER,
    SUBMISSION,
    config,
    denied,
    request,
)


def retain(path, value):
    raw = (json.dumps(value, indent=2) + "\n").encode()
    path.write_bytes(raw)
    return sha256(raw).hexdigest()


def fixture(tmp_path, *, reviewed=True):
    selected, body = config(), request()
    scope = sha256(
        json.dumps(
            [
                selected["selection"][field]
                for field in ("tenant_id", "product_id", "project_id")
            ],
            separators=(",", ":"),
        ).encode()
    ).hexdigest()[:16]
    receipt = {
        "result": "applied",
        "account_id": selected["account_id"],
        "region": selected["region"],
        "scope": scope,
        "configuration_sha256": SUBMISSION.digest(selected),
        "changes": [],
        "plan_sha256": "a" * 64,
        "outputs": {
            "integration_name": {"value": body["name"]},
            "integration_role_arn": {
                "value": body["providerConfiguration"]["s3"]["roleArn"]
            },
        },
    }

    def create(**kwargs):
        raise denied()

    with pytest.raises(ClientError):
        SUBMISSION.submit(
            SimpleNamespace(create_integration=create),
            selected,
            body,
            receipt,
            lambda value: None,
        )
    prior = deepcopy(receipt)
    original_sha = retain(tmp_path / "rejected-token-receipt.json", prior)
    correction = {
        "configuration_sha256": SUBMISSION.digest(selected),
        "retained_rejection": prior["integration_submission"],
        "target": {
            "account_id": selected["account_id"],
            "region": selected["region"],
            "integration_name": body["name"],
        },
        "reason": "Selected source role exact-bucket policy correction is applied and reviewed.",
        "correction_plan_sha256": "b" * 64,
    }
    correction_sha = retain(tmp_path / "correction.json", correction)
    plan = tmp_path / "sources.tfplan"
    plan.write_bytes(b"reviewed-no-op-source-plan")
    receipt.update(result="planned", plan_sha256=sha256(plan.read_bytes()).hexdigest())
    retain(tmp_path / "receipt.json", receipt)
    retain(tmp_path / "config.json", selected)
    evidence = {
        "schema_version": 1,
        "state": "prepared_for_coordinator_review",
        "operation": "CreateIntegration",
        "attempt_id": "reviewed-policy-correction-001",
        "configuration_sha256": SUBMISSION.digest(selected),
        "prior_submission_sha256": SUBMISSION.digest(prior["integration_submission"]),
        "retained_receipt_file": "rejected-token-receipt.json",
        "retained_receipt_sha256": original_sha,
        "correction_evidence_file": "correction.json",
        "correction_evidence_sha256": correction_sha,
        "source_plan_sha256": receipt["plan_sha256"],
    }
    path = tmp_path / "new-attempt.json"
    retain(path, evidence)
    preview = SUBMISSION.preview_new_attempt(selected, receipt, path)
    if reviewed:
        evidence.update(
            state="reviewed_by_coordinator",
            client_token=preview["client_token"],
            request_sha256=preview["request_sha256"],
            coordinator_review={
                "coordinator": "selected-operator",
                "reviewed_at": "2026-11-11T18:00:00Z",
                "authorization": "One new attempt with reviewed token and unchanged source configuration.",
            },
        )
        retain(path, evidence)
    return selected, body, receipt, prior, path, evidence


def test_preview_is_read_only_and_returns_exact_reviewable_new_token(tmp_path):
    selected, body, receipt, prior, path, evidence = fixture(tmp_path, reviewed=False)
    before = {p.name: p.read_bytes() for p in tmp_path.iterdir()}
    result = subprocess.run(
        [
            sys.executable,
            str(Path(SUBMISSION.__file__)),
            "preview-new-attempt",
            "--config",
            str(tmp_path / "config.json"),
            "--receipt-dir",
            str(tmp_path),
            "--evidence",
            str(path),
        ],
        text=True,
        capture_output=True,
    )
    assert result.returncode == 0, result.stderr
    preview = json.loads(result.stdout)
    assert preview == SUBMISSION.preview_new_attempt(selected, receipt, path)
    assert preview["attempt_id"] == evidence["attempt_id"]
    assert (
        len(preview["client_token"]) == 64
        and preview["client_token"] != body["clientToken"]
    )
    assert preview["request_sha256"] == SUBMISSION.digest(
        {**body, "clientToken": preview["client_token"]}
    )
    assert preview["prior_binding"] == prior["integration_submission"]["binding"]
    assert selected["selection"]["external_id"] not in result.stdout
    assert {p.name: p.read_bytes() for p in tmp_path.iterdir()} == before


def test_reviewed_new_attempt_keeps_old_token_error_and_request_lineage(tmp_path):
    selected, body, receipt, prior, path, evidence = fixture(tmp_path)
    snapshots, calls = [], []
    provider = SimpleNamespace(
        create_integration=lambda **values: calls.append(values)
        or {"integrationId": "integration-confirmed"}
    )
    result = SUBMISSION.submit(
        provider,
        selected,
        body,
        receipt,
        lambda value: snapshots.append(deepcopy(value)),
        new_attempt_evidence=path,
        inventory=[],
    )
    assert result == "integration-confirmed"
    assert calls == [{**body, "clientToken": evidence["client_token"]}]
    pending = snapshots[0]["integration_submission"]
    assert (
        pending["status"] == "unknown"
        and pending["attempt_id"] == evidence["attempt_id"]
    )
    assert pending["prior_submission"] == prior["integration_submission"]
    assert pending["prior_rejection"] == prior["integration_submission"]["rejection"]
    assert receipt["integration_submission"]["status"] == "accepted"
    assert selected["selection"]["external_id"] not in json.dumps(receipt)
    assert json.loads((tmp_path / "rejected-token-receipt.json").read_text()) == prior


@pytest.mark.parametrize("error", [TimeoutError("uncertain send"), denied()])
def test_new_attempt_timeout_or_rejection_never_reuses_prior_review(tmp_path, error):
    selected, body, receipt, prior, path, evidence = fixture(tmp_path)
    calls = []

    def create(**values):
        calls.append(values)
        raise error

    provider = SimpleNamespace(create_integration=create)
    with pytest.raises(type(error)):
        SUBMISSION.submit(
            provider,
            selected,
            body,
            receipt,
            lambda value: None,
            new_attempt_evidence=path,
            inventory=[],
        )
    assert (
        receipt["integration_submission"]["prior_submission"]
        == prior["integration_submission"]
    )
    assert (
        receipt["integration_submission"]["binding"]["client_token"]
        == evidence["client_token"]
    )
    with pytest.raises(ValueError):
        SUBMISSION.submit(
            provider,
            selected,
            body,
            receipt,
            lambda value: None,
            new_attempt_evidence=path,
            inventory=[],
        )
    assert len(calls) == 1
    if isinstance(error, TimeoutError):
        latest = SUBMISSION.retained_request(
            selected, body, receipt["integration_submission"]
        )
        with pytest.raises(ValueError, match="uncertain or differs"):
            SUBMISSION.submit(provider, selected, latest, receipt, lambda value: None)


@pytest.mark.parametrize(
    "change",
    [
        "unreviewed",
        "review_missing",
        "wrong_token",
        "wrong_digest",
        "operator",
        "external_id",
        "body_role",
        "name",
        "unknown",
        "accepted",
        "confirmed",
        "missing_request_id",
        "nondefinitive",
        "old_journal",
        "old_bytes",
        "correction_bytes",
        "source_plan",
        "source_changes",
        "nonempty_inventory",
        "missing_inventory",
    ],
)
def test_new_attempt_refuses_unreviewed_changed_uncertain_or_unreconciled_inputs(
    tmp_path, change
):
    selected, body, receipt, prior, path, evidence = fixture(tmp_path)
    inventory = []
    if change == "unreviewed":
        evidence["state"] = "prepared_for_coordinator_review"
    elif change == "review_missing":
        evidence.pop("coordinator_review")
    elif change == "wrong_token":
        evidence["client_token"] = "c" * 64
    elif change == "wrong_digest":
        evidence["request_sha256"] = "d" * 64
    elif change == "operator":
        selected["role_arn"] += "Other"
    elif change == "external_id":
        selected["selection"]["external_id"] += "changed"
    elif change == "body_role":
        body["providerConfiguration"]["s3"]["roleArn"] += "Other"
    elif change == "name":
        body["name"] += "Other"
    elif change in {"unknown", "accepted", "confirmed"}:
        receipt["integration_submission"]["status"] = change
    elif change == "missing_request_id":
        receipt["integration_submission"]["rejection"]["request_id"] = None
    elif change == "nondefinitive":
        receipt["integration_submission"]["rejection"]["http_status"] = 500
    elif change == "old_journal":
        receipt["integration_submission"]["attempts"].append({"status": "unknown"})
    elif change == "old_bytes":
        (tmp_path / "rejected-token-receipt.json").write_text("{}")
    elif change == "correction_bytes":
        (tmp_path / "correction.json").write_text("{}")
    elif change == "source_plan":
        receipt["plan_sha256"] = "c" * 64
    elif change == "source_changes":
        receipt["changes"] = [
            {"address": "aws_iam_role.integration", "actions": ["update"]}
        ]
    elif change == "nonempty_inventory":
        inventory = [{"name": "some-other-integration"}]
    else:
        inventory = None
    retain(path, evidence)
    before = deepcopy(receipt)
    provider = SimpleNamespace(
        create_integration=lambda **kwargs: pytest.fail("Invalid new attempt was sent")
    )
    with pytest.raises(ValueError):
        SUBMISSION.submit(
            provider,
            selected,
            body,
            receipt,
            lambda value: pytest.fail("Invalid attempt changed the journal"),
            new_attempt_evidence=path,
            inventory=inventory,
        )
    assert receipt == before


@pytest.mark.parametrize(
    "action,legacy", [("plan", False), ("apply", False), ("apply-saved", True)]
)
def test_new_attempt_incompatible_arguments_fail_before_config_or_aws(
    tmp_path, action, legacy
):
    args = SimpleNamespace(
        action=action,
        new_attempt_evidence=tmp_path / "new-attempt.json",
        rejection_evidence=tmp_path / "legacy.json" if legacy else None,
    )
    with pytest.raises(ValueError, match="requires apply-saved"):
        DRIVER.deploy(args)


@pytest.mark.parametrize(
    "mode", ["success", "second_page_match", "partial_inventory", "unreviewed"]
)
def test_saved_plan_driver_validates_review_and_complete_native_inventory(
    tmp_path, monkeypatch, mode
):
    import boto3

    selected, body, receipt, prior, path, evidence = fixture(
        tmp_path, reviewed=mode != "unreviewed"
    )
    calls = []

    def listing(**kwargs):
        calls.append(("list", kwargs))
        if mode in {"second_page_match", "partial_inventory"}:
            if not kwargs.get("nextToken"):
                return {"items": [], "nextToken": "second-page"}
            if mode == "partial_inventory":
                raise TimeoutError("second page unavailable")
            return {"items": [{"name": body["name"], "integrationId": "existing"}]}
        return {"items": []}

    def create(**kwargs):
        calls.append(("create", kwargs))
        return {"integrationId": "integration-confirmed"}

    provider = SimpleNamespace(
        list_integrations=listing,
        create_integration=create,
        get_integration=lambda **kwargs: {
            "integrationType": "S3",
            "name": body["name"],
            "integrationId": "integration-confirmed",
            "integrationArn": "arn:aws:continuum:us-east-1:000000000000:integrations/integration-confirmed",
            "providerDetails": {
                "s3": {
                    "bucket": selected["selection"]["source_bucket"],
                    "roleArn": body["providerConfiguration"]["s3"]["roleArn"],
                }
            },
            "createdAt": datetime.now(timezone.utc),
        },
    )
    monkeypatch.setattr(boto3, "client", lambda service, **kwargs: provider)
    monkeypatch.setattr(DRIVER.INFRA.LIFECYCLE, "identity", lambda *args: None)
    monkeypatch.setattr(DRIVER, "verify_bucket", lambda *args: None)

    def terraform(root, arguments, directory, environment):
        calls.append((arguments[0], arguments))
        if arguments[0] == "output":
            return json.dumps(receipt["outputs"])
        return "{}"

    monkeypatch.setattr(DRIVER.INFRA, "terraform", terraform)
    args = SimpleNamespace(
        config=tmp_path / "config.json",
        receipt_dir=tmp_path,
        action="apply-saved",
        active_operator=False,
        new_attempt_evidence=path,
    )
    if mode == "success":
        DRIVER.deploy(args)
        assert [item[0] for item in calls].count("create") == 1
        assert next(value for name, value in calls if name == "create") == {
            **body,
            "clientToken": evidence["client_token"],
        }
        final = json.loads((tmp_path / "receipt.json").read_text())[
            "integration_submission"
        ]
        assert (
            final["status"] == "confirmed"
            and final["prior_submission"] == prior["integration_submission"]
        )
    else:
        with pytest.raises((ValueError, TimeoutError)):
            DRIVER.deploy(args)
        assert all(name != "create" for name, value in calls)
        if mode == "unreviewed":
            assert all(name != "apply" for name, value in calls)
        assert (
            json.loads((tmp_path / "receipt.json").read_text())[
                "integration_submission"
            ]
            == prior["integration_submission"]
        )
