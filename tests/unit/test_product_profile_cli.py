"""Synthetic Product driver checks; none supply deployed CLI acceptance."""

from __future__ import annotations

import copy
import hashlib
import importlib
import sys
from pathlib import Path

import pytest

from tests.e2e.cli_uplift import bundle, cases, live, runner, stages

REMOTE = Path(__file__).resolve().parents[1] / "e2e/cli_uplift/remote"
sys.path.insert(0, str(REMOTE))
product_profile = importlib.import_module("product_profile")
common = importlib.import_module("common")


class ProductCli:
    def __init__(self):
        self.calls = []
        self.profile = None

    def run(self, arguments):
        self.calls.append(arguments)
        verb = arguments[1]
        if verb == "create":
            self.profile = {
                "product_id": "owned-product",
                "project_id": "owned-project",
                "tenant_id": "fixture-tenant",
                "revision": 1,
                "product": {
                    "name": arguments[arguments.index("--name") + 1],
                    "purpose": "Installed CLI verification",
                },
            }
        if verb == "list":
            return 0, {"status": "ok", "detail": {"items": [{"id": "owned-product"}]}}
        if verb == "update":
            self.profile["revision"] = 2
            self.profile["product"]["purpose"] = "Installed CLI readback verified"
        if verb == "lifecycle":
            self.profile["revision"] += 1
            if arguments[arguments.index("--action") + 1] == "archive":
                self.profile["archived_at"] = "fixed-clock"
            else:
                self.profile.pop("archived_at")
        return 0, {"status": "ok", "detail": copy.deepcopy(self.profile)}


@pytest.fixture
def fixture(tmp_path):
    binary = tmp_path / "adp"
    binary.write_text("installed wrapper")
    helper = tmp_path / "adp-product.py"
    helper.write_text("installed product helper")
    expected = {
        name: hashlib.sha256((tmp_path / name).read_bytes()).hexdigest()
        for name in ("adp", "adp-product.py")
    }
    config = {
        "cli_path": str(binary),
        "expected_hashes": expected,
        "evaluation_id": "adp-e2e-20261019-220000-aabbcc",
        "org_id": "fixture-tenant",
        "test_user_id": "fixture-owner",
        "product_profile": {
            "owned_mutations_authorized": True,
            "tenant_id": "fixture-tenant",
            "login_user_id": "fixture-owner",
        },
    }
    return config, ProductCli(), {"transcript": []}


def test_installed_cli_roundtrip_uses_independent_api_readback(fixture):
    config, cli, evidence = fixture
    reads = []

    def readback(path):
        reads.append(path)
        return 200, copy.deepcopy(cli.profile)

    product_profile.run_roundtrip(config, cli, readback, evidence)
    assert [call[1] for call in cli.calls] == [
        "create",
        "show",
        "list",
        "update",
        "lifecycle",
        "lifecycle",
    ]
    assert len(reads) >= 5
    assert evidence["success"] is True
    assert [entry["revision"] for entry in evidence["api_readback"]] == [1, 1, 2, 3, 4]


@pytest.mark.parametrize("failure", ["stale_helper", "unowned", "mismatched_api"])
def test_roundtrip_rejects_incomplete_release_or_readback(fixture, failure):
    config, cli, evidence = fixture
    if failure == "stale_helper":
        Path(config["cli_path"]).with_name("adp-product.py").write_text("stale helper")
    if failure == "unowned":
        config["product_profile"]["tenant_id"] = "wrong-tenant"

    def readback(_path):
        observed = copy.deepcopy(cli.profile)
        if failure == "mismatched_api":
            observed["revision"] = 99
        return 200, observed

    with pytest.raises(common.RemoteError):
        product_profile.run_roundtrip(config, cli, readback, evidence)
    assert evidence.get("success") is not True
    if failure != "mismatched_api":
        assert cli.calls == []


def test_roundtrip_selector_dispatches_a_shipped_driver():
    selected = cases.suite_cases("product-profile")
    assert {"PR03-C01", "PR01"} <= {case.id for case in selected}
    assert stages.JOURNEY_DRIVERS["PR03-C01"] == "product_profile_roundtrip"
    assert "product_profile_roundtrip" in bundle.purposes()


