"""Selector guards preserve real workflow identity and independent owned scopes."""

from contextlib import contextmanager
import subprocess
import sys
from types import SimpleNamespace

import pytest

from tests.e2e.cli_uplift.product_guidance import REQUIRED_CHECKS
from tests.e2e.product_onboarding import test_v10

SOURCE = "a" * 40
REQUIREMENTS = "b" * 40
RUN = "product-42-1"


def selected():
    trace, fixtures = [], {}
    hashes = {"adp": "c" * 64, "adp-onboard.py": "d" * 64}

    @contextmanager
    def owned(point):
        trace.append(("open", point))
        try:
            yield fixtures[point]
        finally:
            trace.append(("close", point))

    def cleanup(point):
        fixture = fixtures[point]["fixture"]
        trace.append(("cleanup", point))
        return {"run_id": RUN, "product_id": fixture["product_id"], "project_id": fixture["project_id"],
                "source_revision": SOURCE, "status": "verified", "owned_absent": True,
                "shared_unchanged": True, "receipt_ref": "private:cleanup-" + point}

    for point in REQUIRED_CHECKS:
        fixture = {"owned_fixture": True, "source_revision": SOURCE, "run_id": RUN, "tenant_id": "tenant",
                   "product_id": "product-" + point, "project_id": "project-" + point,
                   "frontend_release": {"verified": True}}
        fixtures[point] = {
            "fixture": fixture, "deployment_source_revision": SOURCE, "requirements_revision": REQUIREMENTS,
            "checksums": dict(hashes), "provider": SimpleNamespace(request=object()),
            "base_url": "https://example.invalid", "binary": "adp", "record": object(),
            "create_ui_session": lambda: None, "observe_provider": lambda: {},
            "cleanup": lambda point=point: cleanup(point),
        }
    return {"run_id": RUN, "journeys": {point: lambda point=point: owned(point) for point in REQUIRED_CHECKS},
            "expected_cli_hashes": hashes}, trace, fixtures


def test_full_selector_checks_every_starting_point_with_one_workflow_and_serial_cleanup(monkeypatch):
    run, trace, fixtures = selected()
    checked = []
    calls = []
    monkeypatch.setattr(test_v10, "check_served_assets", lambda *args: checked.append(args[-1]))
    monkeypatch.setattr(test_v10, "run_full_journey", lambda _journey, point, source, requirements:
                        calls.append((point, source, requirements)) or {"starting_point": point})
    results = test_v10.run_cli_full_journeys(run, SOURCE, REQUIREMENTS)
    assert set(results) == set(REQUIRED_CHECKS)
    assert {fixture["fixture"]["run_id"] for fixture in fixtures.values()} == {RUN}
    assert all(result["cleanup"]["status"] == "verified" for result in results.values())
    assert calls == [(point, SOURCE, REQUIREMENTS) for point in REQUIRED_CHECKS]
    assert checked == [SOURCE] * len(REQUIRED_CHECKS)
    assert trace == [(action, point) for point in REQUIRED_CHECKS for action in ("open", "cleanup", "close")]


@pytest.mark.parametrize("fault", ("missing_journey", "non_factory", "wrong_source", "wrong_run", "missing_scope",
                                    "missing_hash", "wrong_hash_pin", "no_cleanup", "unowned"))
