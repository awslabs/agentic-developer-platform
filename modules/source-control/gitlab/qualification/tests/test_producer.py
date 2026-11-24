"""Offline ownership, plan and authenticated native-producer regression checks."""
import base64
import copy
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace
from unittest.mock import Mock
import zipfile

import pytest

HERE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(HERE))
import producer  # noqa: E402
import fixture_handler  # noqa: E402

ROOT = HERE.parents[3]
LAMBDA = ROOT / "modules/agent-factory/webhook-ingress/lambda"


def binding():
    return {"human_id": 12, "agent_user_id": 44, "project_id": 8, "issue_iid": 3, "group_id": 5,
            "product_id": "product", "tenant_id": "tenant", "adp_project_id": "adp-project",
            "home_path": "tenant/product", "repo": "tenant/product/repo", "instance": "https://gitlab.example.test",
            "credential_secret_arn": "arn:aws:secretsmanager:us-east-1:123456789012:secret:owned-bot-AbCdEf",
            "producer_role_arn": "arn:aws:iam::123456789012:role/adp-dev-glq-0123456789abcdef",
            "personas": ["agent-codex-developer"]}


class Gitlab:
    def __init__(self):
        self.data = {
            "/api/v4/user": {"id": 12, "is_admin": False, "state": "active", "bot": False},
            "/api/v4/projects/8": {"id": 8, "path_with_namespace": "tenant/product/repo", "visibility": "private", "archived": False},
            "/api/v4/projects/8/issues/3": {"project_id": 8, "iid": 3, "state": "opened"},
            "/api/v4/users/44": {"id": 44, "state": "active", "bot": True},
            "/api/v4/projects/8/members/all": [{"id": 12, "access_level": 40}, {"id": 44, "access_level": 30}],
        }

    def call(self, method, path):
        assert method == "GET"
        return self.data[path]

    def pages(self, path):
        return self.data[path]


class Adp:
    def __init__(self):
        self.data = {"/v1/products/product/gitlab": {"status": "ready", "group_id": 5, "url": "https://gitlab.example.test/tenant/product"},
                     "/v1/products/product/gitlab/automation": {"enabled": False, "credential_preparation_project_id": 8, "default_project_id": "adp-project",
                                                               "status": "credentials_ready", "repositories": [{"project_id": 8, "agent_user_id": 44, "status": "credentials_ready"}]}}

        self.data["/me/persona-models/explain/agent-codex-developer"] = {
            "persona_key": "agent-codex-developer", "effective_model_id": "openai.gpt-6-luna", "effective_is_candidate": False,
            "harness_contract_revision": "0.155.1"}
        self.data["/me/persona-models/catalog?persona_key=agent-codex-developer&require_evidence=true"] = {
            "persona_key": "agent-codex-developer", "models": [{"canonical_model_id": "openai.gpt-6-luna", "selectable": True,
            "invocable": True, "evidence": {"stale": False}, "harness_contract_revision": "0.155.1"}]}

    def call(self, method, path):
        assert method == "GET"
        return self.data[path]


def test_native_readiness_uses_product_human_and_prepared_bot_without_reading_tokens():
    producer.check_native(binding(), Gitlab(), Adp())


@pytest.mark.parametrize("cleanup", [False, True])
def test_native_ordinary_human_response_with_omitted_admin_flag(cleanup):
    # GitLab omits is_admin from the real ordinary current-user response.
    gitlab = Gitlab()
    del gitlab.data["/api/v4/user"]["is_admin"]
    gitlab.pages = Mock(wraps=gitlab.pages)
    producer.check_native(binding(), gitlab, Adp(), cleanup=cleanup)
    if not cleanup:
        gitlab.pages.assert_called_once_with("/api/v4/projects/8/members/all")


@pytest.mark.parametrize("cleanup", [False, True])
@pytest.mark.parametrize("field,value", [
    ("id", 13), ("id", "12"), ("state", "blocked"), ("state", None),
    ("bot", True), ("bot", None), ("bot", 0), ("bot", "false"),
    ("user_type", "project_bot"), ("user_type", "service"),
])
def test_omitted_admin_flag_keeps_exact_active_human_guards(cleanup, field, value):
    gitlab = Gitlab()
    del gitlab.data["/api/v4/user"]["is_admin"]
    gitlab.data["/api/v4/user"][field] = value
    with pytest.raises(producer.Refused, match="exact ordinary native human"):
        producer.check_native(binding(), gitlab, Adp(), cleanup=cleanup)


@pytest.mark.parametrize("path", ["/api/v4/user", "/api/v4/users/44"])
@pytest.mark.parametrize("value", [True, None, 0, 1, "false", "true", [], {}])
def test_native_admin_flag_rejects_admin_and_malformed_values(path, value):
    gitlab = Gitlab()
    gitlab.data[path]["is_admin"] = value
    with pytest.raises(producer.Refused):
        producer.check_native(binding(), gitlab, Adp())


@pytest.mark.parametrize("value", [None, 0, 30, 39, "40", True])
def test_omitted_admin_flag_still_requires_native_maintainer(value):
    gitlab = Gitlab()
    del gitlab.data["/api/v4/user"]["is_admin"]
    gitlab.data["/api/v4/projects/8/members/all"][0]["access_level"] = value
    with pytest.raises(producer.Refused, match="project Maintainer"):
        producer.check_native(binding(), gitlab, Adp())


def test_omitted_admin_flag_refuses_missing_human_membership():
    gitlab = Gitlab()
    del gitlab.data["/api/v4/user"]["is_admin"]
    gitlab.data["/api/v4/projects/8/members/all"] = [{"id": 44, "access_level": 30}]
    with pytest.raises(producer.Refused, match="project Maintainer"):
        producer.check_native(binding(), gitlab, Adp())


def test_native_human_id_does_not_accept_boolean_as_integer():
    gitlab = Gitlab()
    selected = binding()
    selected["human_id"] = 1
    gitlab.data["/api/v4/user"]["id"] = True
    gitlab.data["/api/v4/projects/8/members/all"][0]["id"] = 1
    with pytest.raises(producer.Refused, match="exact ordinary native human"):
        producer.check_native(selected, gitlab, Adp())


@pytest.mark.parametrize("path,field,value", [
    ("/api/v4/user", "is_admin", True), ("/api/v4/user", "id", 13), ("/api/v4/user", "bot", True),
    ("/api/v4/projects/8", "path_with_namespace", "another/product/repo"), ("/api/v4/projects/8", "visibility", "public"),
    ("/api/v4/projects/8/issues/3", "project_id", 9), ("/api/v4/users/44", "bot", False),
    ("/api/v4/users/44", "state", "blocked"),
])
def test_native_identity_changes_refuse(path, field, value):
    gitlab = Gitlab()
    gitlab.data[path][field] = value
    with pytest.raises(producer.Refused):
        producer.check_native(binding(), gitlab, Adp())


@pytest.mark.parametrize("field,value", [("enabled", True), ("status", "credentials_expired"), ("credential_preparation_project_id", 9),
                                        ("default_project_id", "substituted-project")])
def test_ordinary_enrollment_and_stale_preparation_cannot_be_used(field, value):
    adp = Adp()
    adp.data["/v1/products/product/gitlab/automation"][field] = value
    with pytest.raises(producer.Refused):
        producer.check_native(binding(), Gitlab(), adp)


def test_hook_guard_refuses_unknown_ordinary_and_url_only_adoption():
    owned = {"id": 42, "url": "https://fixture.example.test/dev/gitlab"}
    hook = {**owned, "note_events": True, "enable_ssl_verification": True}
    producer.check_hooks([hook, {"id": 99, "note_events": False}], owned)
    for hooks, identity in [([hook], None), ([{"id": 1}], None), ([{**hook, "id": 43}], owned),
                            ([{**hook, "url": "https://ordinary.example.test"}], owned),
                            ([{**hook, "enable_ssl_verification": False}], owned),
                            ([hook, {"id": 99, "note_events": True}], owned)]:
        with pytest.raises(producer.Refused):
            producer.check_hooks(hooks, identity)


def test_clone_patch_clears_inherited_root_sources_preserves_secret_refs_and_fences_uid():
    deployment = {"metadata": {"uid": "owned-uid", "resourceVersion": "18"},
                  "spec": {"template": {"spec": {"containers": [{"name": "bedrockgateway", "env": [
                      {"name": "SECRET", "valueFrom": {"secretKeyRef": {"name": "retained", "key": "key"}}},
                      {"name": "ADP_MODEL_ROOT_BINDINGS_PARAMETER", "value": "/ordinary/roots"},
                      {"name": "ADP_GITLAB_AUTOMATION_TABLE", "value": "ordinary-table"}]}]}}}}
    before = copy.deepcopy(deployment)
    patch = producer.clone_patch(deployment, binding())
    assert deployment == before
    assert patch[:2] == [{"op": "test", "path": "/metadata/uid", "value": "owned-uid"},
                         {"op": "test", "path": "/metadata/resourceVersion", "value": "18"}]
    env = patch[2]["value"]
    assert env[0] == before["spec"]["template"]["spec"]["containers"][0]["env"][0]
    values = {e["name"]: e.get("value") for e in env}
    assert values["ADP_MODEL_ROOT_BINDINGS_PARAMETER"] == values["ADP_GITLAB_AUTOMATION_TABLE"] == ""
    assert json.loads(values["ADP_MODEL_ROOT_BINDINGS"]) == [producer.root_binding(binding())]