def test_product_cli_packet_handoff_documents_callable_selector_and_private_artifact():
    documentation = (
        Path(__file__).resolve().parents[2]
        / "docs/regression-testing/cli-uplift-evaluation.md"
    ).read_text()
    handoff = documentation.split("### Product installed-CLI handoff (#8247)", 1)[1]
    arguments = runner.parse_args(
        ["--config", "protected.json", "--mode", "start", "--suite", "product-profile"]
    )
    assert arguments.mode == "start" and arguments.suite == ["product-profile"]
    assert "PR03-C01" in {case.id for case in cases.suite_cases(arguments.suite[0])}
    assert "python -m tests.e2e.cli_uplift.runner" in handoff
    assert "--mode start --suite product-profile" in handoff
    assert all(
        f'--{option} "${variable}"' in handoff
        for option, variable in (
            ("config", "EVAL_RUN_CONFIG"),
            ("state-dir", "EVAL_STATE_DIR"),
            ("out-dir", "EVAL_OUT_DIR"),
        )
    )
    assert all(
        f"$EVAL_OUT_DIR/{filename}" in handoff
        for filename in (
            "report.json",
            "results.xml",
            "product-profile-cli.private.json",
        )
    )
    assert "CLI_UPLIFT_EVAL_BINDINGS_JSON" in handoff
    assert "CLI_UPLIFT_EVAL_GATEWAY_CATALOG" in handoff
    prose = " ".join(handoff.replace("`", "").split())
    assert "coordinator invokes V03 for that exact run" in prose
    assert "one human accepts or rejects" in prose
    assert '--mode cleanup --config "$EVAL_RUN_CONFIG"' in handoff
    assert '--evaluation-id "$EVALUATION_ID" --restore' in handoff


@pytest.mark.parametrize("use_factory", [False, True])
def test_denial_retry_selector_runs_shipped_driver_after_owned_roundtrip(
    tmp_path, use_factory
):
    from tests.e2e.cli_uplift import cleanup

    selected = cases.suite_cases("product-profile")
    assert [case.id for case in selected if case.id.startswith("PR03-")] == [
        "PR03-C01",
        "PR03-C02",
        "PR03-C03",
    ]
    assert stages.JOURNEY_DRIVERS["PR03-C02"] == "product_profile_denial_retry"
    assert "product_profile_denial_retry" in bundle.purposes()
    evaluation_id = "adp-e2e-20261019-220000-aabbcc"
    owned = {"product_id": "owned-product", "project_id": "owned-project"}
    configuration = {
        "product_profile": {
            "owned_mutations_authorized": True,
            "tenant_id": "fixture-tenant",
            "login_user_id": "fixture-owner",
            "foreign_tenant_id": "foreign-tenant",
            "foreign_user_id": "foreign-user",
            "foreign_fixture_name": "fixture-foreign",
        },
        "platform_account": "000000000101",
        "region": "us-east-1",
        "gateway_url": "https://gateway.example.test/api",
        "sts_endpoint": None,
        "secrets_endpoint": None,
        "expected_revision": "a" * 40,
        "claude_model": "fixture-model",
        "proxy_port": 19191,
        "usage_wait_seconds": 5,
        "cloudtrail_wait_seconds": 5,
        "inference_timeout_seconds": 5,
        "max_output_length": 256,
        "absence_wait_seconds": 5,
    }
    manifest = cleanup.Manifest(
        tmp_path / "manifest.json", evaluation_id, on_change=lambda *_args, **_kw: None
    )
    matrix = cases.new_matrix(("product-profile",))
    context = {
        "document": {
            "instance_id": "owned-host",
            "session": {"org_id": "fixture-tenant", "user_id": "fixture-owner"},
        },
        "matrix": matrix,
        "record": lambda case_id, status, detail: cases.record(
            matrix, case_id, status, detail
        ),
        "evaluation_id": evaluation_id,
        "attempt_id": evaluation_id + "-a1",
        "manifest": manifest,
        "fault": "none",
        "preflight": {},
        "transcript": [],
        "correlation": {},
    }
    calls = []

    def worker(purpose):
        def drive(_instance, ctx):
            calls.append(purpose)
            payload = live._journey_payload(configuration, ctx)
            if purpose == "product_profile_roundtrip":
                assert payload["owned_product"] == {}
                return {
                    "success": True,
                    "owned_product": owned,
                    "cli_events": [
                        {
                            "argv": ["adp", "product", "show"],
                            "exit_code": 0,
                            "output": {},
                        }
                    ]
                    * 6,
                    "api_readback": [
                        {**owned, "revision": revision} for revision in (1, 1, 2, 3, 4)
                    ],
                    "installed_hashes": {"adp": "a" * 64, "adp-product.py": "b" * 64},
                }
            assert purpose == "product_profile_denial_retry"
            assert payload["owned_product"] == owned
            return {
                "success": True,
                "cli_events": [
                    {"argv": ["adp", "product", "show"], "exit_code": 0, "output": {}}
                ],
                "installed_hashes": {"adp": "a" * 64, "adp-product.py": "b" * 64},
                "denials": [{"error_code": "not_found"}] * 3,
                "retry": {"committed_revision": 5},
            }

        return drive

    deleters = {"product_fixture": lambda *_args: None}

    def recovery_factory(actual_cfg, actual_ctx):
        assert actual_cfg is configuration
        assert actual_ctx is context
        return deleters

    stages.journeys_stage(
        configuration,
        {
            "journey": worker,
            "deleters": recovery_factory if use_factory else deleters,
        },
    )(context)
    assert calls == ["product_profile_roundtrip", "product_profile_denial_retry"]
    assert matrix["PR03-C01"]["status"] == cases.PASSED
    assert matrix["PR03-C02"]["status"] == cases.PASSED
    assert len(context["document"]["product_cli_attempts"]) == 2
    assert manifest.read()["resources"][0]["detail"]["case"] == "PR03-C01"