def test_full_selector_rejects_missing_or_unpinned_fixtures(monkeypatch, fault):
    run, trace, fixtures = selected()
    first = next(iter(REQUIRED_CHECKS))
    journey = fixtures[first]
    if fault == "missing_journey":
        run["journeys"].pop(first)
    elif fault == "non_factory":
        run["journeys"][first] = journey
    elif fault == "wrong_source":
        journey["deployment_source_revision"] = "f" * 40
    elif fault == "wrong_run":
        journey["fixture"]["run_id"] = "product-99-1"
    elif fault == "missing_scope":
        journey["fixture"].pop("project_id")
    elif fault == "missing_hash":
        journey["checksums"].pop("adp-onboard.py")
    elif fault == "wrong_hash_pin":
        run["expected_cli_hashes"] = {"adp": "e" * 64, "adp-onboard.py": "d" * 64}
    elif fault == "no_cleanup":
        journey["cleanup"] = None
    else:
        journey["fixture"]["owned_fixture"] = False
    monkeypatch.setattr(test_v10, "run_full_journey", lambda *_args: pytest.fail("Ran unpinned fixture"))
    with pytest.raises(ValueError, match="V10"):
        test_v10.run_cli_full_journeys(run, SOURCE, REQUIREMENTS)
    assert trace == ([] if fault in ("missing_journey", "non_factory") else [("open", first), ("close", first)])


@pytest.mark.parametrize("shared", ("product_id", "project_id"))
def test_full_selector_rejects_reused_scope_even_with_one_truthful_workflow(monkeypatch, shared):
    run, trace, fixtures = selected()
    first, second = list(REQUIRED_CHECKS)[:2]
    fixtures[second]["fixture"][shared] = fixtures[first]["fixture"][shared]
    monkeypatch.setattr(test_v10, "check_served_assets", lambda *_args: None)
    monkeypatch.setattr(test_v10, "run_full_journey", lambda *_args: {"revision": 2})
    with pytest.raises(ValueError, match="separate owned Products and Projects"):
        test_v10.run_cli_full_journeys(run, SOURCE, REQUIREMENTS)
    assert trace == [("open", first), ("cleanup", first), ("close", first), ("open", second), ("close", second)]


@pytest.mark.parametrize("fault", ("journey", "cleanup", "cleanup_exception", "foreign_cleanup"))
def test_full_selector_closes_failed_journey_before_creating_another(monkeypatch, fault):
    run, trace, fixtures = selected()
    first = next(iter(REQUIRED_CHECKS))
    monkeypatch.setattr(test_v10, "check_served_assets", lambda *_args: None)
    monkeypatch.setattr(test_v10, "run_full_journey", lambda *_args: {"revision": 2})
    if fault == "journey":
        monkeypatch.setattr(test_v10, "run_full_journey", lambda *_args: pytest.fail("Independent readback failed"))
        exception, message = pytest.fail.Exception, "readback failed"
    elif fault == "cleanup_exception":
        def failed_cleanup():
            trace.append(("cleanup", first))
            raise RuntimeError("Private cleanup unavailable")
        fixtures[first]["cleanup"] = failed_cleanup
        exception, message = RuntimeError, "cleanup unavailable"
    else:
        old = fixtures[first]["cleanup"]
        fixtures[first]["cleanup"] = lambda: {**old(), **(
            {"status": "failed"} if fault == "cleanup" else {"project_id": "foreign-project"})}
        exception, message = AssertionError, "cleanup"
    with pytest.raises(exception, match=message):
        test_v10.run_cli_full_journeys(run, SOURCE, REQUIREMENTS)
    assert trace == [("open", first), ("cleanup", first), ("close", first)]


def test_live_selector_is_collectable_and_requires_authorized_fixture(monkeypatch):
    selector = "tests/e2e/product_onboarding/test_v10.py::live_cli_full_journeys"
    result = subprocess.run([sys.executable, "-m", "pytest", "--collect-only", "-q", selector],
                            capture_output=True, text=True, timeout=30, check=False)
    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout.splitlines().count(selector) == 1
    monkeypatch.setenv("PRODUCT_V10_LIVE_ENABLED", "1")
    monkeypatch.setenv("PRODUCT_V10_SOURCE_REVISION", SOURCE)
    monkeypatch.setenv("PRODUCT_V10_REQUIREMENTS_REVISION", REQUIREMENTS)
    request = SimpleNamespace(getfixturevalue=lambda _: pytest.fail("No authorized V10 fixture"))
    with pytest.raises(pytest.fail.Exception, match="No authorized V10 fixture"):
        test_v10.live_cli_full_journeys(request)
