"""Direct, read-only process/schema observation from the owned instance."""

import ast
import errno
import json
import sys
import urllib.error
from copy import deepcopy
from pathlib import Path

import pytest

from tests.e2e.cli_uplift import bundle, cleanup, live, ports

sys.path.insert(0, str(Path(__file__).resolve().parent / "remote"))
import common
import product_probe


SOURCE = "a" * 40
DIGEST = "sha256:" + "b" * 64
SCHEMA = {
    "openapi": "3.1.0",
    "info": {"title": "BedrockGateway"},
    "paths": {},
}
for (path, method), operation in product_probe.OPERATIONS.items():
    SCHEMA["paths"].setdefault(path, {})[method] = {"operationId": operation}


def test_required_probe_operations_match_product_route_source():
    source = (
        Path(__file__).resolve().parents[3] / "modules/gateway/src/products/routes.py"
    )
    tree = ast.parse(source.read_text())
    operations = {}
    for node in tree.body:
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        for decorator in node.decorator_list:
            if not isinstance(decorator, ast.Call) or not isinstance(
                decorator.func, ast.Attribute
            ):
                continue
            if not decorator.args or not isinstance(decorator.args[0], ast.Constant):
                continue
            for keyword in decorator.keywords:
                if keyword.arg == "operation_id" and isinstance(
                    keyword.value, ast.Constant
                ):
                    operations[
                        ("/v1/products" + decorator.args[0].value, decorator.func.attr)
                    ] = keyword.value.value
    assert product_probe.OPERATIONS.items() <= operations.items()


@pytest.fixture
def probe(monkeypatch):
    requests = []
    schemas = [deepcopy(SCHEMA), deepcopy(SCHEMA)]
    inventory = {
        "source_revision": SOURCE,
        "digest": DIGEST,
        "pods": [
            {"uid": "pod-first", "address": "10.1.1.10", "digest": DIGEST},
            {"uid": "pod-second", "address": "10.1.1.11", "digest": DIGEST},
        ],
    }

    class Response:
        status = 200
        headers = {"Content-Type": "application/json; charset=utf-8"}

        def __init__(self, schema):
            self.schema = schema

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return None

        def read(self, limit):
            assert limit == 8 * 1024 * 1024 + 1
            return json.dumps(self.schema).encode()

    class Opener:
        def open(self, request, *, timeout):
            requests.append((request, timeout))
            return Response(schemas[len(requests) - 1])

    def build(*handlers):
        assert len(handlers) == 2
        assert isinstance(handlers[0], product_probe.urllib.request.ProxyHandler)
        assert handlers[0].proxies == {}
        assert isinstance(handlers[1], product_probe.NoRedirect)
        return Opener()

    monkeypatch.setattr(product_probe.urllib.request, "build_opener", build)
    return (
        {
            "product_cases": "api_product_lifecycle",
            "expected_revision": SOURCE,
            "product_inventory": inventory,
        },
        schemas,
        requests,
    )


def test_every_pod_process_exposes_the_same_product_schema(probe):
    config, _schemas, requests = probe
    evidence = {}
    product_probe.execute(config, evidence)
    assert evidence["success"] is True
    assert evidence["source_revision"] == SOURCE
    assert len(evidence["pods"]) == 2
    assert {item["uid"] for item in evidence["pods"]} == {"pod-first", "pod-second"}
    assert len({item["schema_sha256"] for item in evidence["pods"]}) == 1
    assert [request.full_url for request, _timeout in requests] == [
        "http://10.1.1.10:8080/openapi.json",
        "http://10.1.1.11:8080/openapi.json",
    ]
    assert all(
        request.get_method() == "GET" and timeout == 10 for request, timeout in requests
    )
    assert "access_token" not in json.dumps(common.redact(evidence))


@pytest.fixture
def dispatch(probe, tmp_path):
    config, _schemas, requests = probe
    run_id = "adp-e2e-20261020-113000-abcdef"
    instance_id = "i-owned-instance"
    account = "000000000000"
    region = "us-east-1"
    manifest = cleanup.Manifest(
        tmp_path / "run.json", run_id, on_change=lambda *_args, **_kwargs: None
    )
    manifest.record("ec2_instance", instance_id, account=account, region=region)
    cfg = {
        "gateway_url": "https://gateway.example.invalid",
        "platform_account": account,
        "region": region,
        "expected_revision": SOURCE,
        "product_cases": config["product_cases"],
    }
    payload = {
        **config,
        "instance_id": instance_id,
        "evaluation_id": run_id,
        "gateway_url": cfg["gateway_url"],
        "platform_account": account,
        "region": region,
        "work_dir": bundle.REMOTE_DIR,
    }
    return cfg, payload, manifest, requests