def test_denial_retry_selector_blocks_without_this_attempts_owned_roundtrip():
    matrix = cases.new_matrix(("case:PR03-C02",))
    outcomes = []
    stages.journeys_stage(
        {},
        {
            "deleters": {"product_fixture": lambda *_args: None},
            "journey": lambda _purpose: pytest.fail("worker must not be dispatched"),
        },
    )(
        {
            "document": {"instance_id": "owned-host"},
            "matrix": matrix,
            "record": lambda *result: outcomes.append(result),
        }
    )
    assert outcomes[0][0:2] == ("PR03-C02", cases.BLOCKED)
    assert "verified roundtrip Product" in outcomes[0][2]["detail"]


class NegativeCli:
    def __init__(self, profile, *, foreign=False, duplicate=False):
        self.profile = profile
        self.foreign = foreign
        self.duplicate = duplicate
        self.calls = []

    def run(self, arguments, *, expected=None):
        self.calls.append(arguments)
        verb = arguments[1]
        if self.foreign:
            if verb == "list":
                return 0, {"status": "ok", "detail": {"items": []}}
            return 5, {
                "status": "failed",
                "error": {"code": "not_found", "message": "Not found"},
            }
        if verb == "update" and "stale_" in arguments[-1]:
            return 4, {"status": "failed", "error": {"code": "stale_revision"}}
        if verb == "update" and self.duplicate:
            self.profile["revision"] += 1
        return 0, {"status": "ok", "detail": copy.deepcopy(self.profile)}


@pytest.fixture
def negative_fixture(fixture):
    config, _cli, evidence = fixture
    config["product_profile"]["foreign_tenant_id"] = "other-tenant"
    config["owned_product"] = {
        "product_id": "owned-product",
        "project_id": "owned-project",
    }
    profile = {
        "product_id": "owned-product",
        "project_id": "owned-project",
        "tenant_id": "fixture-tenant",
        "revision": 4,
        "product": {
            "name": "Owned Product " + config["evaluation_id"],
            "purpose": "Installed CLI readback verified",
        },
    }
    cli = NegativeCli(profile)
    foreign = NegativeCli(profile, foreign=True)
    return config, cli, foreign, evidence


