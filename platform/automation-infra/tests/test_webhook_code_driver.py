"""Exercise the real deployment driver with deterministic fake AWS storage."""

import base64
import copy
import hashlib
import importlib.util
import json
from pathlib import Path
import zipfile

import pytest

spec = importlib.util.spec_from_file_location(
    "driver", Path(__file__).resolve().parents[1] / "deploy-webhook-code.py"
)
driver = importlib.util.module_from_spec(spec)
spec.loader.exec_module(driver)
ACCOUNT = "123456789012"
ROLE = f"arn:aws:iam::{ACCOUNT}:role/adp-test-webhook"
FUNCTION = f"arn:aws:lambda:us-east-1:{ACCOUNT}:function:adp-test-webhook"
MANIFEST = {
    "account_id": ACCOUNT,
    "region": "us-east-1",
    "archive_prefix": "lambda-artifacts/webhook",
    "targets": [
        {"artifact": "github.zip", "function_arn": FUNCTION, "execution_role": ROLE}
    ],
}
SHA = "a" * 40


class S3:
    def __init__(self):
        self.objects = {}
        self.calls = []
        self.fail_terminal = False
        self.missing_version = False

    def put_object(self, **kwargs):
        self.calls.append(kwargs)
        key = kwargs["Key"]
        if kwargs.get("IfNoneMatch") == "*":
            assert key not in self.objects, "Already claimed; no replay"
        else:
            assert kwargs["IfMatch"] == self.objects[key]["etag"]
        body = kwargs["Body"]
        is_receipt = "/receipts/" in key
        if is_receipt and json.loads(body).get("complete") and self.fail_terminal:
            raise TimeoutError("Unknown terminal write result")
        etag = hashlib.sha256(body).hexdigest()
        self.objects[key] = {"body": body, "etag": etag}
        return {
            "ETag": etag,
            "VersionId": None
            if self.missing_version and not is_receipt
            else "version-" + etag,
        }


class Lambda:
    def __init__(self, s3):
        self.s3 = s3
        self.calls = []
        self.role = ROLE
        self.revision = "revision-before"
        self.digest = "old-digest"
        self.fail_update = False
        self.readback_drift = False
        self.reads = 0

    def get_function_configuration(self, **kwargs):
        assert kwargs["FunctionName"] == FUNCTION
        self.reads += 1
        return {
            "ResponseMetadata": {"RequestId": f"request-{self.reads}", "HTTPStatusCode": 200},
            "Role": self.role,
            "RevisionId": self.revision,
            "CodeSha256": "drift"
            if self.readback_drift and self.calls
            else self.digest,
            "LastUpdateStatus": "Successful",
        }

    def update_function_code(self, **kwargs):
        self.calls.append(kwargs)
        assert kwargs["RevisionId"] == self.revision
        assert kwargs["Publish"] is False
        value = self.s3.objects[kwargs["S3Key"]]
        assert kwargs["S3ObjectVersion"] == "version-" + value["etag"]
        journal = json.loads(
            self.s3.objects[f"{MANIFEST['archive_prefix']}/receipts/{SHA}.json"]["body"]
        )
        assert journal["operations"][-1]["update_intent"] is True
        if self.fail_update:
            raise TimeoutError("Unknown update result")
        self.digest = base64.b64encode(hashlib.sha256(value["body"]).digest()).decode()
        self.revision = "revision-after"
        return {
            "Role": self.role,
            "RevisionId": self.revision,
            "CodeSha256": self.digest,
        }


@pytest.fixture
def setup(tmp_path):
    with zipfile.ZipFile(tmp_path / "github.zip", "w") as package:
        package.writestr("handler.py", "pass\n")
    s3 = S3()
    lambdas = Lambda(s3)

    def run(manifest=MANIFEST):
        return driver.deploy(
            manifest,
            tmp_path,
            SHA,
            "100",
            s3,
            lambdas,
            tmp_path / "receipt.json",
            sleep=lambda _: None,
        )

    return tmp_path, s3, lambdas, run


def test_pinned_success_and_durable_claim(setup):
    path, s3, lambdas, run = setup
    result = run()
    assert result["complete"] and result["operations"][0]["verified"]
    assert len(lambdas.calls) == 1
    local = json.loads((path / "receipt.json").read_text())
    assert local["commit_acknowledged"] and local["receipt"]["complete"]
    with pytest.raises(AssertionError, match="Already claimed"):
        run()
    assert len(lambdas.calls) == 1


def test_ambiguous_update_never_replayed_or_followed_by_other_write(setup):
    _, s3, lambdas, run = setup
    lambdas.fail_update = True
    with pytest.raises(TimeoutError):
        run()
    count = len(s3.calls)
    assert len(lambdas.calls) == 1
    receipt = json.loads(s3.calls[-1]["Body"])
    assert receipt["operations"][0]["update_intent"] and not receipt["complete"]
    assert len(s3.calls) == count


