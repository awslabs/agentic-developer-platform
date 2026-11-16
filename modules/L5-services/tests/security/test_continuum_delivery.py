"""Finite broker authority, source deployment guards, and CLI artifact handoff."""

from datetime import UTC, datetime
from hashlib import sha256
import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace
import sys

import pytest

ROOT = Path(__file__).resolve().parents[4]


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, ROOT / path)
    result = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(result)
    return result


@pytest.mark.parametrize(
    "operation", ["submit", "reconcile", "collect", "poll", "cancel"]
)
def test_broker_grants_stay_finite_and_fit_sts(operation):
    from src.l5_continuum_policy import run_policy

    run = SimpleNamespace(
        tenant_id="tenant",
        product_id="product",
        project_id="project",
        run_id="11111111-1111-4111-8111-111111111111",
        native_job_ref=None,
        admission={
            "provider_identity": {"account_id": "000000000000", "region": "us-east-1"},
            "continuum": {
                "source_bucket": "a" * 63,
                "integration_ref": {"record_id": "a" * 64},
            },
        },
    )
    if operation in {"collect", "poll", "cancel"}:
        run.native_job_ref = {"record_revision": "e" * 64}
    encoded = run_policy(run, datetime(2026, 1, 1, tzinfo=UTC), work_kind=operation)
    assert len(encoded) <= 2048
    statements = json.loads(encoded)["Statement"]
    actions = {action for row in statements for action in row["Action"]}
    assert "continuum:CreateCodeScan" not in actions
    assert "continuum:ListCodeScans" in actions
    assert ("continuum:ListCodeFindings" in actions) == (operation in {"poll", "collect", "cancel"})
    assert ("continuum:ListCodeIssues" in actions) == (operation in {"poll", "collect", "cancel"})
    assert ("continuum:GetCodeFinding" in actions) == (operation == "collect")
    assert ("continuum:GetCodeIssue" in actions) == (operation == "collect")
    assert ("continuum:CreateEnvironment" in actions) == (operation == "submit")
    assert ("s3:PutObject" in actions) == (operation == "submit")
    assert not any(
        "Delete" in value or value.startswith("iam:") or "*" in value
        for value in actions
    )
    assert all("DateLessThan" in row["Condition"] for row in statements)
    if operation in {"collect", "poll", "cancel"}:
        assert all(
            "e" * 64 in resource for row in statements if any(action.startswith("continuum:") for action in row["Action"])
            for resource in row["Resource"]
        )
    source_rows = [row for row in statements if "s3:GetObject" in row["Action"]]
    assert len(source_rows) == 1 and source_rows[0]["Resource"].endswith('/' + run.run_id + '/code/source.zip')
    lists = [row for row in statements if "s3:ListBucket" in row["Action"]]
    assert len(lists) == 1 and lists[0]["Condition"]["StringEquals"]["s3:prefix"].endswith('/' + run.run_id + '/code/')