def test_denied_and_retried_product_changes_are_read_back(negative_fixture):
    config, cli, foreign, evidence = negative_fixture
    reads = []

    def readback(path):
        reads.append(path)
        return 200, copy.deepcopy(cli.profile)

    def drop(arguments, path, key):
        assert path == "/api/v1/products/owned-product/projects/owned-project"
        assert arguments[-1] == key
        cli.profile["revision"] += 1
        cli.profile["product"]["purpose"] = "Retry reconciled"
        return (
            4,
            {"status": "failed", "error": {"code": "unknown_mutation_outcome"}},
            True,
        )

    product_profile.run_denial_retry(config, cli, foreign, readback, drop, evidence)
    assert evidence["success"] is True
    assert evidence["retry"] == {
        "initial_revision": 4,
        "committed_revision": 5,
        "dropped_exit_code": 4,
        "dropped_error_code": "unknown_mutation_outcome",
        "replay_exit_code": 0,
    }
    assert [(item["command"], item["error_code"]) for item in evidence["denials"]] == [
        ("update", "stale_revision"),
        ("show", "not_found"),
        ("update", "not_found"),
    ]
    assert len(reads) >= 4
    assert [call[1] for call in foreign.calls] == ["show", "update", "list"]


@pytest.mark.parametrize(
    "failure",
    [
        "stale_helper",
        "foreign_disclosure",
        "drop_missing",
        "duplicate_replay",
        "unowned_product",
    ],
)
def test_negative_driver_fails_closed(negative_fixture, failure):
    config, cli, foreign, evidence = negative_fixture
    if failure == "stale_helper":
        Path(config["cli_path"]).with_name("adp-product.py").write_text("stale helper")
    if failure == "unowned_product":
        cli.profile["product"]["name"] = "Unrelated Product"
    if failure == "foreign_disclosure":
        foreign.foreign = False

    def readback(_path):
        return 200, copy.deepcopy(cli.profile)

    def drop(_arguments, _path, _key):
        cli.profile["revision"] += 1
        cli.profile["product"]["purpose"] = "Retry reconciled"
        if failure == "duplicate_replay":
            cli.duplicate = True
        return (
            4,
            {"status": "failed", "error": {"code": "unknown_mutation_outcome"}},
            failure != "drop_missing",
        )

    with pytest.raises(common.RemoteError):
        product_profile.run_denial_retry(config, cli, foreign, readback, drop, evidence)
    assert evidence.get("success") is not True
    if failure in ("stale_helper", "unowned_product"):
        assert cli.calls == []


def test_loopback_relay_drops_one_committed_response_only(monkeypatch):
    import http.client

    from product_profile_proxy import drop_product_response

    requests = []

    class Response:
        status = 200

        def __init__(self):
            self.headers = {"Content-Type": "application/json"}

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            pass

        def read(self):
            return b'{"revision":5}'

    class Opener:
        def open(self, request, timeout):
            assert timeout == 60
            requests.append(
                (
                    request.get_method(),
                    request.full_url,
                    request.get_header("Idempotency-key"),
                )
            )
            return Response()

    monkeypatch.setattr(
        "product_profile_proxy.urllib.request.build_opener", lambda *_args: Opener()
    )
    target = "/api/v1/products/id/projects/pid"
    with drop_product_response(
        "https://gateway.example.test", target, "run-owned-key"
    ) as (url, state):
        port = int(url.rsplit(":", 1)[1])
        for index, key in enumerate(("other-key", "run-owned-key", "run-owned-key")):
            connection = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            connection.request(
                "PATCH", target, body=b"{}", headers={"Idempotency-Key": key}
            )
            if index == 1:
                with pytest.raises(http.client.RemoteDisconnected):
                    connection.getresponse()
            else:
                with connection.getresponse() as response:
                    assert response.status == 200
                    assert response.read() == b'{"revision":5}'
            connection.close()
        assert state == {"forwarded": True, "dropped": True}
    assert len(requests) == 3