def test_missing_s3_version_prevents_lambda_mutation(setup):
    _, s3, lambdas, run = setup
    s3.missing_version = True
    with pytest.raises(AssertionError, match="Versioned code archive"):
        run()
    assert not lambdas.calls


def test_wrong_execution_role_prevents_update(setup):
    _, _, lambdas, run = setup
    lambdas.role = "other-role"
    with pytest.raises(AssertionError, match="Execution role drift"):
        run()
    assert not lambdas.calls


def test_code_drift_cannot_report_success(setup):
    _, _, lambdas, run = setup
    lambdas.readback_drift = True
    with pytest.raises(AssertionError, match="Code or role drift"):
        run()
    assert len(lambdas.calls) == 1


def test_uncertain_terminal_commit_not_acknowledged(setup):
    path, s3, _, run = setup
    s3.fail_terminal = True
    with pytest.raises(TimeoutError):
        run()
    assert (
        json.loads((path / "receipt.json").read_text())["commit_acknowledged"] is False
    )
    remote = json.loads(
        s3.objects[f"{MANIFEST['archive_prefix']}/receipts/{SHA}.json"]["body"]
    )
    assert remote["complete"] is False


@pytest.mark.parametrize("artifact", ["../outside.zip", "/tmp/outside.zip"])
def test_manifest_path_escape_refused_before_any_write(setup, artifact):
    _, s3, lambdas, run = setup
    manifest = copy.deepcopy(MANIFEST)
    manifest["targets"][0]["artifact"] = artifact
    with pytest.raises(AssertionError):
        run(manifest)
    assert not s3.calls and not lambdas.calls


def test_zip_path_escape_refused_before_any_write(setup):
    path, s3, _, run = setup
    with zipfile.ZipFile(path / "github.zip", "w") as package:
        package.writestr("../escape", "x")
    with pytest.raises(AssertionError):
        run()
    assert not s3.calls


def test_archive_symlink_refused(setup):
    path, s3, _, run = setup
    archive = path / "github.zip"
    archive.rename(path / "actual.zip")
    archive.symlink_to(path / "actual.zip")
    with pytest.raises(AssertionError):
        run()
    assert not s3.calls


def test_unbound_manifest_refused_before_any_write(setup):
    _, s3, _, run = setup
    manifest = copy.deepcopy(MANIFEST)
    manifest["targets"] = []
    with pytest.raises(AssertionError, match="Unbound"):
        run(manifest)
    assert not s3.calls


def test_service_settlement_can_change_revision_with_identical_code_and_configuration(setup):
    _, _, lambdas, run = setup
    original = lambdas.get_function_configuration

    def changed(**kwargs):
        result = original(**kwargs)
        if lambdas.calls:
            result["RevisionId"] = "service-settled-revision"
        return result

    lambdas.get_function_configuration = changed
    result = run()
    assert result["complete"] is True
    assert result["operations"][0]["settled_revision"] == "service-settled-revision"
    assert len(lambdas.calls) == 1


def test_bad_update_hash_stops_before_poll_or_second_mutation(setup):
    _, s3, lambdas, run = setup
    original = lambdas.update_function_code

    def changed(**kwargs):
        result = original(**kwargs)
        result["CodeSha256"] = "wrong-archive"
        return result

    lambdas.update_function_code = changed
    with pytest.raises(AssertionError):
        run()
    assert len(lambdas.calls) == 1
    remote = json.loads(
        s3.objects[f"{MANIFEST['archive_prefix']}/receipts/{SHA}.json"]["body"]
    )
    assert not remote["complete"] and "update_response" not in remote["operations"][0]


@pytest.mark.parametrize("event,ref,attempt,accepted", [
    ("push", "refs/heads/main", "1", True),
    ("workflow_dispatch", "refs/heads/main", "1", True),
    ("workflow_call", "refs/heads/main", "1", True),
    ("pull_request", "refs/heads/main", "1", False),
    ("pull_request_target", "refs/heads/main", "1", False),
    ("push", "refs/heads/feature", "1", False),
    ("push", "refs/tags/main", "1", False),
    ("push", "refs/heads/main", "2", False),
])
def test_driver_main_context_and_replay_guard(event, ref, attempt, accepted):
    environment = {"GITHUB_EVENT_NAME": event, "GITHUB_REF": ref, "GITHUB_RUN_ATTEMPT": attempt}
    if accepted:
        driver.validate_execution_context(environment)
    else:
        with pytest.raises(AssertionError):
            driver.validate_execution_context(environment)


