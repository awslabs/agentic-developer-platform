"""Offline rollback control tests; no deployment or live acceptance is claimed."""

import json
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace

import pytest

from tests.e2e.new_ui.product_fixture_provider import BrowserFixtureProvider
from tests.e2e.new_ui.product_fixture_state import BrowserRunState
from tests.e2e.product_onboarding import product_v10_rollback as rollback
from tests.e2e.product_onboarding.test_product_rollback_artifacts import release


@pytest.fixture
def environment():
    return {
        "GITHUB_ACTIONS": "true",
        "GITHUB_REPOSITORY": "example/platform",
        "GITHUB_REPOSITORY_ID": "17",
        "GITHUB_REF": "refs/heads/main",
        "GITHUB_EVENT_NAME": "workflow_dispatch",
        "GITHUB_WORKFLOW_REF": "example/platform/.github/workflows/product-profile-regression.yml@refs/heads/main",
        "GITHUB_WORKFLOW_SHA": "d" * 40,
        "GITHUB_RUN_ID": "42",
        "GITHUB_RUN_ATTEMPT": "1",
        "PRODUCT_EXPECTED_REVISION": "a" * 40,
        "PRODUCT_TARGET_REGION": "us-east-1",
        "ENVIRONMENT": "dev",
        "PRODUCT_BACKEND_RELEASE_RUN_ID": "41",
        "PRODUCT_BACKEND_RELEASE_ATTEMPT": "1",
        "PRODUCT_BACKEND_RELEASE_WORKFLOW_REVISION": "e" * 40,
        "PRODUCT_SUITE_ID": "pass-1-release",
        "ACCOUNT_ID": "000000000000",
        "ADP_DEPLOY_ROLE_ARN": "arn:aws:iam::000000000000:role/adp-dev-trusted-deployment",
        "ACTIONS_ID_TOKEN_REQUEST_URL": "https://pipelines.actions.githubusercontent.com/token?api-version=1",
        "ACTIONS_ID_TOKEN_REQUEST_TOKEN": "offline-request-token",
    }


@pytest.fixture
def subject(environment, monkeypatch, tmp_path):
    candidate = release("a" * 40, "sha256:" + "a" * 64, run=41, workflow="e" * 40)
    baseline = release("b" * 40, "sha256:" + "b" * 64, run=40, workflow="f" * 40)
    candidate["product_onboarding_enabled"] = baseline["product_onboarding_enabled"] = (
        True
    )
    fixture = {
        "run_id": "product-42-1",
        "tenant_id": "tenant",
        "product_id": "owned-product",
        "project_id": "owned-project",
        "source_revision": "a" * 40,
        "session_id": "session",
    }
    state = SimpleNamespace(document={})
    saves = []

    def save(document):
        state.document = deepcopy(document)
        saves.append(deepcopy(document))

    state.save = save
    provider = SimpleNamespace(
        state=state,
        binding={**fixture, "internal_invoke_url": "https://example.test/proof"},
    )
    data = {"history": [1, 2], "receipts": ["created", "edited"]}
    calls, faults = [], {}

    def deploy(_environment, _candidate, _baseline, phase, *, record):
        assert state.document["release_recovery"]["restore_required"] is True
        calls.append(phase)
        record(
            {
                "arguments": ["rollout", phase],
                "returncode": 1 if faults.get(phase) else 0,
            }
        )
        if faults.get(phase):
            raise RuntimeError("planned " + phase + " failure")
        return {"phase": phase}

    def observe(_session, artifact, admissions, _proof):
        if faults.get("observe_" + artifact["source_revision"][:1]):
            raise RuntimeError("planned observation failure")
        return {
            "source_revision": artifact["source_revision"],
            "admissions": admissions,
        }

    session = SimpleNamespace(client=lambda _: object())
    instance = rollback.ReleaseRollback(
        provider,
        environment,
        tmp_path,
        read_saved=lambda: deepcopy(data),
        session=session,
        store=object(),
        observe=observe,
        deploy=deploy,
    )
    qualified = (
        candidate,
        "s3://example/candidate?versionId=one",
        baseline,
        "s3://example/baseline?versionId=one",
    )
    monkeypatch.setattr(instance, "read_candidate", lambda: qualified[:2])
    monkeypatch.setattr(instance, "qualify", lambda _: deepcopy(qualified))
    return SimpleNamespace(
        instance=instance,
        state=state,
        provider=provider,
        fixture=fixture,
        saves=saves,
        calls=calls,
        faults=faults,
        qualified=qualified,
        data=data,
        directory=tmp_path,
        session=session,
    )