def test_missing_product_recovery_blocks_before_creating_anything():
    matrix = cases.new_matrix(("case:PR03-C01",))
    outcomes = []
    context = {
        "document": {"instance_id": "owned-host"},
        "matrix": matrix,
        "record": lambda *result: outcomes.append(result),
    }
    stage = stages.journeys_stage(
        {},
        {
            "deleters": {},
            "journey": lambda _purpose: pytest.fail("worker must not be dispatched"),
        },
    )
    stage(context)
    assert outcomes[0][0:2] == ("PR03-C01", cases.BLOCKED)
    assert "durable, authorized deleter" in outcomes[0][2]["detail"]
    verdict, _reasons = cases.accept(matrix, ("case:PR03-C01",))
    assert verdict != cases.PASSED


def test_product_intent_is_durable_before_remote_dispatch(tmp_path):
    from tests.e2e.cli_uplift import cleanup

    saved = []
    evaluation_id = "adp-e2e-20261019-220000-aabbcc"
    manifest = cleanup.Manifest(
        tmp_path / "owned" / "manifest.json",
        evaluation_id,
        on_change=lambda document, *, critical: saved.append(
            (copy.deepcopy(document), critical)
        ),
    )
    matrix = cases.new_matrix(("case:PR03-C01",))
    outcomes = []

    def worker(_instance, _context):
        assert saved[-1][1] is True
        record = saved[-1][0]["resources"][0]
        assert record["kind"] == "product_fixture" and record["id"] == evaluation_id
        assert (
            saved[-1][0]["diagnostic_intents"]["PR03-C01:" + evaluation_id]
            == record["detail"]
        )
        assert record["detail"] == {
            "evaluation_id": evaluation_id,
            "case": "PR03-C01",
            "criterion": "AC-01",
            "tenant_id": "fixture-tenant",
            "name": "Owned Product " + evaluation_id,
            "create_key": "create_" + evaluation_id,
        }
        return {"success": False, "stage": "blocked"}

    context = {
        "document": {
            "instance_id": "owned-host",
            "session": {"org_id": "fixture-tenant", "user_id": "fixture-owner"},
        },
        "matrix": matrix,
        "record": lambda *result: outcomes.append(result),
        "evaluation_id": evaluation_id,
        "manifest": manifest,
        "fault": "none",
        "transcript": [],
        "correlation": {},
    }
    stage = stages.journeys_stage(
        {
            "product_profile": {
                "owned_mutations_authorized": True,
                "tenant_id": "fixture-tenant",
                "login_user_id": "fixture-owner",
            }
        },
        {
            "deleters": {"product_fixture": lambda *_args: None},
            "journey": lambda _purpose: worker,
        },
    )
    stage(context)
    assert outcomes[0][0:2] == ("PR03-C01", cases.FAILED)
    assert manifest.outstanding()[0]["kind"] == "product_fixture"


def test_product_cleanup_failure_stays_red_and_reused_connections_survive(tmp_path):
    from tests.e2e.cli_uplift import cleanup

    manifest = cleanup.Manifest(tmp_path / "owned" / "manifest.json", "owned-run")
    manifest.record("product_fixture", "owned-run")
    manifest.record("adp_connection", "shared-connection", reused=True)
    ok, _results = cleanup.sweep(manifest, {})
    assert ok is False
    assert manifest.outstanding()[0]["status"] == cleanup.FAILED
    assert manifest.read()["resources"][1]["status"] == cleanup.REUSED

    def failed_cleanup(_identity):
        raise RuntimeError("Product purge is not available")

    ok, _results = cleanup.sweep(manifest, {"product_fixture": failed_cleanup})
    assert ok is False
    assert manifest.outstanding()[0]["status"] == cleanup.FAILED
    assert manifest.read()["resources"][1]["status"] == cleanup.REUSED