def plan(stage="full"):
    addresses = {"aws_secretsmanager_secret.webhook"} if stage == "container" else producer.ADDRESSES
    return {"resource_changes": [{"address": a, "change": {"actions": ["create"], "after": {"policy": "{}"}, "after_unknown": {}}} for a in sorted(addresses)]}


def test_plan_requires_complete_exact_root_and_materialized_iam():
    producer.review_plan(plan("container"), "container")
    producer.review_plan(plan(), "full")
    for change in ["foreign", "missing", "replace", "unknown"]:
        document = plan()
        if change == "foreign":
            document["resource_changes"][0]["address"] = "aws_iam_role.ordinary"
        elif change == "missing":
            document["resource_changes"].pop()
        elif change == "replace":
            document["resource_changes"][0]["change"]["actions"] = ["delete", "create"]
        else:
            next(c for c in document["resource_changes"] if c["address"] in producer.IAM)["change"]["after_unknown"] = {"policy": True}
        with pytest.raises(producer.Refused):
            producer.review_plan(document, "full")


def cleanup_plan(tmp_path):
    package = tmp_path / "predicate-package.zip"
    package.write_bytes(b"original package")
    values = {"run_nonce": "0123456789abcdef", "source_sha": "a" * 40, "webhook_token": "t" * 43,
              "account_id": "123456789012", "aws_region": "us-east-1", "environment": "dev",
              "control_endpoint": "https://abc123.execute-api.us-east-1.amazonaws.com/dev/internal/v1/agent",
              "queue_arn": "arn:aws:sqs:us-east-1:123456789012:adp-dev-w2-fixture-example.fifo",
              "queue_url": "https://sqs.us-east-1.amazonaws.com/123456789012/adp-dev-w2-fixture-example.fifo",
              "lambda_zip": str(package), "lambda_zip_sha256": producer.digest(package)}
    addresses = [{"kind": "resource", "mode": "managed", "name": "webhook",
                  "to_display": "aws_secretsmanager_secret.webhook", "type": "aws_secretsmanager_secret"}]
    addresses += [{"kind": "var", "name": name, "to_display": "var." + name}
                  for name in ("run_nonce", "source_sha", "webhook_token")]
    return {"complete": True, "errored": False, "checks": [{"address": a, "status": "unknown"} for a in addresses],
            "variables": {k: {"value": v} for k, v in values.items()},
            "resource_changes": [{"address": "aws_lambda_function.producer[0]",
                                  "change": {"actions": ["delete"], "before": {"id": "owned"}}}]}


def test_cleanup_requires_original_ids_and_complete_owned_set(tmp_path):
    document = cleanup_plan(tmp_path)
    owned = {"aws_lambda_function.producer[0]": "owned"}
    producer.review_plan(document, "cleanup", owned)
    for changed in [{"aws_lambda_function.producer[0]": "replacement"}, {}, {**owned, "aws_iam_role.producer[0]": "orphan"}]:
        with pytest.raises(producer.Refused):
            producer.review_plan(document, "cleanup", changed)


def test_package_parity_covers_handler_auth_common_and_filter(tmp_path):
    archive = tmp_path / "producer.zip"
    with zipfile.ZipFile(archive, "w") as zipped:
        for directory, prefix in [(LAMBDA / "gitlab", ""), (LAMBDA / "common", "common/")]:
            for path in directory.rglob("*.py"):
                zipped.write(path, prefix + path.relative_to(directory).as_posix())
        zipped.write(HERE / "fixture_handler.py", "fixture_handler.py")
    producer.verify_package(archive)
    with zipfile.ZipFile(archive, "a") as zipped:
        zipped.writestr("handler.py", "# forged authentication substitute")
    with pytest.raises(producer.Refused, match="duplicate"):
        producer.verify_package(archive)


@pytest.fixture
def actual_handler(monkeypatch):
    monkeypatch.syspath_prepend(str(LAMBDA))
    monkeypatch.syspath_prepend(str(LAMBDA / "gitlab"))
    for name in list(sys.modules):
        if name == "handler" or name == "event_parser" or name == "common" or name.startswith("common."):
            monkeypatch.delitem(sys.modules, name)
    monkeypatch.setenv("FIXTURE_PROJECT_ID", "8")
    monkeypatch.setenv("FIXTURE_HUMAN_ID", "12")
    monkeypatch.setenv("FIXTURE_ISSUE_IID", "3")
    monkeypatch.setenv("FIXTURE_EXPIRES_AT", "4102444800")
    monkeypatch.setenv("FIXTURE_NOTE_MARKER", "<!-- adp-qualification:0123456789abcdef -->")
    monkeypatch.setenv("ADP_GITLAB_MODEL_POLICY_ENABLED", "true")
    monkeypatch.delenv("ADP_GITLAB_PROJECT_REGISTRY_ENABLED", raising=False)
    monkeypatch.delenv("ADP_GITLAB_AUTOMATION_TABLE", raising=False)
    monkeypatch.setenv("SUBMIT_QUEUE_URL", "https://sqs.us-east-1.amazonaws.com/123456789012/adp-dev-w2-fixture-test.fifo")
    monkeypatch.setenv("GITLAB_WEBHOOK_SECRET_ARN", "arn:aws:secretsmanager:us-east-1:123456789012:secret:fixture-AbCdEf")
    monkeypatch.setenv("ADP_AGENT_CONTROL_ENDPOINT", "https://fixture.execute-api.us-east-1.amazonaws.com/dev/internal/v1/agent")
    import handler
    from common import sqs_publisher, model_root_client
    token = "native-test-project-token-" + "x" * 32
    secret = Mock()
    secret.get_secret.return_value = json.dumps([{"instance": "https://gitlab.example.test", "project_id": 8, "token": token}])
    monkeypatch.setattr(handler, "_secrets_mod", secret)
    monkeypatch.setattr(handler, "_webhook_secret", None)
    sqs = Mock()
    sqs.send_message.return_value = {"MessageId": "actual-publisher-test-message"}
    monkeypatch.setattr(sqs_publisher, "_sqs", sqs)
    return SimpleNamespace(native=handler, sqs=sqs, roots=model_root_client, token=token)


def event(token):
    return {"headers": {"X-Gitlab-Token": token}, "body": json.dumps({
        "object_kind": "note", "project": {"id": 8, "path_with_namespace": "tenant/product/repo"},
        "user": {"id": 12, "username": "ordinary-human", "name": "Human", "bot": False},
        "issue": {"iid": 3, "state": "opened"}, "object_attributes": {"id": 18, "noteable_type": "Issue", "created_at": "2026-11-23T01:00:00Z",
        "note": "@agent-codex-developer exercise fixture\n<!-- adp-qualification:0123456789abcdef -->"}})}


@pytest.mark.parametrize("kind", ["expired", "project", "human", "issue", "bot", "marker", "wrong-token", "malformed", "oversize", "bad-base64"])
def test_real_auth_and_fixture_scope_refuse_before_admission_or_queue(actual_handler, monkeypatch, kind):
    request = event(actual_handler.token)
    payload = json.loads(request["body"])
    if kind == "expired":
        monkeypatch.setenv("FIXTURE_EXPIRES_AT", "1")
    elif kind in ("project", "human", "issue"):
        payload[{"project": "project", "human": "user", "issue": "issue"}[kind]]["iid" if kind == "issue" else "id"] = 99
    elif kind == "bot":
        payload["user"]["bot"] = True
    elif kind == "marker":
        payload["object_attributes"]["note"] = "@agent-codex-developer no fixture marker"
    elif kind == "wrong-token":
        request["headers"]["X-Gitlab-Token"] = "wrong"
    request["body"] = json.dumps(payload)
    if kind == "malformed":
        request["body"] = "[[]]"
    if kind == "oversize":
        request["body"] = "x" * 100000
    if kind == "bad-base64":
        request.update(body="%%%", isBase64Encoded=True)
    opener = Mock(side_effect=AssertionError("scope/auth failure must not admit"))
    monkeypatch.setattr(actual_handler.roots.urllib.request, "build_opener", opener)
    result = fixture_handler.handler(request, None)
    assert result["statusCode"] in (401, 403)
    opener.assert_not_called()
    actual_handler.sqs.send_message.assert_not_called()