def test_source_root_guard_and_bucket_readiness():
    deploy = load(
        "continuum_deploy_test",
        "modules/L5-services/scripts/deploy-security-continuum.py",
    )
    config = {
        "schema_version": 1,
        "environment": "test",
        "account_id": "000000000000",
        "region": "us-east-1",
        "state_bucket": "example-state",
        "role_arn": "arn:aws:iam::000000000000:role/operator",
        "selection": {
            "account_id": "000000000000",
            "region": "us-east-1",
            "tenant_id": "tenant",
            "product_id": "product",
            "project_id": "project",
            "source_connection_id": "connection",
            "connection_role_name": "ProductRole",
            "source_bucket": "example-source",
            "external_id": "x" * 32,
        },
    }
    selected = deploy.validate(config)
    with pytest.raises(ValueError):
        deploy.validate(
            {**config, "selection": {**selected, "account_id": "999999999999"}}
        )
    with pytest.raises(ValueError):
        deploy.review(
            {
                "resource_changes": [
                    {
                        "address": "aws_iam_role.unrelated",
                        "change": {"actions": ["create"]},
                    }
                ]
            }
        )
    with pytest.raises(ValueError):
        deploy.review(
            {
                "resource_changes": [
                    {
                        "address": "aws_iam_role.integration",
                        "change": {"actions": ["delete", "create"]},
                    }
                ]
            }
        )

    class S3:
        def head_bucket(self, **request):
            assert request["ExpectedBucketOwner"] == "000000000000"

        def get_bucket_location(self, **_):
            return {"LocationConstraint": None}

        def get_bucket_versioning(self, **_):
            return {"Status": "Enabled"}

        def get_public_access_block(self, **_):
            return {
                "PublicAccessBlockConfiguration": dict.fromkeys(
                    [
                        "BlockPublicAcls",
                        "IgnorePublicAcls",
                        "BlockPublicPolicy",
                        "RestrictPublicBuckets",
                    ],
                    True,
                )
            }

        def get_bucket_encryption(self, **_):
            return {
                "ServerSideEncryptionConfiguration": {
                    "Rules": [
                        {
                            "ApplyServerSideEncryptionByDefault": {
                                "SSEAlgorithm": "AES256"
                            }
                        }
                    ]
                }
            }

    s3 = S3()
    deploy.verify_bucket(s3, selected)
    s3.get_bucket_versioning = lambda **_: {}
    with pytest.raises(ValueError):
        deploy.verify_bucket(s3, selected)


@pytest.mark.parametrize('selected', [None, ['patch','patch-two']])
def test_cli_retains_artifact_request_before_task(tmp_path, monkeypatch, selected):
    sys.path.insert(0, str(ROOT / "modules/gateway/cli"))
    cli = load("continuum_cli_test", "modules/gateway/cli/adp-service.py")
    constraints = ['Preserve the existing callback request and response.', 'Preserve idempotent retries.']
    patch = json.dumps({'patches':[{'patch':'original patch bytes'}],
                        'review_context':{'owner_constraints':constraints,'issues':[]}}).encode()
    digest = sha256(patch).hexdigest()
    prepared = {
        "state": "awaiting_artifacts",
        "idempotency_key": "11111111-1111-4111-8111-111111111111",
        "task_request": {"inputs": {}, "acceptance_criteria": []},
        "patch_upload": {
            "patch": patch.decode(),
            "parts": [
                {"offset": 0, "content_length": len(patch), "content_sha256": digest}
            ],
        },
    }
    calls = []
    preflights = []
    capability_reads = []
    capability_document = {"operations": [{"id": "service.mutate"}]}

    class Client:
        last_etag = None

        def request(self, method, path, body=None, **kwargs):
            if method == "GET" and path == cli.common.CAPABILITIES_PATH:
                assert not calls and not preflights
                assert body is None
                assert kwargs == {"timeout": 30, "token": "fixture-session"}
                capability_reads.append(path)
                return capability_document
            assert preflights == ["service.mutate"]
            calls.append((method, path, body, kwargs))
            if path.endswith("/prepare"):
                assert body.get("patch_artifact_ids") == selected
                assert body['review_constraints'] == constraints
                if "artifact_ids" in body:
                    return {
                        **prepared,
                        "state": "reviewed",
                        "task_request": {
                            **prepared["task_request"],
                            "artifact_ids": body["artifact_ids"],
                        },
                    }
                return prepared
            if path == "/v1/task-artifacts":
                assert (
                    isinstance(body, bytes)
                    and patch in body
                    and digest.encode() in body
                )
                assert kwargs["extra_headers"]["Content-Type"].startswith(
                    "multipart/form-data; boundary="
                )
                return {
                    "artifact_id": "art_11111111-1111-4111-8111-111111111111",
                    "content_sha256": digest,
                }
            if path == "/v1/tasks":
                assert body["artifact_ids"] == [
                    "art_11111111-1111-4111-8111-111111111111"
                ]
                return {"task_id": "tsk_11111111-1111-4111-8111-111111111111"}
            return {"state": "task_pending", "fixed": False}

    path = tmp_path / "review.json"
    path.write_text(
        json.dumps({"repository_alias": "repo", "acceptance_criteria": ["check"],
                    "review_constraints": constraints,
                    **({"patch_artifact_ids": selected} if selected else {})})
    )
    args = cli.parser().parse_args(
        [
            "remediation",
            "start",
            "--product",
            "product",
            "--project",
            "project",
            "--service",
            "security",
            "--result-id",
            "result",
            "--artifact-id",
            "patch",
            "--input",
            str(path),
        ]
    )
    client = Client()

    def preflight(operation, **kwargs):
        assert not calls
        assert set(kwargs) == {"refresh", "request", "require_known"}
        assert kwargs["refresh"] is True and kwargs["require_known"] is True
        # The selected-attempt client must preserve the authenticated capability
        # read before any artifact or Task mutation, including the original flow.
        assert kwargs["request"](
            "GET", cli.common.CAPABILITIES_PATH, timeout=30, token="fixture-session"
        ) is capability_document
        preflights.append(operation)

    monkeypatch.setattr(cli.common, "ensure_can_mutate", preflight)
    cli.execute(args, client)
    assert preflights == ["service.mutate"]
    assert capability_reads == [cli.common.CAPABILITIES_PATH]
    assert [path.split("/")[-1] for _, path, _, _ in calls] == [
        "prepare",
        "task-artifacts",
        "prepare",
        "tasks",
        "verify",
    ]


