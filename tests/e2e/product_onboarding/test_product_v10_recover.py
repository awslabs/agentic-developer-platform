"""Exercise same-job interruption recovery with synthetic, private journals."""

import hashlib
import json
import os
from contextlib import contextmanager
from copy import deepcopy
from types import SimpleNamespace

import pytest

from tests.e2e.new_ui.product_fixture_provider import BrowserFixtureProvider
from tests.e2e.product_onboarding import (
    product_v10_recover as recovery,
    product_v10_rollback as rollback,
)
from tests.e2e.product_onboarding.product_v02_record import private_json
from tests.e2e.product_onboarding.product_v10_attempts import RELEASE_SELECTOR, suite_id
from tests.e2e.product_onboarding.test_product_v10_rollback import environment  # noqa: F401


@pytest.fixture
def control(tmp_path, environment):  # noqa: F811
    tmp_path.chmod(0o700)
    digest = hashlib.sha256(RELEASE_SELECTOR.encode()).hexdigest()[:8]
    work = tmp_path / "pass-1/issue-8267-ac-03" / ("selected-" + digest)
    screenshots = work / "test-results/screenshots"
    screenshots.mkdir(parents=True, mode=0o700)
    (work / "test-results").chmod(0o700)
    selected_suite = suite_id("pass-1", "AC-03", RELEASE_SELECTOR)
    selected = {
        **environment,
        "PRODUCT_SUITE_ID": selected_suite,
        "E2E_SCREENSHOT_DIR": str(screenshots),
        "E2E_CLOUDFRONT_URL": "https://example.test",
    }
    pointer = screenshots / "v10-rollback-control.json"
    private_json(
        pointer,
        {
            **rollback.execution_identity(environment),
            "source_revision": environment["PRODUCT_EXPECTED_REVISION"],
            "suite_id": selected_suite,
        },
    )
    member = {
        "id": "owner",
        "org_id": "tenant",
        "kind": "member",
        "resource": {"membership_status": "active", "role": "member", "teams": []},
    }
    receipt = {
        "run_id": "product-42-1",
        "suite_id": selected_suite,
        "source_revision": "a" * 40,
        "cases": {
            "cli_idea": {
                "run_id": "product-42-1",
                "product_id": "owned-product",
                "project_id": "owned-project",
                "fixture_removed": True,
                "owned_absent": True,
                "shared_unchanged": True,
            }
        },
        "memberships": {"owner": {"baseline": member, "observed": deepcopy(member)}},
        "ownership_lock": {"released": True, "version": "observed"},
    }
    return SimpleNamespace(
        root=tmp_path,
        work=work,
        screenshots=screenshots,
        pointer=pointer,
        environment=selected,
        receipt=receipt,
    )


def test_no_rollback_pointer_requires_no_credentials_or_client(tmp_path, environment):  # noqa: F811
    assert (
        recovery.recover(
            tmp_path,
            environment,
            credentials=lambda: pytest.fail("no credentials needed"),
        )
        == []
    )


def test_only_original_pending_suite_is_selected(control):
    assert recovery.pending_controls(control.root, control.environment) == [
        (control.work, control.environment)
    ]
    private_json(
        control.work / "test-results/product-suite-cleanup.json", control.receipt
    )
    assert recovery.pending_controls(control.root, control.environment) == []


@pytest.mark.parametrize("fault", ["run", "suite", "source", "symlink", "mode"])
def test_foreign_or_unowned_recovery_pointer_refused(control, fault):
    document = json.loads(control.pointer.read_text())
    if fault == "run":
        document["run_id"] = "product-43-1"
    elif fault == "suite":
        document["suite_id"] = "another-suite"
    elif fault == "source":
        document["source_revision"] = "f" * 40
    control.pointer.write_text(json.dumps(document))
    if fault == "mode":
        control.pointer.chmod(0o644)
    elif fault == "symlink":
        other = control.pointer.with_name("other.json")
        control.pointer.rename(other)
        control.pointer.symlink_to(other)
    with pytest.raises(ValueError):
        recovery.pending_controls(control.root, control.environment)