@pytest.mark.parametrize("outcome", ["accepted", "denied", "unknown", "wrong-envelope", "long-lived-credentials"])
def test_unchanged_handler_signs_actual_session_and_only_publishes_admitted_bytes(actual_handler, monkeypatch, outcome):
    from botocore.credentials import Credentials
    credentials = Credentials("test-lambda-access-key", "test-lambda-secret-key", None if outcome == "long-lived-credentials" else "test-lambda-session")
    monkeypatch.setattr(actual_handler.roots.botocore.session, "get_session", lambda: SimpleNamespace(get_credentials=lambda: credentials))
    observed = {}

    class Response:
        status = 200
        def __enter__(self):
            return self
        def __exit__(self, *args):
            pass
        def read(self, limit):
            return observed["response"]

    def open_request(request, timeout):
        headers = {k.lower(): v for k, v in request.header_items()}
        assert "Credential=test-lambda-access-key/" in headers["authorization"]
        assert headers["x-amz-security-token"] == "test-lambda-session"
        proof = json.loads(base64.b64decode(headers["x-adp-producer-proof"]))
        assert proof["x-adp-work-invocation"] == hashlib.sha256(request.data).hexdigest()
        assert "Credential=test-lambda-access-key/" in proof["authorization"]
        assert proof["x-amz-security-token"] == "test-lambda-session"
        if outcome in ("denied", "unknown"):
            raise OSError(outcome)
        document = json.loads(request.data)
        assert document["source"] == "gitlab" and document["subject"] == "12" and document["project_id"] == 8
        final = document["envelope"]
        final["tenant_id"] = "tenant"
        final["payload"]["source"]["instance"] = "https://gitlab.example.test"
        final["source_was_authenticated"] = True
        if outcome == "wrong-envelope":
            final["message_id"] = "substituted"
        text = producer.canonical(final)
        observed["canonical"] = text
        observed["response"] = producer.canonical({"envelope_json": text, "envelope": final}).encode()
        return Response()

    monkeypatch.setattr(actual_handler.roots.urllib.request, "build_opener", lambda *args: SimpleNamespace(open=open_request))
    result = fixture_handler.handler(event(actual_handler.token), None)
    if outcome == "accepted":
        assert result["statusCode"] == 200 and json.loads(result["body"])["status"] == "accepted"
        assert actual_handler.sqs.send_message.call_args.kwargs["MessageBody"] == observed["canonical"]
    else:
        assert result["statusCode"] == 500
        actual_handler.sqs.send_message.assert_not_called()


def lifecycle(tmp_path, **overrides):
    config = {**binding(), "account_id": "123456789012", "aws_profile": "fixture-test", "operator_arn": "arn:aws:iam::123456789012:role/operator",
              "aws_region": "us-east-1", "environment": "dev", "run_id": "w2-test", "run_nonce": "0123456789abcdef",
              "source_sha": "a" * 40, "gateway_origin": "https://adp.example.test", "expires_at": 4102444800, "state_bucket": "fixture-state",
              "ledger": str(tmp_path / "ledger.json")}
    config.update(overrides)
    producer.ownership.init_ledger(Path(config["ledger"]), config["run_id"], config["account_id"], config["aws_region"], config["run_nonce"])
    path = tmp_path / "config.json"
    path.write_text(json.dumps(config))
    return producer.Lifecycle(path, tmp_path / "private")


def test_prepare_creates_private_token_and_bound_receipt_without_cloud_and_refuses_repeat(tmp_path, monkeypatch):
    life = lifecycle(tmp_path)
    monkeypatch.setattr(producer.time, "time", lambda: 4102443000)
    package = Mock(side_effect=lambda source_sha, destination: destination.write_bytes(b"reviewed-package"))
    monkeypatch.setattr(producer, "package", package)
    life.cloud = Mock(side_effect=AssertionError("prepare must remain local"))
    previous_umask = os.umask(0)
    try:
        life.prepare()
    finally:
        os.umask(previous_umask)

    token = life.directory / "webhook-token"
    receipt = life.directory / "prepared.json"
    assert token.stat().st_mode & 0o777 == 0o600
    assert len(producer.private_token(token)) >= 43
    assert receipt.stat().st_mode & 0o777 == 0o600
    assert producer.read_json(receipt) == {"config_sha256": producer.digest(life.config),
                                         "package_sha256": producer.digest(life.directory / "producer.zip")}
    before = {path.name: path.read_bytes() for path in life.directory.iterdir()}
    with pytest.raises(producer.Refused, match="already prepared"):
        life.prepare()
    assert {path.name: path.read_bytes() for path in life.directory.iterdir()} == before
    package.assert_called_once_with(life.b["source_sha"], life.directory / "producer.zip")
    life.cloud.assert_not_called()


@pytest.mark.parametrize("symlink", [False, True])
def test_prepare_never_overwrites_an_existing_token_or_symlink(tmp_path, monkeypatch, symlink):
    life = lifecycle(tmp_path)
    monkeypatch.setattr(producer.time, "time", lambda: 4102443000)
    monkeypatch.setattr(producer, "package", lambda source_sha, destination: destination.write_bytes(b"reviewed-package"))
    token = life.directory / "webhook-token"
    original = tmp_path / "retained-token" if symlink else token
    original.write_text("retain-existing-token")
    if symlink:
        token.symlink_to(original)
    with pytest.raises(FileExistsError):
        life.prepare()
    assert original.read_text() == "retain-existing-token"
    assert token.is_symlink() is symlink
    assert not (life.directory / "prepared.json").exists()


@pytest.mark.parametrize("base,path", [
    ("https://adp.example.test", "/v1/products/product/gitlab"),
    ("https://adp.example.test/", "/v1/products/product/gitlab"),
    ("https://adp.example.test/api", "/api/v1/products/product/gitlab"),
    ("https://adp.example.test/api/", "/api/v1/products/product/gitlab"),
    ("https://adp.example.test/dev/api", "/dev/api/v1/products/product/gitlab"),
])
def test_gateway_api_base_preserves_exact_request_path(tmp_path, monkeypatch, base, path):
    life = lifecycle(tmp_path, gateway_origin=base)
    seen = []

    class Response:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def read(self, limit):
            return b'{"status":"ready"}'

    def request(value, **kwargs):
        seen.append(value)
        return Response()

    monkeypatch.setattr(producer.urllib.request, "build_opener", lambda *args: SimpleNamespace(open=request))
    client = producer.Native(life.b["gateway_origin"], "ordinary-adp-test-token")
    assert client.call("GET", "/v1/products/product/gitlab") == {"status": "ready"}
    assert seen[0].full_url == "https://adp.example.test" + path
    assert seen[0].get_header("Authorization") == "Bearer ordinary-adp-test-token"
    assert life.b["gateway_origin"] == base.rstrip("/")


def test_normalized_gitlab_and_gateway_bases_keep_home_identity(tmp_path):
    life = lifecycle(tmp_path, instance="https://adp.example.test/gitlab/", gateway_origin="https://adp.example.test/api/")
    assert life.b["instance"] == "https://adp.example.test/gitlab"
    assert life.b["gateway_origin"] == "https://adp.example.test/api"
    adp = Adp()
    adp.data["/v1/products/product/gitlab"]["url"] = "https://adp.example.test/gitlab/tenant/product"
    producer.check_native(life.b, Gitlab(), adp)


@pytest.mark.parametrize("field", ["instance", "gateway_origin"])
@pytest.mark.parametrize("value", [
    "http://adp.example.test/api", "https://user:password@adp.example.test/api", "https://@adp.example.test/api",
    "https://adp.example.test/api?other=host", "https://adp.example.test/api?",
    "https://adp.example.test/api#other", "https://adp.example.test/api#",
    "https://adp.example.test/api/../other", "https://adp.example.test//api",
    "https://adp.example.test/api%2fother", "https://adp.example.test/api/%2e%2e/other",
    "https://adp.example.test/api\\other", "https://adp.example.test/api\n", " https://adp.example.test/api",
])
def test_native_bases_reject_unsafe_urls_before_any_request(tmp_path, field, value):
    with pytest.raises(producer.Refused, match="HTTPS base URL required"):
        lifecycle(tmp_path, **{field: value})


def state(resources):
    result = []
    for address, identity in resources.items():
        kind, name = address.split(".")
        instance = {"attributes": {"id": identity}}
        if kind == "aws_iam_role":
            instance["attributes"]["unique_id"] = identity + "-unique"
        elif kind == "aws_iam_policy":
            instance["attributes"]["policy_id"] = identity + "-unique"
        elif kind == "aws_lambda_function":
            instance["attributes"].update(arn=identity + "-arn", last_modified="2026-11-23T01:00:00Z")
        if name.endswith("[0]"):
            name = name[:-3]
            instance["index_key"] = 0
        result.append({"type": kind, "name": name, "instances": [instance]})
    return {"lineage": "original-lineage", "serial": 1, "version": 4, "resources": result}


def checked_state():
    return {**state({"aws_lambda_function.producer[0]": "owned"}), "terraform_version": "1.14.6",
            "outputs": {"example": {"value": ["first", "second"], "sensitive": False}},
            "check_results": [
                {"object_kind": "var", "config_addr": "var.source_sha", "status": "pass",
                 "objects": [{"object_addr": "var.source_sha", "status": "pass"}]},
                {"object_kind": "resource", "config_addr": "aws_lambda_function.producer", "status": "pass",
                 "objects": [{"object_addr": "aws_lambda_function.producer[0]", "status": "pass"},
                             {"object_addr": "aws_lambda_function.producer[1]", "status": "pass"}],
                 "metadata": {"example": [1, 2]}}]}