def test_durable_manifest_failure_prevents_product_dispatch(tmp_path):
    from tests.e2e.cli_uplift import cleanup

    evaluation_id = "adp-e2e-20261019-220000-aabbcc"

    def unavailable_store(_document, *, critical):
        assert critical is True
        raise RuntimeError("private recovery manifest cannot be published")

    manifest = cleanup.Manifest(
        tmp_path / "owned" / "manifest.json", evaluation_id, on_change=unavailable_store
    )
    called = []
    context = {
        "document": {
            "instance_id": "owned-host",
            "session": {"org_id": "fixture-tenant", "user_id": "fixture-owner"},
        },
        "matrix": cases.new_matrix(("case:PR03-C01",)),
        "record": lambda *result: called.append(result),
        "evaluation_id": evaluation_id,
        "manifest": manifest,
    }
    stage = stages.journeys_stage(
        {
            "product_profile": {
                "owned_mutations_authorized": True,
                "tenant_id": "fixture-tenant",
                "login_user_id": "fixture-owner",
            }
        },
        {
            "deleters": {"product_fixture": lambda *_args: None},
            "journey": lambda _purpose: pytest.fail("worker must not be dispatched"),
        },
    )
    with pytest.raises(RuntimeError, match="cannot be published"):
        stage(context)
    assert not called
    assert (
        manifest.read().get("diagnostic_intents", {}).get("PR03-C01:" + evaluation_id)
    )


def test_cleanup_selector_uses_recovery_sweep_and_retains_failed_attempts(tmp_path):
    from tests.e2e.cli_uplift import cleanup

    assert "PR03-C03" in {case.id for case in cases.suite_cases("product-profile")}
    assert stages.CLEANUP_DRIVERS["PR03-C03"] == "product_fixture"
    assert "PR03-C03" not in stages.JOURNEY_DRIVERS
    evaluation_id = "adp-e2e-20261019-220000-aabbcc"
    revision = "a" * 40
    manifest = cleanup.Manifest(
        tmp_path / "manifest.json", evaluation_id, on_change=lambda *_args, **_kw: None
    )
    manifest.record("product_fixture", evaluation_id, detail={"case": "PR03-C01"})
    manifest.record("adp_connection", "shared-connection", reused=True)
    matrix = cases.new_matrix(("product-profile",))
    cases.record(matrix, "PR03-C01", cases.PASSED)
    owned = {"product_id": "owned-product", "project_id": "owned-project"}
    document = {
        "product_cli_attempts": [
            {
                "case_id": "PR03-C01",
                "attempt_id": evaluation_id + "-a1",
                "requirements_revision": revision,
                "owned_product": owned,
                "status": "passed",
            }
        ]
    }
    context = {
        "document": document,
        "matrix": matrix,
        "evaluation_id": evaluation_id,
        "attempt_id": evaluation_id + "-a1",
        "manifest": manifest,
        "fault": "none",
        "record": lambda case_id, status, detail: cases.record(
            matrix, case_id, status, detail
        ),
    }
    configuration = {"expected_revision": revision}
    fail = stages.cleanup_stage(configuration, {"deleters": lambda *_args: {}})
    assert fail(context) is False
    assert matrix["PR03-C03"]["status"] == cases.FAILED
    assert document["product_cli_attempts"][-1]["cleanup_results"] == [
        {"kind": "product_fixture", "status": cleanup.FAILED}
    ]
    assert manifest.outstanding()[0]["kind"] == "product_fixture"

    cases.record(matrix, "PR03-C03", cases.NOT_RUN)
    context["attempt_id"] = evaluation_id + "-a2"
    owned_products = {evaluation_id}

    def remove_and_verify(identifier):
        assert identifier == evaluation_id
        owned_products.remove(identifier)
        assert identifier not in owned_products

    recover = stages.cleanup_stage(
        configuration,
        {"deleters": lambda *_args: {"product_fixture": remove_and_verify}},
    )
    assert recover(context) is True
    assert not owned_products
    assert matrix["PR03-C03"]["status"] == cases.PASSED
    assert [attempt["status"] for attempt in document["product_cli_attempts"][1:]] == [
        "failed",
        "passed",
    ]
    assert document["product_cli_attempts"][-1]["owned_product"] == owned
    assert manifest.read()["resources"][1]["status"] == cleanup.REUSED