@pytest.mark.parametrize("field,value", [("MemorySize", 1024), ("Environment", {"Variables": {"AUTH_DISABLED": "true"}})])
def test_configuration_drift_prevents_completion(setup, field, value):
    _, _, lambdas, run = setup
    original = lambdas.get_function_configuration
    def changed(**kwargs):
        result = original(**kwargs)
        if lambdas.calls:
            result[field] = value
        return result
    lambdas.get_function_configuration = changed
    with pytest.raises(AssertionError, match="Configuration drift"):
        run()


def test_revision_must_remain_stable_after_success(setup):
    _, _, lambdas, run = setup
    original = lambdas.get_function_configuration
    reads = 0
    def changed(**kwargs):
        nonlocal reads
        result = original(**kwargs)
        if lambdas.calls:
            reads += 1
            result["RevisionId"] = f"changing-{reads}"
        return result
    lambdas.get_function_configuration = changed
    with pytest.raises(AssertionError, match="Concurrent revision change after completion"):
        run()


def test_configuration_failure_records_fields_without_values(setup):
    path, _, lambdas, run = setup
    original = lambdas.get_function_configuration

    def changed(**kwargs):
        result = original(**kwargs)
        result["Environment"] = {"Variables": {"SECRET": "after-secret" if lambdas.calls else "before-secret"}}
        return result

    lambdas.get_function_configuration = changed
    with pytest.raises(AssertionError, match="Configuration drift"):
        run()
    raw = (path / "receipt.json").read_text()
    operation = json.loads(raw)["receipt"]["operations"][0]
    assert operation["changed_configuration_fields"] == ["Environment"]
    assert "before-secret" not in raw and "after-secret" not in raw
    assert len(lambdas.calls) == 1


def test_unreadable_environment_stops_before_lambda_write(setup):
    path, _, lambdas, run = setup
    original = lambdas.get_function_configuration

    def unreadable(**kwargs):
        return {**original(**kwargs), "Environment": {"Error": {"ErrorCode": "AccessDeniedException", "Message": "private diagnostic"}}}

    lambdas.get_function_configuration = unreadable
    with pytest.raises(AssertionError, match="environment is unreadable"):
        run()
    assert not lambdas.calls
    raw = (path / "receipt.json").read_text()
    assert "AccessDeniedException" in raw and "private diagnostic" not in raw


def test_selection_preserves_exact_committed_target():
    gitlab = {**MANIFEST["targets"][0], "artifact": "gitlab.zip", "function_arn": FUNCTION + "-gitlab"}
    manifest = {**MANIFEST, "targets": [*MANIFEST["targets"], gitlab]}
    selected = driver.select_targets(manifest, "gitlab")
    assert selected["targets"] == [gitlab]
    assert len(manifest["targets"]) == 2
    assert driver.select_targets(manifest, "all") == manifest
    with pytest.raises(AssertionError, match="Unadmitted"):
        driver.select_targets(manifest, "other")
    with pytest.raises(AssertionError, match="one committed"):
        driver.select_targets(MANIFEST, "gitlab")


def test_target_selection_cannot_replay_a_source_journal(setup):
    _, _, lambdas, run = setup
    run(driver.select_targets(MANIFEST, "github"))
    with pytest.raises(AssertionError, match="Already claimed"):
        run(driver.select_targets(MANIFEST, "all"))
    assert len(lambdas.calls) == 1


def test_protected_inspection_captures_denial_without_deployment_claim(setup):
    path, s3, lambdas, run = setup
    original = lambdas.get_function_configuration
    error = {"ErrorCode": "AccessDeniedException", "Message": "Caller denied kms:Decrypt on reviewed key"}

    def unreadable(**kwargs):
        return {**original(**kwargs), "Environment": {"Error": error}}

    lambdas.get_function_configuration = unreadable
    result = driver.inspect_configuration(MANIFEST, SHA, "101", s3, lambdas, path / "inspection.json")
    assert result["inspection_only"] and result["results"][0]["environment_error"] == error
    assert not result["results"][0]["environment_readable"]
    assert not lambdas.calls
    assert all("/diagnostics/" in key for key in s3.objects)
    lambdas.get_function_configuration = original
    assert run()["complete"]  # Inspection did not consume or bypass the source claim.
    with pytest.raises(AssertionError, match="Already claimed"):
        run()


def test_protected_inspection_never_saves_environment_values(setup):
    path, s3, lambdas, _ = setup
    original = lambdas.get_function_configuration

    def readable(**kwargs):
        return {**original(**kwargs), "Environment": {"Variables": {"TOKEN": "credential-value"}}}

    lambdas.get_function_configuration = readable
    result = driver.inspect_configuration(MANIFEST, SHA, "102", s3, lambdas, path / "inspection.json")
    assert result["results"][0]["environment_readable"]
    assert "credential-value" not in (path / "inspection.json").read_text()
    assert not lambdas.calls