def test_state_digest_ignores_only_check_record_order_without_mutating_or_changing_generic_canonical():
    original = checked_state()
    before = copy.deepcopy(original)
    reordered = {**original, "check_results": list(reversed(original["check_results"]))}
    assert producer.canonical(original) != producer.canonical(reordered)
    assert producer.state_digest(original) == producer.state_digest(reordered)
    assert original == before
    reordered_objects = copy.deepcopy(original)
    reordered_objects["check_results"][1]["objects"].reverse()
    assert producer.state_digest(original) != producer.state_digest(reordered_objects)


@pytest.mark.parametrize("path,value", [
    (("check_results", 0, "status"), "fail"),
    (("check_results", 0, "config_addr"), "var.other"),
    (("check_results", 0, "object_kind"), "check"),
    (("check_results", 0, "objects", 0, "status"), "unknown"),
    (("check_results", 0, "objects", 0, "object_addr"), "var.other"),
    (("check_results", 0, "objects", 0, "failure_messages"), ["changed"]),
    (("check_results", 1, "metadata", "example"), [2, 1]),
    (("check_results", 1, "new_metadata"), {"value": "changed"}),
    (("resources", 0, "instances", 0, "attributes", "id"), "replacement"),
    (("resources", 0, "instances", 0, "attributes", "last_modified"), "changed"),
    (("outputs", "example", "value"), ["second", "first"]),
    (("outputs", "example", "sensitive"), True),
    (("lineage",), "replacement-lineage"), (("serial",), 2), (("version",), 5),
    (("terraform_version",), "1.15.0"), (("new_state_field",), {"value": "retained"}),
    (("check_results",), []), (("check_results",), None),
])
def test_state_digest_preserves_all_check_object_resource_output_and_metadata_values(path, value):
    original = checked_state()
    changed = copy.deepcopy(original)
    target = changed
    for key in path[:-1]:
        target = target[key]
    target[path[-1]] = value
    assert producer.state_digest(changed) != producer.state_digest(original)


@pytest.mark.parametrize("path,value", [
    (("check_results",), {}), (("check_results",), "invalid"), (("check_results", 0), None),
    (("check_results", 0, "object_kind"), None), (("check_results", 0, "config_addr"), ""),
    (("check_results", 0, "config_addr"), 1), (("check_results", 0, "status"), True),
    (("check_results", 0, "objects"), {}), (("check_results", 0, "objects", 0), "invalid"),
    (("check_results", 0, "objects", 0, "object_addr"), []),
    (("check_results", 0, "objects", 0, "status"), None),
])
def test_state_digest_refuses_malformed_check_records_and_objects(path, value):
    changed = checked_state()
    target = changed
    for key in path[:-1]:
        target = target[key]
    target[path[-1]] = value
    with pytest.raises(producer.Refused, match="invalid Terraform state"):
        producer.state_digest(changed)


@pytest.mark.parametrize("object_duplicate", [False, True])
def test_state_digest_refuses_duplicate_keyed_records_even_with_different_payloads(object_duplicate):
    changed = checked_state()
    collection = changed["check_results"][0]["objects"] if object_duplicate else changed["check_results"]
    collection.append({**collection[0], "status": "fail"})
    with pytest.raises(producer.Refused, match="duplicate Terraform state check"):
        producer.state_digest(changed)


def test_state_digest_preserves_missing_null_and_empty_check_collections():
    original = state({})
    values = [original, {**original, "check_results": None}, {**original, "check_results": []}]
    assert len({producer.state_digest(value) for value in values}) == 3
    assert producer.state_digest(original) == hashlib.sha256(producer.canonical(original).encode()).hexdigest()
    with pytest.raises(producer.Refused, match="invalid Terraform state"):
        producer.state_digest([])


@pytest.mark.parametrize("changed_status", [False, True])
def test_fresh_cleanup_plan_and_apply_share_state_binding_and_refuse_changed_check(tmp_path, changed_status):
    life = lifecycle(tmp_path)
    for method in ("cloud", "live_fixture", "verify_generations", "no_retained_consumers", "initialize"):
        setattr(life, method, Mock())
    life.record(resources={"aws_lambda_function.producer[0]": "owned"})
    life.cleanup_provenance = {"operator_source_sha": "new-reviewed-operator"}
    inputs = life.directory / "inputs.json"
    inputs.write_text("{}")
    life.inputs = lambda stage: inputs
    original = checked_state()
    life.state = lambda: original
    document = cleanup_plan(tmp_path)

    def terraform(*args):
        if args[0] == "plan":
            (life.directory / "cleanup.plan").write_bytes(b"reviewed destroy plan")
            return b""
        if args[0] == "show":
            return json.dumps(document).encode()
        assert args[0] == "apply"
        return b""

    life.tf = Mock(side_effect=terraform)
    life.capture_state = Mock(side_effect=lambda: life.record(resources={}, operation=None))
    receipt = life.plan("cleanup")
    current = copy.deepcopy(original)
    current["check_results"].reverse()
    if changed_status:
        current["check_results"][0]["status"] = "fail"
    life.state = lambda: current
    if changed_status:
        with pytest.raises(producer.Refused, match="original state changed"):
            life.apply("cleanup", receipt["plan_sha256"])
        life.capture_state.assert_not_called()
        assert all(call.args[0] != "apply" for call in life.tf.call_args_list)
        assert not life.owned.get("operation")
    else:
        assert life.apply("cleanup", receipt["plan_sha256"]) == {"stage": "cleanup", "applied": True, "remaining_resources": 0}
        life.capture_state.assert_called_once()
        assert sum(call.args[0] == "apply" for call in life.tf.call_args_list) == 1


def test_state_requires_original_lineage_and_exact_recorded_resources(tmp_path):
    life = lifecycle(tmp_path)
    recorded = {"aws_secretsmanager_secret.webhook": "owned-secret"}
    life.record(lineage="original-lineage", resources=recorded)
    life.session = SimpleNamespace(client=lambda name: SimpleNamespace(head_object=lambda **kwargs: {}))
    for actual in [state({**recorded, "aws_iam_role.producer[0]": "unreviewed-import"}), state({"aws_secretsmanager_secret.webhook": "replacement"}),
                   {**state(recorded), "lineage": "foreign-lineage"}]:
        life.tf = lambda *args: json.dumps(actual).encode()
        with pytest.raises(producer.Refused):
            life.state()


def test_partial_apply_reconciliation_only_adds_reviewed_addresses_preserves_other_wave2_entries(tmp_path):
    life = lifecycle(tmp_path)
    life.session = SimpleNamespace(client=lambda name: SimpleNamespace(head_object=lambda **kwargs: {}))
    life.record(resources={}, operation={"may_create": ["aws_secretsmanager_secret.webhook"], "may_delete": []})
    original = producer.read_json(life.ledger_path)
    original["k8s"].append({"uid": "retained-uid", "kind": "Secret", "name": "edge-proof"})
    producer.private_json(life.ledger_path, original)
    partial = state({"aws_secretsmanager_secret.webhook": "created-secret"})
    life.tf = lambda *args: json.dumps(partial).encode()
    life.capture_state()
    ledger = producer.read_json(life.ledger_path)
    assert ledger["k8s"] == original["k8s"]
    assert ledger["gitlab_producer"]["resources"] == {"aws_secretsmanager_secret.webhook": "created-secret"}
    assert ledger["gitlab_producer"]["operation"] is None
    life.record(operation={"may_create": [], "may_delete": []})
    unexpected = state({**life.owned["resources"], "aws_lambda_function.producer[0]": "unreviewed"})
    life.tf = lambda *args: json.dumps(unexpected).encode()
    with pytest.raises(producer.Refused, match="exceed reviewed"):
        life.capture_state()


def test_aws_denial_is_not_empty_backend_and_lost_original_state_is_not_fresh(tmp_path):
    from botocore.exceptions import ClientError
    life = lifecycle(tmp_path)
    for code, existing in [("AccessDenied", False), ("404", True)]:
        def deny(**kwargs):
            raise ClientError({"Error": {"Code": code}}, "HeadObject")
        life.session = SimpleNamespace(client=lambda name: SimpleNamespace(head_object=deny))
        if existing:
            life.record(lineage="original-lineage", resources={})
        with pytest.raises(producer.Refused, match="backend unreadable"):
            life.state()


def test_stop_readiness_does_not_require_active_bot_or_automation_config():
    gitlab = Gitlab()
    gitlab.data["/api/v4/users/44"]["state"] = "blocked"
    adp = Adp()
    adp.data.clear()
    producer.check_native(binding(), gitlab, adp, cleanup=True)
    gitlab.data["/api/v4/projects/8"]["path_with_namespace"] = "other-product/repo"
    with pytest.raises(producer.Refused):
        producer.check_native(binding(), gitlab, adp, cleanup=True)