def test_cleanup_selector_rejects_missing_run_owned_fixture(tmp_path):
    from tests.e2e.cli_uplift import cleanup

    evaluation_id = "adp-e2e-20261019-220000-aabbcc"
    manifest = cleanup.Manifest(tmp_path / "manifest.json", evaluation_id)
    manifest.record("adp_connection", "shared-connection", reused=True)
    matrix = cases.new_matrix(("case:PR03-C03",))
    context = {
        "document": {},
        "matrix": matrix,
        "evaluation_id": evaluation_id,
        "attempt_id": evaluation_id + "-a1",
        "manifest": manifest,
        "fault": "none",
        "record": lambda case_id, status, detail: cases.record(
            matrix, case_id, status, detail
        ),
    }
    stage = stages.cleanup_stage(
        {"expected_revision": "a" * 40}, {"deleters": lambda *_args: {}}
    )
    assert stage(context) is True
    assert matrix["PR03-C03"]["status"] == cases.FAILED
    assert context["document"]["product_cli_attempts"][0]["status"] == "failed"
    assert manifest.read()["resources"][0]["status"] == cleanup.REUSED


def product_report_fixture(*, attempts=True, cleanup_ok=True):
    from tests.e2e.cli_uplift import report

    evaluation_id = "adp-e2e-20261019-220000-aabbcc"
    revision = "a" * 40
    matrix = cases.new_matrix(("case:PR03-C01",))
    cases.record(matrix, "PR03-C01", cases.PASSED, {"checks": ["synthetic-only"]})
    supplied = (
        [
            {
                "case_id": "PR03-C01",
                "attempt_id": evaluation_id + "-a1",
                "status": "passed",
                "requirements_revision": revision,
                "cli_events": [
                    {
                        "actor": "owner",
                        "argv": [
                            "adp",
                            "product",
                            "show",
                            "--product",
                            "private-fixture-id",
                            "--json",
                        ],
                        "exit_code": 0,
                        "output": {
                            "status": "ok",
                            "detail": {"product_id": "private-fixture-id"},
                        },
                    }
                ],
                "api_readback": [
                    {"revision": count, "status": 200} for count in (1, 1, 2, 3, 4)
                ],
                "installed_hashes": {"adp": "e" * 64, "adp-product.py": "f" * 64},
            }
        ]
        if attempts
        else []
    )
    document = report.build(
        matrix=matrix,
        suites=("case:PR03-C01",),
        config={"expected_revision": revision},
        evaluation_id=evaluation_id,
        attempt_id=evaluation_id + "-a1",
        cleanup_ok=cleanup_ok,
        timing={
            "started_at": "2026-10-19T22:00:00Z",
            "ended_at": "2026-10-19T22:01:00Z",
            "duration_seconds": 60,
        },
        correlation={},
        transcript=["adp product show --product <redacted> --json"],
        preflight={
            "deployed_revision": revision,
            "expected_release": {
                "files": {"adp": "e" * 64, "adp-product.py": "f" * 64}
            },
            "product_release_check": {
                "source_revision": revision,
                "workflow_revision": "b" * 40,
                "image_digest": "sha256:" + "c" * 64,
                "cli_manifest_sha256": "d" * 64,
            },
        },
        product_cli_attempts=supplied,
    )
    return document, matrix, supplied


def test_private_report_requires_recovery_proof_not_an_extra_cli_command():
    from tests.e2e.cli_uplift import report

    document, _matrix, supplied = product_report_fixture()
    document["product_run_id"] = "product-123456-2"
    document["cases"].append({"id": "PR03-C03", "status": cases.PASSED})
    recovery = {
        "case_id": "PR03-C03",
        "attempt_id": document["attempt_id"],
        "requirements_revision": document["expected_revision"],
        "status": "passed",
        "absence_verified": True,
        "owned_product": {"product_id": "owned-product", "project_id": "owned-project"},
        "cleanup_results": [{"kind": "product_fixture", "status": "deleted"}],
    }
    private = report.product_cli_report(document, [*supplied, recovery])
    assert private["workflow_run_id"] == document["product_run_id"]
    assert not any("PR03-C03 lacks" in failure for failure in private["failures"])
    assert private["attempts"][-1]["cleanup_results"] == recovery["cleanup_results"]

    recovery["absence_verified"] = False
    private = report.product_cli_report(document, [*supplied, recovery])
    assert any("PR03-C03 lacks" in failure for failure in private["failures"])