def test_incomplete_cleanup_does_not_hide_pending_recovery(control):
    control.receipt["ownership_lock"]["released"] = False
    private_json(
        control.work / "test-results/product-suite-cleanup.json", control.receipt
    )
    with pytest.raises(ValueError, match="released lock"):
        recovery.pending_controls(control.root, control.environment)


@pytest.mark.parametrize("failed", [False, True])
def test_recovery_reclaims_original_suite_then_retains_cleanup_and_disposes_client(
    control, monkeypatch, failed
):
    calls = []
    request = SimpleNamespace(dispose=lambda: calls.append("disposed"))

    @contextmanager
    def playwright():
        yield SimpleNamespace(request=SimpleNamespace(new_context=lambda: request))

    def recover():
        calls.append("recover")
        if failed:
            raise RuntimeError("candidate still unready")
        return control.receipt

    def build(selected, origin, client, _control, **kwargs):
        assert selected["PRODUCT_SUITE_ID"] == control.environment["PRODUCT_SUITE_ID"]
        assert os.environ["PRODUCT_SUITE_ID"] == selected["PRODUCT_SUITE_ID"]
        assert os.environ["E2E_SCREENSHOT_DIR"] == str(control.screenshots)
        assert origin == "https://example.test" and client is request
        assert kwargs == {"recovery_run_id": "product-42-1", "onboarding_enabled": True}
        calls.append("build")
        return SimpleNamespace(recover=recover)

    monkeypatch.setenv("PRODUCT_SUITE_ID", "original")
    args = dict(
        build=build,
        credentials=lambda: {"access_token": "offline-control"},
        playwright_factory=playwright,
    )
    if failed:
        with pytest.raises(RuntimeError, match="candidate still unready"):
            recovery.recover(control.root, control.environment, **args)
        assert not (control.work / "test-results/product-suite-cleanup.json").exists()
    else:
        assert recovery.recover(control.root, control.environment, **args) == [
            {"suite_id": control.environment["PRODUCT_SUITE_ID"], "status": "recovered"}
        ]
        assert recovery.pending_controls(control.root, control.environment) == []
    assert calls == ["build", "recover", "disposed"]
    assert os.environ["PRODUCT_SUITE_ID"] == "original"


@pytest.mark.parametrize("failed", [False, True])
def test_provider_restores_candidate_before_retirement_or_releasing_ownership(
    monkeypatch, tmp_path, failed
):
    calls = []
    state = SimpleNamespace(
        document={
            "release_recovery": {"restore_required": True},
            "cases": {},
            "membership": {
                "resource": {"membership_status": "active", "role": "member"}
            },
        },
        namespace="suite",
        release=lambda: calls.append("release") or {"released": True},
    )
    provider = SimpleNamespace(
        state=state,
        editor_membership=None,
        run_id="product-42-1",
        binding={"source_revision": "a" * 40},
        membership=SimpleNamespace(
            baseline_key="membership",
            restore=lambda _: calls.append("membership"),
            baseline=lambda: {
                "resource": {"membership_status": "active", "role": "member"}
            },
        ),
    )

    def restore(subject, _env, directory):
        assert subject is provider and directory == tmp_path
        calls.append("restore_candidate")
        if failed:
            raise RuntimeError("restoration failed")
        state.document["release_recovery"]["restore_required"] = False

    monkeypatch.setenv("E2E_SCREENSHOT_DIR", str(tmp_path))
    monkeypatch.setattr(rollback, "restore_pending", restore)
    if failed:
        with pytest.raises(RuntimeError, match="restoration failed"):
            BrowserFixtureProvider.recover(provider)
        assert calls == ["restore_candidate"]
    else:
        assert (
            BrowserFixtureProvider.recover(provider)["ownership_lock"]["released"]
            is True
        )
        assert calls == ["restore_candidate", "membership", "release"]