def test_full_apply_refuses_old_create_plan_even_with_reviewed_hash(tmp_path, monkeypatch):
    life = lifecycle(tmp_path)
    monkeypatch.setattr(producer.time, "time", lambda: 1700000000)
    life.cloud = Mock()
    life.live_fixture = Mock()
    life.initialize = Mock()
    life.native = lambda: SimpleNamespace(pages=lambda path: [])
    inputs = life.directory / "inputs.json"
    inputs.write_text("{}")
    life.inputs = lambda stage: inputs
    plan_file = life.directory / "full.plan"
    plan_file.write_text("saved plan")
    original = state({})
    life.state = lambda: original
    life.tf = Mock(return_value=json.dumps(plan()).encode())
    receipt = {"plan_sha256": producer.digest(plan_file), "config_sha256": life.config_sha, "inputs_sha256": producer.digest(inputs),
               "state_sha256": hashlib.sha256(producer.canonical(original).encode()).hexdigest(), "iam_noop": False}
    producer.private_json(plan_file.with_suffix(".receipt.json"), receipt)
    with pytest.raises(producer.Refused, match="zero-IAM"):
        life.apply("full", producer.digest(plan_file))
    assert all(call.args[0] != "apply" for call in life.tf.call_args_list)


def test_cleanup_refuses_foreign_role_consumer(tmp_path):
    life = lifecycle(tmp_path)
    life.record(resources={"aws_iam_role.producer[0]": "owned"})
    client = SimpleNamespace(get_paginator=lambda name: SimpleNamespace(paginate=lambda: [{"Functions": [{"Role": life.role, "FunctionName": "retained-customer-function"}]}]))
    life.session = SimpleNamespace(client=lambda name: client)
    with pytest.raises(producer.Refused, match="retained Lambda consumer"):
        life.no_retained_consumers()


def test_native_oauth_calls_preserve_hosted_gitlab_prefix(monkeypatch):
    seen = []

    class Response:
        def __enter__(self):
            return self
        def __exit__(self, *args):
            pass
        def read(self, limit):
            return b'{"id":12}'

    def request(value, **kwargs):
        seen.append(value)
        return Response()

    monkeypatch.setattr(producer.urllib.request, "build_opener", lambda *args: SimpleNamespace(open=request))
    client = producer.Native("https://adp.example.test/gitlab", "test-normal-oauth-token")
    assert client.call("GET", "/api/v4/user") == {"id": 12}
    assert seen[0].full_url == "https://adp.example.test/gitlab/api/v4/user"
    assert seen[0].get_header("Authorization") == "Bearer test-normal-oauth-token"
    with pytest.raises(producer.Refused):
        producer.Native("https://adp.example.test/gitlab/../other", "test-normal-oauth-token")


class StatefulHooks:
    def __init__(self, *, lose_create=None, lose_delete=False):
        self.hooks = []
        self.lose_create, self.lose_delete = lose_create, lose_delete
        self.calls = []
        self.reads = 0

    def pages(self, path):
        self.reads += 1
        return copy.deepcopy(self.hooks)

    def call(self, method, path, body=None):
        self.calls.append((method, path))
        if method == "POST":
            if self.lose_create == "before":
                raise producer.Refused("unknown create response")
            result = {**body, "id": 42}
            self.hooks.append(result)
            if self.lose_create == "after":
                raise producer.Refused("unknown create response")
            return result
        if method == "DELETE":
            identity = int(path.rsplit("/", 1)[1])
            self.hooks = [h for h in self.hooks if h["id"] != identity]
            if self.lose_delete:
                self.lose_delete = False
                raise producer.Refused("unknown delete response")
            return None
        raise AssertionError(method)


def hook_lifecycle(tmp_path, monkeypatch, native):
    life = lifecycle(tmp_path)
    life.cloud = Mock()
    life.live_fixture = Mock()
    life.verify_producer = Mock()
    life.native = lambda **kwargs: native
    life.record(output={"webhook_url": "https://fixture.example.test/dev/gitlab", "producer_role_arn": life.role})
    token = life.directory / "webhook-token"
    token.write_text("fixture-only-secret-" + "x" * 32)
    token.chmod(0o600)
    monkeypatch.setattr(producer.time, "time", lambda: 4102444000)
    return life


@pytest.mark.parametrize("lost", ["before", "after"])
def test_unknown_hook_create_can_stop_after_expiry_without_bot_or_runtime(tmp_path, monkeypatch, lost):
    native = StatefulHooks(lose_create=lost)
    life = hook_lifecycle(tmp_path, monkeypatch, native)
    with pytest.raises(producer.Refused, match="unknown create"):
        life.hook("install")
    assert life.owned["hook_intent"] and not life.owned.get("hook")
    native.hooks.append({"id": 99, "url": "https://foreign.example.test/hook", "note_events": True})
    monkeypatch.setattr(producer.time, "time", lambda: 4102444900)  # expired fixture
    life.live_fixture = Mock(side_effect=AssertionError("expired/unavailable runtime is irrelevant to owned hook removal"))
    life.verify_producer = Mock(side_effect=AssertionError("no producer/bot readiness required"))

    def cleanup_native(*, cleanup):
        assert cleanup is True
        return native

    life.native = cleanup_native
    assert life.hook("stop") == {"hook_stopped": True}
    assert native.hooks == [{"id": 99, "url": "https://foreign.example.test/hook", "note_events": True}]
    assert not life.owned.get("hook_intent") and not life.owned.get("hook")
    assert sum(method == "POST" for method, _ in native.calls) == 1
    assert sum(method == "DELETE" for method, _ in native.calls) == (lost == "after")
    if lost == "before":
        assert life.owned["hook_absence"]["fresh_reads"] == 2


def test_unknown_hook_absence_waits_for_bounded_write_settlement(tmp_path, monkeypatch):
    native = StatefulHooks(lose_create="before")
    life = hook_lifecycle(tmp_path, monkeypatch, native)
    with pytest.raises(producer.Refused):
        life.hook("install")
    monkeypatch.setattr(producer.time, "time", lambda: 4102444010)
    with pytest.raises(producer.Refused, match="still be in flight"):
        life.hook("stop")
    assert life.owned["hook_intent"] and not any(method == "DELETE" for method, _ in native.calls)


def test_ambiguous_create_candidates_are_preserved_and_lost_delete_is_recoverable(tmp_path, monkeypatch):
    native = StatefulHooks(lose_create="after", lose_delete=True)
    life = hook_lifecycle(tmp_path, monkeypatch, native)
    with pytest.raises(producer.Refused):
        life.hook("install")
    native.hooks.append({**native.hooks[0], "id": 43})
    with pytest.raises(producer.Refused, match="ambiguous"):
        life.hook("stop")
    assert len(native.hooks) == 2 and life.owned["hook_intent"]
    native.hooks.pop()  # represent external reconciliation, never helper deletion
    with pytest.raises(producer.Refused, match="unknown delete"):
        life.hook("stop")
    assert native.hooks == [] and life.owned["hook"]["id"] == 42
    assert life.hook("stop") == {"hook_stopped": True}
    assert not life.owned["hook"] and not life.owned["hook_intent"]


@pytest.mark.parametrize("metadata", [{"errored": True}, {"complete": False}, {"deferred_changes": [{"reason": "unknown"}]},
                                      {"checks": [{"status": "unknown"}]}, {"checks": [{"status": "fail"}]},
                                      {"checks": [{"status": "pass", "instances": [{"status": "unknown"}]}]}])
def test_plan_refuses_incomplete_or_failed_terraform_results(metadata):
    with pytest.raises(producer.Refused):
        producer.review_plan({**plan(), **metadata}, "full")


def test_cleanup_refuses_same_name_role_replacement_refresh_drift(tmp_path):
    document = {**cleanup_plan(tmp_path), "resource_changes": [{"address": "aws_iam_role.producer[0]", "change": {
        "actions": ["delete"], "before": {"id": "same-name", "unique_id": "replacement-id"}}}],
        "resource_drift": [{"address": "aws_iam_role.producer[0]", "change": {"actions": ["update"],
            "before": {"id": "same-name", "unique_id": "original-id"}, "after": {"id": "same-name", "unique_id": "replacement-id"}}}]}
    with pytest.raises(producer.Refused, match="refresh drift"):
        producer.review_plan(document, "cleanup", {"aws_iam_role.producer[0]": "same-name"})


def test_state_reconciliation_cannot_adopt_same_name_role_with_different_immutable_id(tmp_path):
    life = lifecycle(tmp_path)
    original = state({"aws_iam_role.producer[0]": "same-name"})
    life.record(lineage=original["lineage"], resources=producer.state_identities(original), state_generations=producer.state_generations(original))
    changed = copy.deepcopy(original)
    changed["resources"][0]["instances"][0]["attributes"]["unique_id"] = "replacement-role-id"
    life.session = SimpleNamespace(client=lambda name: SimpleNamespace(head_object=lambda **kwargs: {}))
    life.tf = lambda *args: json.dumps(changed).encode()
    with pytest.raises(producer.Refused, match="provider identity/generation changed"):
        life.state()