def test_restoration_intent_precedes_every_mutation_and_records_observed_stages(
    subject,
):
    instance = subject.instance
    instance.prepare(subject.fixture)
    assert not subject.state.document["release_recovery"]["restore_required"]
    result = instance.rollback(instance.disable())
    assert subject.calls == ["quiesce", "baseline", "candidate"]
    assert result["phase"] == "restored" and result["restore_required"] is False
    assert [item["phase"] for item in result["observations"]] == [
        "quiesced",
        "baseline",
        "restored",
    ]
    assert all(item["saved"] == subject.data for item in result["observations"])
    assert result["owned"]["session_id"] == "session"
    assert all(Path(path).is_file() for path in result["command_refs"])
    assert all(
        path.stat().st_mode & 0o777 == 0o600 for path in subject.directory.iterdir()
    )
    instance.restore()
    assert len(subject.calls) == 3


@pytest.mark.parametrize("fault", ["baseline", "observe_b"])
def test_failed_baseline_still_restores_candidate_and_preserves_diagnostics(
    subject, fault
):
    instance = subject.instance
    instance.prepare(subject.fixture)
    disabled = instance.disable()
    subject.faults[fault] = True
    with pytest.raises(RuntimeError, match="planned"):
        instance.rollback(disabled)
    assert subject.calls == ["quiesce", "baseline", "candidate"]
    assert subject.state.document["release_recovery"]["restore_required"] is False
    assert all(item["phase"] != "baseline" for item in instance.record["observations"])
    assert len(instance.record["command_refs"]) == 3


def test_failed_disable_keeps_intent_and_can_restore_without_baseline(subject):
    instance = subject.instance
    instance.prepare(subject.fixture)
    subject.faults["quiesce"] = True
    with pytest.raises(RuntimeError, match="quiesce"):
        instance.disable()
    assert subject.state.document["release_recovery"]["restore_required"] is True
    log = json.loads(Path(instance.record["command_refs"][0]).read_text())
    assert log["commands"][0]["returncode"] == 1
    instance.restore()
    assert subject.calls == ["quiesce", "candidate"]
    assert instance.record["restore_required"] is False


@pytest.mark.parametrize("fault", ["candidate", "changed_receipts"])
def test_failed_restoration_retains_journal_and_prevents_retirement_and_unlock(
    subject, fault
):
    instance = subject.instance
    instance.prepare(subject.fixture)
    instance.disable()
    if fault == "candidate":
        subject.faults[fault] = True
    else:
        subject.data["receipts"].append("unexpected")
    with pytest.raises((RuntimeError, AssertionError)):
        instance.restore()
    assert subject.state.document["release_recovery"]["restore_required"] is True
    with pytest.raises(ValueError, match="restore the release candidate"):
        BrowserFixtureProvider.cleanup(subject.provider, "cli_idea", object())
    with pytest.raises(ValueError, match="restore the release candidate"):
        BrowserRunState.release(subject.state)


def test_changed_artifact_refuses_restore_before_command(subject, monkeypatch):
    instance = subject.instance
    instance.prepare(subject.fixture)
    instance.disable()
    changed = list(subject.qualified)
    changed[1] += "-changed"
    monkeypatch.setattr(instance, "qualify", lambda _: tuple(changed))
    with pytest.raises(ValueError, match="artifacts changed"):
        instance.restore()
    assert subject.calls == ["quiesce"] and instance.record["restore_required"]


