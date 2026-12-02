"""The ordinary CLI run follows saved branch policy with one retained request key."""

import importlib.util
import json
from copy import deepcopy
from pathlib import Path

import pytest

CLI = Path(__file__).parents[2] / "cli"
spec = importlib.util.spec_from_file_location("continuum_branch_cli", CLI / "adp-service.py")
service = importlib.util.module_from_spec(spec)
spec.loader.exec_module(service)
SCOPE = ["--product", "example-product", "--project", "example-project", "--json"]
BASE = "/v1/products/example-product/projects/example-project/services/security"
KEY = "continuum_branch_cli_0001"
SELECTOR = {
    "tenant_id": "tenant",
    "project_id": "example-project",
    "source_connection_id": "installation",
    "record_type": "repository_branch",
    "record_id": "123",
    "record_revision": "release/current",
}
SOURCE = {**SELECTOR, "record_type": "repository_commit", "record_revision": "a" * 40}
REQUEST = {"configuration_revision": 3, "binding_id": "binding"}
INPUT = {
    **REQUEST,
    "service_id": "security",
    "capability": "vulnerability_remediation",
    "sources": [SOURCE],
    "continuum_target": {"target_id": "00000000-0000-5000-8000-000000000001", "target_sha256": "b" * 64},
}


class Client:
    def __init__(self):
        self.calls = []
        self.configuration = {
            "revision": 3,
            "settings": {
                "continuum_branch_selector": SELECTOR,
                "triggers": [{"kind": "manual", "enabled": True, "capability": "vulnerability_remediation", "binding_id": "binding"}],
            },
        }
        self.prepared = {
            "input": deepcopy(INPUT),
            "target": {**REQUEST, "target_id": INPUT["continuum_target"]["target_id"], "selector": SELECTOR, "source_ref": SOURCE},
        }

    def request(self, method, path, body=None, **kwargs):
        self.calls.append((method, path, deepcopy(body), kwargs))
        if path.endswith("/configuration"):
            return self.configuration
        if path.endswith("/continuum/targets"):
            return self.prepared
        if path.endswith("/runs"):
            return {"run_id": "run"}
        if "/continuum/branches?" in path:
            return {"branches": []}
        raise AssertionError(path)


def run(client, *command):
    return service.execute(service.parser().parse_args([*command, *SCOPE]), client)


@pytest.mark.parametrize("supplied", [None, REQUEST, {**INPUT, "continuum_target": None}])
def test_standard_run_prepares_saved_branch_and_submits_same_key(tmp_path, supplied):
    client = Client()
    flags = []
    if supplied is not None:
        supplied = {key: value for key, value in supplied.items() if value is not None}
        path = tmp_path / "request.json"
        path.write_text(json.dumps(supplied))
        flags = ["--input", str(path)]
    run(client, "run", "--idempotency-key", KEY, *flags)
    assert [path for _, path, _, _ in client.calls] == [BASE + "/configuration", BASE + "/continuum/targets", BASE + "/runs"]
    assert client.calls[1][2] == REQUEST
    assert client.calls[2][2] == INPUT
    assert [kwargs["extra_headers"] for _, _, _, kwargs in client.calls[1:]] == [{"Idempotency-Key": KEY}] * 2


def test_explicit_prepared_replay_uses_original_input_without_current_configuration(tmp_path):
    client = Client()
    path = tmp_path / "prepared.json"
    path.write_text(json.dumps(INPUT))
    run(client, "run", "--input", str(path), "--idempotency-key", KEY)
    assert client.calls == [("POST", BASE + "/runs", INPUT, {"extra_headers": {"Idempotency-Key": KEY}})]


@pytest.mark.parametrize(
    "sources",
    [
        None,
        {},
        [None],
        [],
        [{**SOURCE, "record_id": "456"}],
        [{**SOURCE, "record_type": "document"}],
        [{**SOURCE, "record_revision": "HEAD"}],
        [{**SOURCE, "record_revision": None}],
        [{**SOURCE, "extra": True}],
        [{key: value for key, value in SOURCE.items() if key != "record_revision"}],
    ],
)
def test_changed_or_malformed_repository_cannot_prepare(tmp_path, sources):
    client = Client()
    path = tmp_path / "request.json"
    path.write_text(json.dumps({**REQUEST, "sources": sources}))
    with pytest.raises(service.common.CliError, match="source differs"):
        run(client, "run", "--input", str(path), "--idempotency-key", KEY)
    assert [method for method, _, _, _ in client.calls] == ["GET"]


@pytest.mark.parametrize("changed", ["source", "binding", "proof", "revision"])
def test_unconfirmed_preparation_never_submits_a_run(changed):
    client = Client()
    if changed == "source":
        client.prepared["input"]["sources"] = [{**SOURCE, "record_revision": "c" * 40}]
    elif changed == "binding":
        client.prepared["input"]["binding_id"] = "different"
    elif changed == "proof":
        client.prepared["input"]["continuum_target"]["target_id"] = "different"
    else:
        client.prepared["input"]["configuration_revision"] = 4
    with pytest.raises(service.common.CliError, match="not confirmed"):
        run(client, "run", "--idempotency-key", KEY)
    assert not any(path.endswith("/runs") for _, path, _, _ in client.calls)


def test_fixed_source_legacy_run_keeps_its_request(tmp_path):
    client = Client()
    client.configuration["settings"].pop("continuum_branch_selector")
    original = {key: value for key, value in INPUT.items() if key != "continuum_target"}
    path = tmp_path / "legacy.json"
    path.write_text(json.dumps(original))
    run(client, "run", "--input", str(path), "--idempotency-key", KEY)
    assert client.calls[-1][2] == original
    assert not any(path.endswith("/continuum/targets") for _, path, _, _ in client.calls)


def test_named_continuum_run_and_branch_discovery(tmp_path):
    client = Client()
    run(client, "continuum", "branches", "--source-connection-id", "installation", "--repository-id", "123", "--branch", "release/current")
    assert client.calls[-1][1] == BASE + "/continuum/branches?source_connection_id=installation&repository_id=123&page=1&branch=release%2Fcurrent"
    path = tmp_path / "request.json"
    path.write_text(json.dumps(REQUEST))
    run(client, "continuum", "run", "--input", str(path), "--idempotency-key", KEY)
    assert client.calls[-2][2] == REQUEST and client.calls[-1][2] == INPUT
    assert all(kwargs["extra_headers"]["Idempotency-Key"] == KEY for _, _, _, kwargs in client.calls[-2:])


def test_code_scan_uses_its_own_saved_branch_and_capability(tmp_path):
    client = Client()
    client.configuration["settings"]["code_review_branch_selector"] = {**SELECTOR, "record_revision": "scan"}
    client.prepared["input"]["capability"] = "code_review"
    client.prepared["target"]["capability"] = "code_review"
    request = {**REQUEST, "capability": "code_review"}
    path = tmp_path / "scan.json"
    path.write_text(json.dumps(request))
    run(client, "run", "--input", str(path), "--idempotency-key", KEY)
    assert client.calls[1][2] == request
    assert client.calls[2][2]["capability"] == "code_review"


def test_previous_run_results_keep_exact_run_filter():
    client = Client()
    client.request = lambda method, path, body=None, **kwargs: {"path": path}
    result = run(client, "results", "--run-id", "previous-run", "--limit", "10")
    assert result["detail"]["path"] == BASE + "/results?limit=10&run_id=previous-run"