def test_live_generation_refuses_same_named_log_group_replacement(tmp_path):
    life = lifecycle(tmp_path)
    address = "aws_cloudwatch_log_group.producer[0]"
    life.record(resources={address: "/aws/lambda/" + life.name}, live_generations={address: 1000})
    logs = SimpleNamespace(get_paginator=lambda name: SimpleNamespace(paginate=lambda **kwargs: [
        {"logGroups": [{"logGroupName": "/aws/lambda/" + life.name, "creationTime": 2000}]}]))
    life.session = SimpleNamespace(client=lambda name: logs)
    with pytest.raises(producer.Refused, match="replaced or changed"):
        life.verify_generations()


class StatefulNotes:
    def __init__(self, *, lose_response=False):
        self.notes = []
        self.posts = 0
        self.lose_response = lose_response

    def pages(self, path):
        if path.endswith("/hooks"):
            return [{"id": 42, "url": "https://fixture.example.test/dev/gitlab", "note_events": True, "enable_ssl_verification": True}]
        return copy.deepcopy(self.notes)

    def call(self, method, path, body=None):
        assert method == "POST" and path.endswith("/issues/3/notes")
        self.posts += 1
        result = {**body, "id": 55, "author": {"id": 12}}
        self.notes.append(result)
        if self.lose_response:
            self.lose_response = False
            raise producer.Refused("unknown native note response")
        return result


def note_lifecycle(tmp_path, monkeypatch, native):
    life = hook_lifecycle(tmp_path, monkeypatch, native)
    life.record(hook={"id": 42, "url": "https://fixture.example.test/dev/gitlab"})
    path = tmp_path / "note.txt"
    path.write_text("@agent-codex-developer do the selected fixture work")
    return life, path


def test_lost_native_note_response_and_repeat_observation_never_post_twice(tmp_path, monkeypatch):
    native = StatefulNotes(lose_response=True)
    life, path = note_lifecycle(tmp_path, monkeypatch, native)
    with pytest.raises(producer.Refused, match="unknown native note"):
        life.trigger(path)
    assert life.owned["trigger_intent"]["body_sha256"] == producer.digest(path) and native.posts == 1
    assert life.trigger(path)["native_note_id"] == 55
    assert life.owned["note_body_sha256"] == producer.digest(path) and not life.owned["trigger_intent"]
    assert life.trigger(path)["native_note_id"] == 55 and native.posts == 1
    native.notes[0]["id"] = 56
    with pytest.raises(producer.Refused, match="replaced"):
        life.trigger(path)
    assert native.posts == 1


def test_changed_note_input_cannot_adopt_separately_posted_matching_marker(tmp_path, monkeypatch):
    native = StatefulNotes(lose_response=True)
    life, path = note_lifecycle(tmp_path, monkeypatch, native)
    with pytest.raises(producer.Refused):
        life.trigger(path)
    original_hash = life.owned["trigger_intent"]["body_sha256"]
    path.write_text("@agent-codex-developer different work")
    native.notes[0]["body"] = path.read_text() + "\n<!-- adp-qualification:0123456789abcdef -->"
    with pytest.raises(producer.Refused, match="input changed"):
        life.trigger(path)
    assert native.posts == 1 and life.owned["trigger_intent"]["body_sha256"] == original_hash


def test_unowned_preexisting_marker_and_missing_recorded_note_are_never_reposted(tmp_path, monkeypatch):
    native = StatefulNotes()
    life, path = note_lifecycle(tmp_path, monkeypatch, native)
    native.notes.append({"id": 88, "author": {"id": 12}, "body": path.read_text() + "\n<!-- adp-qualification:0123456789abcdef -->"})
    with pytest.raises(producer.Refused, match="not owned"):
        life.trigger(path)
    assert native.posts == 0 and not life.owned.get("trigger_intent")
    native.notes.clear()
    assert life.trigger(path)["native_note_id"] == 55
    native.notes.clear()
    with pytest.raises(producer.Refused, match="missing recorded note"):
        life.trigger(path)
    assert native.posts == 1


@pytest.mark.parametrize("representation", ["plain", "string", "escaped"])
@pytest.mark.parametrize("uri", [False, True])
def test_api_policy_service_representations_preserve_nested_escapes_and_literal_percents(representation, uri):
    expected = {"Version": "2012-10-17", "Statement": [{"Effect": "Deny", "Condition": {
        "StringNotLike": {"aws:PrincipalArn": [binding()["producer_role_arn"]]},
        "StringEquals": {"literal": 'quote" backslash\\ newline\n unicode ☃ %2F %25 %ZZ +'}}}]}
    text = json.dumps(expected)
    if representation == "string":
        text = json.dumps(text)
    elif representation == "escaped":
        text = json.dumps(text)[1:-1]
        assert text.startswith(r'{\"Version\":')  # actual GetRestApi shape
    if uri:
        text = producer.urllib.parse.quote(" \n" + text, safe="")
    assert producer.api_gateway_policy(text) == expected


@pytest.mark.parametrize("raw", [
    None, {}, [], 1, "null", "[]", "true", '"text"', '"{}" trailing',
    '{"Statement": [], "Statement": []}', '{"Statement": [{"Effect":"Deny","Effect":"Allow"}]}',
    '{"invalid":NaN}', '{"invalid":Infinity}', '{"x":"\\q"}', '{"x":"unterminated}',
    r'{\"Statement\":[]', r'{\"Statement\":[],\"Statement\":[]}',
    '%7B%22x%22%3A%22%GG%22%7D', '%7B%22x%22%3A%22%FF%22%7D',
    '%257B%2522Statement%2522%253A%255B%255D%257D',
    json.dumps(json.dumps('{"Statement":[]}')),
])
def test_api_policy_refuses_malformed_ambiguous_nonobject_or_recursive_wrappers(raw):
    with pytest.raises(producer.Refused):
        producer.api_gateway_policy(raw)


def test_gateway_env_normalization_preserves_existing_name_only_values_and_secret_references():
    ordinary = [{"name": "EXISTING_EMPTY"}, {"name": "EXISTING_EXPLICIT_EMPTY", "value": ""},
                {"name": "SECRET", "valueFrom": {"secretKeyRef": {"name": "retained", "key": "value"}}}]
    actual = ordinary + [{"name": name} for name in sorted(producer.CLEARED_ROOT_ENV)]
    before = copy.deepcopy(actual)
    assert producer.normalize_gateway_env(actual) == ordinary + [{"name": name, "value": ""} for name in sorted(producer.CLEARED_ROOT_ENV)]
    assert actual == before


@pytest.mark.parametrize("entry", [
    None, [], {}, {"name": None}, {"name": ""}, {"name": "X", "value": None},
    {"name": "X", "value": False}, {"name": "X", "value": 1}, {"name": "X", "unknown": "x"},
    {"name": "X", "valueFrom": None}, {"name": "X", "valueFrom": {}},
    {"name": "X", "value": "literal", "valueFrom": {"fieldRef": {"fieldPath": "metadata.name"}}},
    *[{"name": name, "valueFrom": {"fieldRef": {"fieldPath": "metadata.name"}}} for name in sorted(producer.ROOT_ENV)],
])
def test_gateway_env_refuses_ambiguous_malformed_or_indirect_binding_values(entry):
    with pytest.raises(producer.Refused):
        producer.normalize_gateway_env([entry])


def test_gateway_env_refuses_duplicate_names_including_nonbinding_entries():
    for name in ["ORDINARY", *producer.ROOT_ENV]:
        with pytest.raises(producer.Refused, match="duplicate"):
            producer.normalize_gateway_env([{"name": name, "value": ""}, {"name": name}])