def test_protected_process_probe_dispatch_checks_instance_and_receipt(dispatch):
    cfg, payload, manifest, requests = dispatch
    sent = []

    class Ssm:
        def json_result(self, instance, commands, *, purpose, timeout):
            sent.append((instance, commands, purpose))
            receipt = {}
            product_probe.execute(payload, receipt)
            return {"Status": "Success"}, receipt

    runner = live._run_worker(Ssm(), cfg, lambda *_args: sent.append("install"))
    result = runner(payload["instance_id"], "product_probe", payload, manifest=manifest)
    assert result["success"] is True and len(result["pods"]) == len(requests) == 2
    assert sent[0] == "install"
    assert sent[1][0] == payload["instance_id"]
    assert sent[1][2] == "product_probe"
    assert "product_probe" in bundle.purposes()


@pytest.mark.parametrize(
    "change",
    [
        "no_manifest",
        "wrong_instance",
        "wrong_source",
        "wrong_selection",
        "wrong_account",
        "wrong_origin",
        "missing_inventory",
        "missing_uid",
        "duplicate_uid",
        "wrong_digest",
    ],
)
def test_protected_process_probe_refuses_unowned_payload_before_ssm(dispatch, change):
    cfg, payload, manifest, _requests = dispatch
    if change == "no_manifest":
        manifest = None
    elif change == "wrong_instance":
        payload["instance_id"] = "i-foreign-instance"
    elif change == "wrong_source":
        payload["product_inventory"]["source_revision"] = "c" * 40
    elif change == "wrong_selection":
        payload["product_cases"] = "api_denial_oracle"
    elif change == "wrong_account":
        payload["platform_account"] = "000000000001"
    elif change == "wrong_origin":
        payload["gateway_url"] = "https://foreign.example.invalid"
    elif change == "missing_uid":
        payload["product_inventory"]["pods"][0].pop("uid")
    elif change == "duplicate_uid":
        payload["product_inventory"]["pods"][1]["uid"] = "pod-first"
    elif change == "wrong_digest":
        payload["product_inventory"]["pods"][0]["digest"] = "sha256:" + "f" * 64
    else:
        del payload["product_inventory"]
    sent = []
    runner = live._run_worker(object(), cfg, lambda *_args: sent.append("install"))
    with pytest.raises(ports.PortError, match="Product process probe dispatch"):
        runner("i-owned-instance", "product_probe", payload, manifest=manifest)
    assert sent == []


@pytest.mark.parametrize(
    "change",
    ["failed", "wrong_revision", "missing_pod", "wrong_uid", "different_schema"],
)
def test_protected_process_probe_refuses_false_receipt(dispatch, change):
    cfg, payload, manifest, _requests = dispatch
    receipt = {
        "success": True,
        "source_revision": SOURCE,
        "pods": [
            {"uid": pod["uid"], "schema_sha256": "a" * 64}
            for pod in payload["product_inventory"]["pods"]
        ],
    }
    if change == "failed":
        receipt["success"] = False
    elif change == "wrong_revision":
        receipt["source_revision"] = "c" * 40
    elif change == "missing_pod":
        receipt["pods"].pop()
    elif change == "wrong_uid":
        receipt["pods"][1]["uid"] = "foreign-pod"
    else:
        receipt["pods"][1]["schema_sha256"] = "b" * 64

    class Ssm:
        def json_result(self, *args, **kwargs):
            return {"Status": "Success"}, receipt

    runner = live._run_worker(Ssm(), cfg, lambda *_args: None)
    with pytest.raises(ports.PortError, match="every selected serving pod"):
        runner(payload["instance_id"], "product_probe", payload, manifest=manifest)


@pytest.mark.parametrize(
    "change",
    [
        "wrong_case",
        "wrong_revision",
        "missing_pods",
        "public_ip",
        "loopback",
        "duplicate_ip",
        "duplicate_uid",
        "wrong_digest",
        "malformed_address",
    ],
)
def test_invalid_inventory_never_reaches_the_network(probe, change):
    config, _schemas, requests = probe
    inventory = config["product_inventory"]
    if change == "wrong_case":
        config["product_cases"] = "unreviewed_case"
    elif change == "wrong_revision":
        inventory["source_revision"] = "c" * 40
    elif change == "missing_pods":
        inventory["pods"] = []
    elif change == "public_ip":
        inventory["pods"][0]["address"] = "8.8.8.8"
    elif change == "loopback":
        inventory["pods"][0]["address"] = "127.0.0.1"
    elif change == "duplicate_ip":
        inventory["pods"][1]["address"] = "10.1.1.10"
    elif change == "duplicate_uid":
        inventory["pods"][1]["uid"] = "pod-first"
    elif change == "wrong_digest":
        inventory["pods"][1]["digest"] = "sha256:" + "f" * 64
    else:
        inventory["pods"][0]["address"] = "10.1.1.10/path"
    with pytest.raises(common.RemoteError):
        product_probe.execute(config, {})
    assert requests == []