@pytest.mark.parametrize(
    "field,value",
    [
        ("GITHUB_RUN_ID", "43"),
        ("PRODUCT_SUITE_ID", "pass-2-release"),
        ("GITHUB_WORKFLOW_SHA", "f" * 40),
    ],
)
def test_another_execution_cannot_reclaim_rollback(subject, environment, field, value):
    subject.instance.prepare(subject.fixture)
    with pytest.raises(ValueError, match="another owned execution or suite"):
        rollback.ReleaseRollback(
            subject.provider,
            {**environment, field: value},
            subject.directory,
            read_saved=lambda: {},
            session=subject.session,
            store=object(),
        )


@pytest.mark.parametrize(
    "field,value",
    [
        ("GITHUB_ACTIONS", "false"),
        ("GITHUB_REF", "refs/pull/12/merge"),
        ("GITHUB_EVENT_NAME", "pull_request"),
        ("GITHUB_WORKFLOW_SHA", "main"),
        ("GITHUB_RUN_ID", "0"),
        ("GITHUB_WORKFLOW_REF", "another/workflow"),
    ],
)
def test_execution_requires_protected_main_job(environment, field, value):
    with pytest.raises(ValueError, match="protected main-branch"):
        rollback.execution_identity({**environment, field: value})


def test_signed_candidate_matches_artifact_workflow_not_regression_workflow(
    environment, monkeypatch, tmp_path
):
    candidate = release("a" * 40, "sha256:" + "c" * 64, run=41, workflow="e" * 40)
    candidate["product_onboarding_enabled"] = True
    calls = []
    store = SimpleNamespace(
        read=lambda **kwargs: (
            calls.append(kwargs) or json.dumps(candidate).encode(),
            None,
            "s3://example/release?versionId=one",
        )
    )
    provider = SimpleNamespace(state=SimpleNamespace(document={}))
    monkeypatch.setattr(rollback, "compatible_source", lambda *args: calls.append(args))
    instance = rollback.ReleaseRollback(
        provider,
        environment,
        tmp_path,
        read_saved=lambda: {},
        session=SimpleNamespace(client=lambda _: None),
        store=store,
    )
    result, _ = instance.read_candidate()
    assert (
        result["workflow_revision"]
        == "e" * 40
        != rollback.execution_identity(environment)["workflow_revision"]
    )
    assert calls[0]["workflow_revision"] == "e" * 40
    candidate["workflow_revision"] = "d" * 40
    with pytest.raises(ValueError, match="differs from the selected"):
        instance.read_candidate()


def test_oidc_exchange_uses_job_token_and_checks_returned_role(
    environment, monkeypatch
):
    calls = []
    monkeypatch.setattr(
        rollback,
        "_response",
        lambda opener, request: calls.append(request) or {"value": "offline-jwt"},
    )
    response = {
        "Credentials": {
            "AccessKeyId": "offline-id",
            "SecretAccessKey": "offline-secret",
            "SessionToken": "offline-session",
        }
    }
    sts = SimpleNamespace(
        assume_role_with_web_identity=lambda **kwargs: calls.append(kwargs) or response
    )
    identity = {
        "Account": "000000000000",
        "Arn": "arn:aws:sts::000000000000:assumed-role/adp-dev-trusted-deployment/product-42-1",
    }
    session = SimpleNamespace(
        client=lambda _: SimpleNamespace(get_caller_identity=lambda: identity)
    )

    def factory(**kwargs):
        assert kwargs == {
            "aws_access_key_id": "offline-id",
            "aws_secret_access_key": "offline-secret",
            "aws_session_token": "offline-session",
            "region_name": "us-east-1",
        }
        return session

    assert (
        rollback.deployment_session(
            environment, opener=object(), sts=sts, session_factory=factory
        )
        is session
    )
    assert (
        calls[1]["WebIdentityToken"] == "offline-jwt"
        and calls[1]["RoleSessionName"] == "product-42-1"
    )
    assert "audience=sts.amazonaws.com" in calls[0].full_url
    identity["Account"] = "111111111111"
    with pytest.raises(ValueError, match="another deployment identity"):
        rollback.deployment_session(
            environment, opener=object(), sts=sts, session_factory=factory
        )


