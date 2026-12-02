"""Offline ownership, authentication-control and deployment-transport checks."""

from copy import deepcopy
from datetime import UTC, datetime, timedelta
import json
from pathlib import Path
from types import SimpleNamespace as Row

import pytest

from tests.e2e.product_onboarding import product_v08_callback_probe as probe
from tests.e2e.product_onboarding import product_v08_callbacks as driver
from tests.e2e.product_onboarding.test_product_v10_rollback import environment  # noqa: F401


def result():
    return {"operation_id": "operation", "semantics": "terminal_repository_rejection", "state_unchanged": True,
            "before_sha256": "a" * 64, "after_sha256": "a" * 64,
            "observations": [{"case": name, "status": status, "code": code} for name, status, code in driver.EXPECTED]}


@pytest.fixture
def owned():
    intent = {"tenant_id": "tenant", "product_id": "product", "project_id": "project", "session_id": "session",
              "actor_id": "actor", "operation_id": "operation", "run_id": "product-42-1", "native_id": "92",
              "plan": {"name": "eval-product-product-42-1-repository", "confirmed": False}}
    product = Row(tenant_id="tenant", id="product", name="eval-product-product-42-1-repository_recovery",
                  owner_user_id="actor", created_by="actor", archived_at=None)
    project = Row(tenant_id="tenant", id="project", owner_user_id="actor", archived_at=None)
    binding = Row(tenant_id="tenant", product_id="product", project_id="project", valid_to=None)
    session = Row(tenant_id="tenant", id="session", actor_user_id="actor", product_id="product", project_id="project", state="open")
    operation = Row(tenant_id="tenant", id="operation", actor_id="actor", product_id="product", project_id="project",
                    session_id="session", operation="startHandoff", state="succeeded", callback_sequence=0, expected_revision=1,
                    request={"generation": 1, "request": {"target": "repository_create", "repository_plan": {**intent["plan"], "confirmed": True}}},
                    receipt={"native_id": "92", "applied_plan": {**intent["plan"], "confirmed": True}},
                    expires_at=datetime.now(UTC) + timedelta(hours=1))
    return intent, product, project, binding, session, operation


def test_owned_terminal_repository_can_be_checked(owned):
    probe.check_owned(*owned)


@pytest.mark.parametrize("fault", ["name", "actor", "tenant", "shared_project", "binding", "session", "operation", "pending", "plan", "native", "expiry", "resume", "sequence"])
def test_other_or_unsettled_resource_is_refused_before_callback(owned, fault):
    intent, product, project, binding, session, operation = owned
    if fault == "name":
        product.name = "shared-product"
    elif fault == "actor":
        product.created_by = "other-actor"
    elif fault == "tenant":
        project.tenant_id = "other-tenant"
    elif fault == "shared_project":
        project.owner_user_id = "someone-else"
    elif fault == "binding":
        binding.product_id = "another-product"
    elif fault == "session":
        session.state = "completed"
    elif fault == "operation":
        operation.actor_id = "another-actor"
    elif fault == "pending":
        operation.state = "running"
    elif fault == "plan":
        operation.request["request"]["repository_plan"]["name"] = "different-repository"
    elif fault == "native":
        operation.receipt["native_id"] = "93"
    elif fault == "expiry":
        operation.expires_at = datetime.now(UTC)
    elif fault == "resume":
        operation.request["resume_operation_id"] = "shared-operation"
    elif fault == "sequence":
        operation.callback_sequence = 1
    with pytest.raises(ValueError, match="own completed|too close"):
        probe.check_owned(*owned)


def test_duplicate_wrong_scope_and_expired_controls_preserve_original_body(owned):
    operation = owned[-1]
    sent, waits, minted = [], [], []

    def mint(_operation):
        token = "offline-token-" + str(len(minted))
        minted.append(token)
        return token

    def send(identifier, token, body):
        sent.append((identifier, token, deepcopy(body)))
        _, status, code = driver.EXPECTED[len(sent) - 1]
        return status, code

    observed = probe.exercise(operation, mint=mint, lifetime=60, send=send, sleep=waits.append)
    assert observed == result()["observations"]
    assert waits == [62] and len(minted) == 2
    assert sent[0] == sent[1] == sent[3]
    assert sent[2][2]["receipt"]["project_id"] != "project"
    assert sent[4][2] == sent[0][2] and sent[4][1] != sent[0][1]
    assert "offline-token" not in json.dumps(observed)