@pytest.mark.parametrize("verb", ["prepare", "start", "verify"])
def test_cli_remediation_denied_before_any_write(tmp_path, monkeypatch, verb):
    sys.path.insert(0, str(ROOT / "modules/gateway/cli"))
    cli = load("continuum_cli_preflight_test", "modules/gateway/cli/adp-service.py")

    class Client:
        last_etag = None

        def request(self, *_args, **_kwargs):
            pytest.fail("Denied remediation must not write review, artifacts, or Tasks")

    def denied(operation, **kwargs):
        assert operation == "service.mutate"
        assert kwargs["refresh"] and kwargs["require_known"]
        raise cli.common.CliError("Mutation unavailable", "capability_unavailable", 5)

    monkeypatch.setattr(cli.common, "ensure_can_mutate", denied)
    path = tmp_path / "review.json"
    path.write_text(
        json.dumps({"repository_alias": "repo", "acceptance_criteria": ["check"]})
    )
    args = cli.parser().parse_args(
        [
            "remediation",
            verb,
            "--product",
            "product",
            "--project",
            "project",
            "--service",
            "security",
            "--result-id",
            "result",
            "--artifact-id",
            "patch",
            "--input",
            str(path),
        ]
    )
    with pytest.raises(cli.common.CliError, match="Mutation unavailable"):
        cli.execute(args, Client())


def test_binding_readback_requires_exact_recent_selection():
    from datetime import timedelta
    from l5_services.security_registration import current_continuum

    now = datetime(2026, 1, 1, tzinfo=UTC)
    selection = {
        "integration_ref": {"record_id": "selected"},
        "source_bucket": "example-source",
    }
    binding = SimpleNamespace(
        state="ready",
        gaps=[],
        provider_identity={"account_id": "000000000000"},
        readiness=[
            {
                "kind": "code_review_source_registration",
                "registration": {
                    "service_role": "arn:aws:iam::000000000000:role/native",
                    "bucket": "example-source",
                },
                "observed_at": now.isoformat(),
            },
            {
                "kind": "continuum_integration",
                "selection": selection,
                "observed_at": now.isoformat(),
            },
        ],
    )
    assert current_continuum(binding, {"continuum": selection}, now=now) == selection
    assert (
        current_continuum(
            binding, {"continuum": selection}, now=now + timedelta(minutes=15)
        )
        is None
    )
    assert (
        current_continuum(binding, {"continuum": {"different": True}}, now=now) is None
    )
    binding.readiness.append(binding.readiness[-1])
    assert current_continuum(binding, {"continuum": selection}, now=now) is None