@pytest.mark.parametrize(
    "change", ["missing_route", "wrong_title", "mismatched_schema", "failed_read"]
)
def test_unavailable_or_inconsistent_pod_refuses_process_proof(
    probe, monkeypatch, change
):
    config, schemas, requests = probe
    if change == "missing_route":
        schemas[0]["paths"].pop("/v1/products")
    elif change == "wrong_title":
        schemas[0]["info"]["title"] = "OtherService"
    elif change == "mismatched_schema":
        schemas[1]["info"]["version"] = "stale"
    else:

        def unavailable(*_handlers):
            class Opener:
                def open(self, request, *, timeout):
                    raise urllib.error.URLError("unreachable")

            return Opener()

        monkeypatch.setattr(product_probe.urllib.request, "build_opener", unavailable)
    with pytest.raises(common.RemoteError, match="schema|unavailable"):
        product_probe.execute(config, {})
    assert len(requests) == (
        0 if change == "failed_read" else 1 if change != "mismatched_schema" else 2
    )


def test_denial_selection_reads_same_private_serving_pods(probe):
    config, _schemas, requests = probe
    config["product_cases"] = "api_product_lifecycle,api_denial_oracle"
    evidence = {}
    product_probe.execute(config, evidence)
    assert evidence["product_cases"] == config["product_cases"]
    assert evidence["success"] is True
    assert len(requests) == len(config["product_inventory"]["pods"])


def test_protected_denial_probe_requires_matched_selection_and_receipt(dispatch):
    cfg, payload, manifest, requests = dispatch
    cfg["product_cases"] = "api_product_lifecycle,api_denial_oracle"
    payload["product_cases"] = cfg["product_cases"]

    class Ssm:
        def json_result(self, *_args, **_kwargs):
            evidence = {}
            product_probe.execute(payload, evidence)
            return {"Status": "Success"}, evidence

    runner = live._run_worker(Ssm(), cfg, lambda *_args: None)
    result = runner(payload["instance_id"], "product_probe", payload, manifest=manifest)
    assert result["product_cases"] == payload["product_cases"]
    assert result["success"] is True
    assert len(result["pods"]) == len(requests)


@pytest.mark.parametrize("wrong", ["selection", "receipt"])
def test_protected_denial_probe_refuses_case_mismatch(dispatch, wrong):
    cfg, payload, manifest, _requests = dispatch
    payload["product_cases"] = "api_product_lifecycle,api_denial_oracle"
    cfg["product_cases"] = (
        "api_product_lifecycle"
        if wrong == "selection"
        else "api_product_lifecycle,api_denial_oracle"
    )
    calls = []

    class Ssm:
        def json_result(self, *_args, **_kwargs):
            calls.append("dispatched")
            return {"Status": "Success"}, {
                "success": True,
                "source_revision": SOURCE,
                "product_cases": "api_product_lifecycle",
                "pods": [
                    {"uid": pod["uid"], "schema_sha256": "a" * 64}
                    for pod in payload["product_inventory"]["pods"]
                ],
            }

    runner = live._run_worker(Ssm(), cfg, lambda *_args: None)
    with pytest.raises(ports.PortError, match="Product process probe"):
        runner(payload["instance_id"], "product_probe", payload, manifest=manifest)
    assert calls == ([] if wrong == "selection" else ["dispatched"])


def test_unavailable_pod_names_the_transport_and_never_quotes_the_peer(
    probe, monkeypatch
):
    """A refusal has to say WHY, without publishing a single peer-supplied byte.

    "Product pod schema is unavailable" on its own cost a whole live run: it
    cannot distinguish a closed network path from a process that is not
    listening from a non-2xx answer, so the next repair is a guess.
    """
    config, _schemas, _requests = probe
    pauses = []

    def refused(*_handlers):
        class Opener:
            def open(self, request, *, timeout):
                raise ConnectionRefusedError(errno.ECONNREFUSED, "token-bearing text")

        return Opener()

    monkeypatch.setattr(product_probe.urllib.request, "build_opener", refused)
    monkeypatch.setattr(product_probe.time, "sleep", pauses.append)
    monkeypatch.setattr(product_probe, "_reachable", lambda _address: "tcp=open")
    with pytest.raises(common.RemoteError) as refusal:
        product_probe.execute(config, {})
    message = str(refusal.value)
    assert message.startswith("Product pod schema is unavailable")
    assert "ECONNREFUSED" in message and "tcp=open" in message
    assert "token-bearing text" not in message
    assert pauses == [product_probe.RETRY_PAUSE] * (len(product_probe.ATTEMPTS) - 1)


def test_cold_first_schema_build_is_retried_rather_than_called_unavailable(
    probe, monkeypatch
):
    config, _schemas, _requests = probe
    attempts = []

    def flaky(*_handlers):
        class Response:
            status = 200
            headers = {"Content-Type": "application/json"}

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return None

            def read(self, _limit):
                return json.dumps(SCHEMA).encode()

        class Opener:
            def open(self, request, *, timeout):
                attempts.append(timeout)
                if len(attempts) % 2:
                    raise TimeoutError("timed out")
                return Response()

        return Opener()

    monkeypatch.setattr(product_probe.urllib.request, "build_opener", flaky)
    monkeypatch.setattr(product_probe.time, "sleep", lambda _seconds: None)
    evidence = {}
    product_probe.execute(config, evidence)
    assert evidence["success"] is True
    assert len(evidence["pods"]) == 2
    assert attempts == [10, 30, 10, 30]