@pytest.mark.parametrize("failed_step", range(5))
def test_one_incorrect_response_fails_the_probe(owned, failed_step):
    count = 0

    def send(*_args):
        nonlocal count
        index = count
        count += 1
        return (200, None) if index == failed_step else driver.EXPECTED[index][1:]

    with pytest.raises(AssertionError, match="did not reject"):
        probe.exercise(owned[-1], mint=lambda _: "offline", lifetime=60, send=send, sleep=lambda _: None)
    assert count == failed_step + 1


@pytest.mark.parametrize("fault", ["missing", "operation", "semantics", "changed", "skipped", "successful_callback", "wrong_code"])
def test_incomplete_or_misleading_results_never_pass(fault):
    value = result()
    if fault == "missing":
        value = {}
    elif fault == "operation":
        value["operation_id"] = "other-operation"
    elif fault == "semantics":
        value["semantics"] = "synthetic_older_sequence"
    elif fault == "changed":
        value["after_sha256"] = "b" * 64
    elif fault == "skipped":
        value["observations"].pop()
    elif fault == "successful_callback":
        value["observations"][1]["status"] = 200
    elif fault == "wrong_code":
        value["observations"][0]["code"] = "callback_audience_denied"
    with pytest.raises(AssertionError, match="incomplete or changed"):
        driver.check_result(value, "operation")


@pytest.mark.parametrize("fault", [None, "no_pod", "changed_uid", "command", "runtime_changed", "control_failure"])
def test_protected_transport_uses_private_credentials_and_checks_serving_identity(environment, monkeypatch, owned, fault):  # noqa: F811
    intent = owned[0]
    calls, paths, observations = [], [], []
    description = {"name": "example-cluster", "endpoint": "https://example.invalid", "certificateAuthority": {"data": "offline-ca"}}
    monkeypatch.setattr(driver, "cluster_description", lambda *_: (description, "gateway"))
    monkeypatch.setattr("src.orchestration.deployment_runtime_reader.eks_token", lambda *_: "offline-kubernetes-credential")

    def observe(session, candidate, admission, proof_url):
        assert session == "oidc-session" and admission is True and proof_url == "https://example.invalid/proof"
        observations.append(1)
        return {"pod_uids": ["changed" if fault == "runtime_changed" and len(observations) == 2 else "pod-uid"]}

    def execute(arguments, **kwargs):
        calls.append((arguments, kwargs))
        config = Path(arguments[2])
        paths.append(config)
        assert config.stat().st_mode & 0o777 == 0o600
        assert json.loads(config.read_text())["users"][0]["user"]["token"] == "offline-kubernetes-credential"
        assert "offline-kubernetes-credential" not in str(arguments) + str(kwargs)
        pod = {"metadata": {"uid": "pod-uid", "name": "gateway-pod"}}
        if "exec" in arguments:
            assert kwargs["input"].endswith(driver.PROBE.read_text())
            assert intent["run_id"] in kwargs["input"]
            if fault == "control_failure":
                return Row(returncode=1, stdout=json.dumps({"error": "callback_control_failed",
                           "control": "expired_token", "status": 409, "code": "operation_resolved"}), stderr="")
            return Row(returncode=1 if fault == "command" else 0, stdout=json.dumps(result()), stderr="")
        if "pods" in arguments:
            output = {"items": [] if fault == "no_pod" else [pod]}
        else:
            if fault == "changed_uid":
                pod["metadata"]["uid"] = "changed"
            output = pod
        return Row(returncode=0, stdout=json.dumps(output), stderr="")

    def action():
        return driver.protected_probe(environment, {}, intent, proof_url="https://example.invalid/proof",
                                       session_factory=lambda _: "oidc-session", observe=observe, execute=execute)
    if fault == "control_failure":
        with pytest.raises(driver.CallbackControlError, match="expired_token returned HTTP 409"):
            action()
    elif fault:
        with pytest.raises((ValueError, RuntimeError)):
            action()
    else:
        value = action()
        assert value["pod_uid"] == "pod-uid" and len(observations) == 2
        assert "offline-kubernetes-credential" not in json.dumps(value)
    assert all(not path.exists() for path in paths)


def test_wrong_workflow_refuses_before_deployment_identity(environment, owned):  # noqa: F811
    environment["GITHUB_REF"] = "refs/pull/9/merge"
    with pytest.raises(ValueError, match="protected main-branch"):
        driver.protected_probe(environment, {}, owned[0], proof_url="https://example.invalid/proof",
                               session_factory=lambda _: pytest.fail("must not obtain deployment credentials"))