def bound_lifecycle(tmp_path, monkeypatch):
    life = lifecycle(tmp_path, queue_url="https://sqs.us-east-1.amazonaws.com/123456789012/fixture.fifo",
                     queue_arn="arn:aws:sqs:us-east-1:123456789012:fixture.fifo",
                     control_endpoint="https://fixture.execute-api.us-east-1.amazonaws.com/dev/internal/v1/agent",
                     namespace="fixture", deployment="gateway", kube_context="fixture", gateway_image="example.test/gateway@sha256:" + "1" * 64)
    life.ledger["queues"] = [{"url": life.b["queue_url"], "owner_tag_nonce": life.b["run_nonce"], "created_by_this_run": True}]
    life.ledger["k8s"] = [{"kind": "Deployment", "name": "gateway", "namespace": "fixture", "uid": "owned-uid", "created_by_this_run": True}]
    producer.private_json(life.ledger_path, life.ledger)
    life.record(resources={"aws_lambda_function.producer[0]": "owned-function"}, live_generations={"aws_lambda_function.producer[0]": "original-generation"})
    initial = {"metadata": {"uid": "owned-uid", "resourceVersion": "18", "generation": 2},
               "spec": {"replicas": 1, "template": {"spec": {"containers": [{"name": "bedrockgateway", "image": life.b["gateway_image"], "env": [
                   {"name": "EXISTING_EMPTY"}, {"name": "EXPLICIT_EMPTY", "value": ""},
                   {"name": "SECRET", "valueFrom": {"secretKeyRef": {"name": "retained", "key": "key"}}}]}]}}}}
    patch = producer.clone_patch(initial, life.b)
    producer.private_json(life.directory / "gateway-root.patch.json", patch)
    current = copy.deepcopy(initial)
    current["metadata"].update(resourceVersion="21", generation=3)
    current["spec"]["template"]["spec"]["containers"][0]["env"] = [
        {"name": entry["name"]} if entry["name"] in producer.CLEARED_ROOT_ENV else copy.deepcopy(entry) for entry in patch[2]["value"]]
    current["status"] = {"observedGeneration": 3, "replicas": 1, "updatedReplicas": 1, "readyReplicas": 1, "availableReplicas": 1,
                         "conditions": [{"type": "Available", "status": "True"},
                                        {"type": "Progressing", "status": "True", "reason": "NewReplicaSetAvailable"}]}
    policy = {"Statement": [{"Effect": "Deny", "Condition": {"StringNotLike": {"aws:PrincipalArn": [life.role]}}}]}
    api = {"tags": {"AdpFixtureRun": life.b["run_nonce"]}, "policy": json.dumps(json.dumps(policy))[1:-1]}
    clients = {
        "sqs": SimpleNamespace(get_queue_attributes=lambda **kwargs: {"Attributes": {"QueueArn": life.b["queue_arn"]}},
                               list_queue_tags=lambda **kwargs: {"Tags": {"adp-w2-nonce": life.b["run_nonce"]}}),
        "apigateway": SimpleNamespace(get_rest_api=lambda **kwargs: api),
    }
    life.session = SimpleNamespace(client=lambda name: clients[name])
    life.cloud = Mock()
    life.verify_producer = Mock()
    life.verify_generations = Mock()
    life.tf = Mock(side_effect=AssertionError("reconciliation must not call Terraform"))
    life.native = Mock(side_effect=AssertionError("reconciliation must not call native APIs"))
    commands = []

    def command(args, **kwargs):
        commands.append(args)
        if args[:3] == ["git", "rev-parse", "HEAD"]:
            return ("b" * 40).encode()
        if args[:3] == ["git", "status", "--porcelain"]:
            return b""
        if args[:1] == ["kubectl"] and args[5:7] == ["get", "deployment"]:
            return json.dumps(current).encode()
        if args[:1] == ["kubectl"] and args[5:7] == ["rollout", "status"]:
            return b"deployment successfully rolled out"
        raise AssertionError("reconciliation attempted an unexpected command")

    monkeypatch.setattr(producer, "run", command)
    return life, current, api, commands


def test_reconcile_bind_observes_actual_service_shapes_without_replaying_or_rebinding(tmp_path, monkeypatch):
    life, current, _, commands = bound_lifecycle(tmp_path, monkeypatch)
    original_ledger = producer.read_json(life.ledger_path)
    files = {path: path.read_bytes() for path in (life.config, life.directory / "gateway-root.patch.json")}
    reviewed = producer.digest(life.directory / "gateway-root.patch.json")
    result = life.reconcile_bind(reviewed)
    assert result["operator_source_sha"] == "b" * 40 and result["artifact_source_sha"] == "a" * 40
    assert result["deployment_generation"] == 3 and result["gateway_bound"] and result["cloud_mutations"] is False
    expected = copy.deepcopy(original_ledger)
    expected["gitlab_producer"]["gateway_bound"] = True
    assert producer.read_json(life.ledger_path) == expected
    assert all(path.read_bytes() == contents for path, contents in files.items())
    life.verify_producer.assert_called_once()
    life.verify_generations.assert_called_once()
    life.tf.assert_not_called()
    life.native.assert_not_called()
    receipt = life.directory / "gateway-bind-reconciliation.json"
    assert producer.read_json(receipt) == result and receipt.stat().st_mode & 0o777 == 0o600
    assert all(command[0] == "git" or command[5] in ("get", "rollout") for command in commands)
    # Re-observation remains read-only and does not regenerate the old patch.
    assert life.reconcile_bind(reviewed) == result


@pytest.mark.parametrize("changed", [
    "wrong-hash", "uid", "secret-ref", "ordinary-omission", "extra-env", "order", "duplicate", "root-valueFrom",
    "nonempty-clear", "missing-root", "wrong-role", "malformed-policy", "stale-generation", "unready", "paused", "condition",
    "producer", "generation", "during-rollout", "patch-op",
])
def test_reconcile_bind_refuses_changed_identity_environment_policy_or_unfinished_rollout(tmp_path, monkeypatch, changed):
    life, current, api, commands = bound_lifecycle(tmp_path, monkeypatch)
    env = current["spec"]["template"]["spec"]["containers"][0]["env"]
    path = life.directory / "gateway-root.patch.json"
    reviewed = producer.digest(path)
    if changed == "wrong-hash":
        reviewed = "0" * 64
    elif changed == "uid":
        current["metadata"]["uid"] = "replaced-uid"
    elif changed == "secret-ref":
        env[2]["valueFrom"]["secretKeyRef"]["name"] = "different"
    elif changed == "ordinary-omission":
        env[1].pop("value")
    elif changed == "extra-env":
        env.append({"name": "EXTRA", "value": "x"})
    elif changed == "order":
        env[0], env[1] = env[1], env[0]
    elif changed == "duplicate":
        env.append(copy.deepcopy(env[0]))
    elif changed == "root-valueFrom":
        env[-2]["valueFrom"] = {"fieldRef": {"fieldPath": "metadata.name"}}
    elif changed == "nonempty-clear":
        env[-2]["value"] = "inherited-ordinary-source"
    elif changed == "missing-root":
        env.pop()
    elif changed == "wrong-role":
        api["policy"] = api["policy"].replace(life.role, life.role + "-other")
    elif changed == "malformed-policy":
        api["policy"] = r'{\"Statement\": '
    elif changed == "stale-generation":
        current["status"]["observedGeneration"] = 2
    elif changed == "unready":
        current["status"]["availableReplicas"] = 0
    elif changed == "paused":
        current["spec"]["paused"] = True
    elif changed == "condition":
        current["status"]["conditions"][1]["reason"] = "ProgressDeadlineExceeded"
    elif changed == "producer":
        life.verify_producer.side_effect = producer.Refused("producer changed")
    elif changed == "generation":
        life.verify_generations.side_effect = producer.Refused("generation changed")
    elif changed == "during-rollout":
        original = producer.run
        def concurrent(args, **kwargs):
            if args[0] == "kubectl" and args[5:7] == ["rollout", "status"]:
                current["metadata"]["generation"] = current["status"]["observedGeneration"] = 4
            return original(args, **kwargs)
        monkeypatch.setattr(producer, "run", concurrent)
    elif changed == "patch-op":
        patch = producer.read_json(path)
        patch[0]["op"] = "replace"
        producer.private_json(path, patch)
        reviewed = producer.digest(path)
    before = life.ledger_path.read_bytes()
    with pytest.raises(producer.Refused):
        life.reconcile_bind(reviewed)
    assert life.ledger_path.read_bytes() == before
    assert not (life.directory / "gateway-bind-reconciliation.json").exists()
    assert all(command[0] == "git" or command[5] in ("get", "rollout") for command in commands)


def test_new_reconciler_does_not_relax_original_package_and_setup_source_binding(tmp_path, monkeypatch):
    life = lifecycle(tmp_path)
    package = life.directory / "producer.zip"
    package.write_bytes(b"original-artifact")
    producer.private_json(life.directory / "prepared.json", {"config_sha256": life.config_sha, "package_sha256": producer.digest(package)})
    monkeypatch.setattr(producer, "run", lambda *args, **kwargs: ("b" * 40).encode())
    with pytest.raises(producer.Refused, match="source commit mismatch"):
        producer.package(life.b["source_sha"], package)
    for stage in ("container", "full"):
        with pytest.raises(producer.Refused, match="checkout changed"):
            life.inputs(stage)
    assert package.read_bytes() == b"original-artifact"


@pytest.mark.parametrize("change", ["missing", "extra", "duplicate", "bad-address", "failed", "unknown-instance",
                                  "failed-instance", "malformed-instances", "malformed-check", "missing-status",
                                  "incomplete", "errored", "create", "update", "no-op", "deferred"])
def test_cleanup_does_not_bypass_failed_unknown_extra_or_malformed_checks(tmp_path, change):
    document = cleanup_plan(tmp_path)
    if change == "missing":
        document["checks"].pop()
    elif change == "extra":
        document["checks"].append({"address": {"kind": "var", "name": "new"}, "status": "unknown"})
    elif change == "duplicate":
        document["checks"][1] = copy.deepcopy(document["checks"][0])
    elif change == "bad-address":
        document["checks"][0]["address"]["mode"] = "data"
    elif change == "failed":
        document["checks"][0]["status"] = "fail"
    elif change in {"unknown-instance", "failed-instance", "malformed-instances"}:
        document["checks"][0]["instances"] = None if change == "malformed-instances" else [{"status": "unknown" if change == "unknown-instance" else "fail"}]
        if change == "failed-instance":
            document["checks"][0]["status"] = "pass"
    elif change == "malformed-check":
        document["checks"][0] = None
    elif change == "missing-status":
        document["checks"][0].pop("status")
    elif change == "incomplete":
        document["complete"] = False
    elif change == "errored":
        document["errored"] = True
    elif change == "deferred":
        document["deferred_changes"] = [{}]
    else:
        document["resource_changes"][0]["change"]["actions"] = [change]
    with pytest.raises(producer.Refused):
        producer.review_plan(document, "cleanup", {"aws_lambda_function.producer[0]": "owned"})