@pytest.mark.parametrize(
    "field,value",
    [
        (
            "ADP_DEPLOY_ROLE_ARN",
            "arn:aws:iam::111111111111:role/adp-dev-trusted-deployment",
        ),
        ("ADP_DEPLOY_ROLE_ARN", ""),
        ("ACTIONS_ID_TOKEN_REQUEST_URL", "http://example.test/token"),
        ("ACTIONS_ID_TOKEN_REQUEST_TOKEN", ""),
        ("PRODUCT_TARGET_REGION", "invalid"),
    ],
)
def test_invalid_deployment_authority_never_uses_ambient_credentials(
    environment, monkeypatch, field, value
):
    monkeypatch.setattr(
        rollback, "_response", lambda *_: pytest.fail("must not request a token")
    )
    with pytest.raises(ValueError, match="no matching protected"):
        rollback.deployment_session(
            {**environment, field: value}, opener=object(), sts=object()
        )


def test_switch_uses_private_temporary_kubeconfig_and_never_puts_token_in_argv(
    environment, monkeypatch, tmp_path
):
    from src.orchestration import deployment_runtime_reader

    candidate = {
        "account_id": "000000000000",
        "region": "us-east-1",
        "image_digest": "sha256:" + "a" * 64,
        "product_onboarding_enabled": True,
    }
    baseline = {**candidate, "image_digest": "sha256:" + "b" * 64}
    monkeypatch.setattr(
        rollback,
        "cluster_description",
        lambda *_: (
            {
                "name": "cluster",
                "endpoint": "https://example.test",
                "certificateAuthority": {"data": "offline-ca"},
            },
            "dev",
        ),
    )
    monkeypatch.setattr(
        deployment_runtime_reader, "eks_token", lambda *_: "private-offline-token"
    )
    paths, diagnostics = [], []

    def execute(command, **kwargs):
        assert "private-offline-token" not in repr(command) and command[:2] == [
            "kubectl",
            "--kubeconfig",
        ]
        path = Path(command[2])
        paths.append(path)
        assert path.stat().st_mode & 0o777 == 0o600
        assert (
            json.loads(path.read_text())["users"][0]["user"]["token"]
            == "private-offline-token"
        )
        assert kwargs["input"] == "replacement"
        return SimpleNamespace(returncode=0, stdout="observed", stderr="")

    def switch(_namespace, current, desired, **kwargs):
        assert current.endswith(baseline["image_digest"]) and desired.endswith(
            candidate["image_digest"]
        )
        assert kwargs["restore"] is True and kwargs["onboarding_enabled"] is True
        assert kwargs["run"](["replace", "-f", "-"], "replacement") == "observed"
        return {"restored": True}

    monkeypatch.setattr(rollback.switch, "switch_compatible", switch)
    result = rollback.protected_switch(
        environment,
        candidate,
        baseline,
        "candidate",
        record=diagnostics.append,
        session_factory=lambda _: object(),
        execute=execute,
    )
    assert result == {"restored": True}
    assert all(not path.exists() for path in paths)
    assert "private-offline-token" not in json.dumps(diagnostics)


def test_saved_readback_covers_all_revisions_session_and_operation_receipts(
    monkeypatch,
):
    fixture = {
        "tenant_id": "tenant",
        "product_id": "product",
        "project_id": "project",
        "session_id": "session",
    }
    provider = SimpleNamespace(
        request=object(),
        base_url="https://example.test",
        observer={"access_token": "observer"},
    )
    calls = []

    def read(_request, actor, method, url):
        assert actor is provider.observer and method == "get"
        calls.append(url)
        if "/changes" in url:
            return {
                "items": [{"revision": 1 if "cursor=" in url else 2}],
                "next_cursor": None if "cursor=" in url else "next",
            }
        return (
            fixture
            if url.endswith("/projects/project")
            else {"saved": url.rsplit("/", 1)[1]}
        )

    monkeypatch.setattr(rollback, "api_json", read)
    monkeypatch.setattr(
        rollback, "operation_inventory", lambda *_: [{"receipt_fingerprint": "c" * 64}]
    )
    result = rollback.saved_product(provider, fixture)
    assert len(calls) == 6 and set(result["revisions"]) == {"1", "2"}
    assert result["session"] == {"saved": "session"}
    assert result["operations"] == [{"receipt_fingerprint": "c" * 64}]