def test_private_cli_report_keeps_real_command_output_separate(tmp_path):
    import json

    from tests.e2e.cli_uplift import report

    document, matrix, attempts = product_report_fixture()
    assert report.validate(document) == []
    paths = report.write(
        tmp_path,
        document,
        matrix,
        document["evaluation_id"],
        product_cli_attempts=attempts,
        product_run_id="product-123456-2",
    )
    private = Path(paths["product_cli_private"])
    assert private.stat().st_mode & 0o777 == 0o600
    payload = json.loads(private.read_text())
    assert payload["surface"] == "installed-cli"
    assert payload["workflow_run_id"] == "product-123456-2"
    assert "product_run_id" not in document
    assert payload["requirements_revision"] == "a" * 40
    assert payload["workflow_revision"] == "b" * 40
    assert (
        payload["attempts"][0]["cli_events"][0]["output"]["detail"]["product_id"]
        == "private-fixture-id"
    )
    assert payload["status"] == "incomplete"
    assert document["status"] == cases.FAILED
    assert "private-fixture-id" not in Path(paths["report"]).read_text()
    assert "private-fixture-id" not in Path(paths["junit"]).read_text()


@pytest.mark.parametrize(
    "failure", ["missing", "bad_hash", "bad_cleanup", "no_release"]
)
def test_missing_product_cli_evidence_cannot_report_acceptance(failure):
    from tests.e2e.cli_uplift import report

    document, _matrix, attempts = product_report_fixture(
        attempts=failure != "missing", cleanup_ok=failure != "bad_cleanup"
    )
    if failure == "bad_hash":
        attempts[0]["installed_hashes"]["adp"] = "0" * 64
    if failure == "no_release":
        document["preflight"]["product_release_check"].pop("workflow_revision")
    private = report.product_cli_report(document, attempts)
    assert private["status"] == "incomplete"
    assert private["failures"]
    assert document["status"] == cases.FAILED
    assert document["full_acceptance"] is False


def test_private_cli_report_preserves_previous_failed_attempt():
    from tests.e2e.cli_uplift import report

    document, _matrix, attempts = product_report_fixture()
    previous = {
        **attempts[0],
        "attempt_id": document["evaluation_id"] + "-a0",
        "status": "failed",
    }
    private = report.product_cli_report(document, [previous, *attempts])
    assert private["cases"][0]["attempt_ids"] == [
        previous["attempt_id"],
        attempts[0]["attempt_id"],
    ]
    assert [entry["status"] for entry in private["attempts"]] == ["failed", "passed"]


def test_recording_cli_captures_real_json_exit_and_redacted_stderr(monkeypatch):
    import json

    def command(_argv, **_kwargs):
        return (
            4,
            json.dumps({"status": "failed", "error": {"code": "stale_revision"}}),
            "private server message",
        )

    monkeypatch.setattr(common, "bounded", command)
    evidence = {"transcript": []}
    cli = product_profile.RecordingCli(
        "/installed/adp", {}, evidence["transcript"], evidence, "owner"
    )
    code, result = cli.run(["product", "update", "--revision", "1"], expected=None)
    assert code == 4 and result["error"]["code"] == "stale_revision"
    assert evidence["cli_events"][0]["argv"] == [
        "adp",
        "product",
        "update",
        "--revision",
        "1",
        "--json",
    ]
    assert evidence["cli_events"][0]["exit_code"] == 4
    assert evidence["cli_events"][0]["stderr_diagnostic"]["redacted"] == "<redacted>"
    assert "private server message" not in json.dumps(evidence["cli_events"])