@pytest.mark.parametrize("name,value", [("run_nonce", "bad"), ("source_sha", "bad"), ("webhook_token", "short"),
    ("queue_arn", "arn:aws:sqs:us-east-1:999999999999:adp-dev-w2-fixture-example.fifo"),
    ("queue_url", "https://sqs.us-east-1.amazonaws.com/123456789012/another.fifo"),
    ("control_endpoint", "https://abc123.execute-api.eu-west-1.amazonaws.com/dev/internal/v1/agent"),
    ("control_endpoint", "https://abc123.execute-api.us-east-1.amazonaws.com/dev/internal/v1/agent/roots/admit"),
    ("lambda_zip_sha256", "0" * 64), ("lambda_zip", "/does/not/exist"), ("run_nonce", None)])
def test_cleanup_rechecks_each_terraform_predicate_without_secret_diagnostics(tmp_path, name, value):
    document = cleanup_plan(tmp_path)
    document["variables"][name]["value"] = value
    with pytest.raises(producer.Refused) as error:
        producer.review_plan(document, "cleanup", {"aws_lambda_function.producer[0]": "owned"})
    assert document["variables"]["webhook_token"]["value"] not in str(error.value)


def test_cleanup_rejects_missing_input_and_changed_zip_or_terraform(tmp_path, monkeypatch):
    document = cleanup_plan(tmp_path)
    del document["variables"]["queue_url"]
    with pytest.raises(producer.Refused, match="inputs"):
        producer.review_cleanup_checks(document)
    document = cleanup_plan(tmp_path)
    Path(document["variables"]["lambda_zip"]["value"]).write_bytes(b"changed")
    with pytest.raises(producer.Refused, match="package changed"):
        producer.review_cleanup_checks(document)
    document = cleanup_plan(tmp_path)
    monkeypatch.setattr(producer, "CLEANUP_CHECKED_INFRA_SHA256", "0" * 64)
    with pytest.raises(producer.Refused, match="Terraform source"):
        producer.review_cleanup_checks(document)


def test_cleanup_unknown_checks_still_refused_for_setup(tmp_path):
    document = cleanup_plan(tmp_path)
    for stage in ("container", "full"):
        with pytest.raises(producer.Refused, match="unresolved or failed checks"):
            producer.review_plan(document, stage)


def original_cleanup_artifact(tmp_path, monkeypatch):
    """Two actual Git commits: newer executor, older package/config/infra."""
    root = tmp_path / "source"
    here = root / "modules/source-control/gitlab/qualification"
    infra = here / "infra/main.tf"
    handler = root / "modules/agent-factory/webhook-ingress/lambda/gitlab/handler.py"
    common = handler.parent.parent / "common/auth.py"
    for path, raw in [(infra, (HERE / "infra/main.tf").read_bytes()), (handler, b"old handler\n"),
                      (common, b"old auth\n"), (here / "fixture_handler.py", b"old fixture\n")]:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(raw)

    def git(*args):
        return subprocess.check_output(["git", "-c", "user.name=Fixture", "-c", "user.email=fixture@example.test", *args], cwd=root).decode().strip()

    git("init", "--quiet")
    git("add", ".")
    git("commit", "--quiet", "-m", "original fixture")
    artifact_sha = git("rev-parse", "HEAD")
    operation = tmp_path / "operation"
    operation.mkdir()
    life = lifecycle(operation, source_sha=artifact_sha, control_endpoint="https://edge.example.test/dev/internal/v1/agent",
                     queue_url="https://queue.example.test/queue", queue_arn="arn:queue")
    package = life.directory / "producer.zip"
    with zipfile.ZipFile(package, "w") as archive:
        for path, name in [(handler, "handler.py"), (common, "common/auth.py"), (here / "fixture_handler.py", "fixture_handler.py")]:
            archive.write(path, name)
    producer.private_json(life.directory / "prepared.json", {"config_sha256": life.config_sha, "package_sha256": producer.digest(package)})
    token = life.directory / "webhook-token"
    token.write_text("t" * 43)
    token.chmod(0o600)
    handler.write_bytes(b"new handler, not the deployed artifact\n")
    git("add", ".")
    git("commit", "--quiet", "-m", "new operator revision")
    operator_sha = git("rev-parse", "HEAD")
    monkeypatch.setattr(producer, "ROOT", root)
    monkeypatch.setattr(producer, "HERE", here)
    return life, git, handler, infra, operator_sha


def test_new_cleanup_operator_preserves_original_source_package_config_and_ledger(tmp_path, monkeypatch):
    life, _, _, _, operator_sha = original_cleanup_artifact(tmp_path, monkeypatch)
    preserved = {p: p.read_bytes() for p in [life.config, life.ledger_path, life.directory / "producer.zip"]}
    output = life.inputs("cleanup")
    assert life.cleanup_provenance["operator_source_sha"] == operator_sha
    assert life.cleanup_provenance["artifact_source_sha"] == life.b["source_sha"] != operator_sha
    assert producer.read_json(output)["source_sha"] == life.b["source_sha"]
    assert all(p.read_bytes() == raw for p, raw in preserved.items())
    with pytest.raises(producer.Refused, match="canonical source"):
        producer.verify_package(life.directory / "producer.zip")
    for stage in ("container", "full"):
        with pytest.raises(producer.Refused, match="checkout changed"):
            life.inputs(stage)


@pytest.mark.parametrize("change", ["dirty", "terraform", "package", "missing-source"])
def test_new_cleanup_operator_refuses_changed_or_unprovable_original_artifacts(tmp_path, monkeypatch, change):
    life, git, handler, infra, _ = original_cleanup_artifact(tmp_path, monkeypatch)
    if change == "dirty":
        handler.write_bytes(b"uncommitted")
    elif change == "terraform":
        infra.write_text(infra.read_text() + "\n# changed Terraform\n")
        git("add", ".")
        git("commit", "--quiet", "-m", "different Terraform")
    elif change == "package":
        path = life.directory / "producer.zip"
        with zipfile.ZipFile(path, "w") as archive:
            archive.writestr("handler.py", "forged")
        producer.private_json(life.directory / "prepared.json", {"config_sha256": life.config_sha, "package_sha256": producer.digest(path)})
    else:
        life.b["source_sha"] = "0" * 40
    with pytest.raises(producer.Refused):
        life.inputs("cleanup")


@pytest.mark.parametrize("changed", [None, "operator_source_sha", "artifact_source_sha", "package_sha256"])
def test_cleanup_apply_requires_fresh_plan_operator_and_artifact_provenance(tmp_path, monkeypatch, changed):
    life, _, _, _, _ = original_cleanup_artifact(tmp_path, monkeypatch)
    life.inputs("cleanup")
    original_ledger = life.ledger_path.read_bytes()
    path = life.directory / "cleanup.plan"
    path.write_bytes(b"saved destroy plan")
    provenance = copy.deepcopy(life.cleanup_provenance)
    if changed:
        provenance[changed] = "different"
    producer.private_json(path.with_suffix(".receipt.json"), {"cleanup_provenance": provenance} if changed else {})
    for method in ("cloud", "live_fixture", "verify_generations", "no_retained_consumers", "initialize"):
        monkeypatch.setattr(life, method, Mock())
    life.tf = Mock(side_effect=AssertionError("unreviewed plan must never be applied"))
    with pytest.raises(producer.Refused, match="provenance changed"):
        life.apply("cleanup", producer.digest(path))
    life.tf.assert_not_called()
    assert life.ledger_path.read_bytes() == original_ledger


@pytest.mark.parametrize("change", ["no_model", "candidate", "no_evidence", "stale", "different_model", "wrong_revision"])
def test_model_setup_refuses_before_native_qualification(change):
    adp = Adp()
    explanation = adp.data["/me/persona-models/explain/agent-codex-developer"]
    row = adp.data["/me/persona-models/catalog?persona_key=agent-codex-developer&require_evidence=true"]["models"][0]
    if change == "no_model": explanation["effective_model_id"] = None
    if change == "candidate": explanation["effective_is_candidate"] = True
    if change == "no_evidence": row["invocable"] = None
    if change == "stale": row["evidence"]["stale"] = True
    if change == "different_model": row["canonical_model_id"] = "other"
    if change == "wrong_revision": row["harness_contract_revision"] = "old"
    with pytest.raises(producer.Refused): producer.check_native(binding(), Gitlab(), adp)
    # A setup problem must never prevent owned cleanup.
    producer.check_native(binding(), Gitlab(), adp, cleanup=True)
