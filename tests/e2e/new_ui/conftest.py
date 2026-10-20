"""Live NUI-01 fixtures. Shared Cognito session restoration requires PR #5115.

The SPA restores sessionStorage on startup; hosted OAuth is a separate flow.
Failed feature reads and unexpected flag states are errors when enabled.
Ordinary repository runs skip only this package.
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from tests.e2e.chat.helpers import (
    CLOUDFRONT_URL,
    fetch_test_credentials,
    get_cognito_tokens,
    inject_tokens_and_navigate,
    take_failure_screenshot,
)

PACKAGE = Path(__file__).resolve().parent


class SessionTokens(dict):
    """Keep pytest fixture-argument diagnostics from printing credentials."""

    def __repr__(self):
        return "<in-memory Cognito tokens>"


def pytest_configure(config):
    config.addinivalue_line("markers", "preview_on: requires a verified live flag-on deployment")
    config.addinivalue_line("markers", "preview_off: requires a verified live flag-off deployment")
    if os.environ.get("PRODUCT_EXPECTED_REVISION") and os.environ.get("E2E_NEW_UI_ENABLED") == "1":
        from tests.e2e.product_onboarding.product_v02_record import BrowserEvidence

        config.product_evidence = BrowserEvidence(Path("test-results"), os.environ)


def pytest_sessionfinish(session, exitstatus):
    evidence = getattr(session.config, "product_evidence", None)
    if evidence is not None:
        evidence.write()
    resume_evidence = getattr(session.config, "product_resume_evidence", None)
    if resume_evidence is not None:
        resume_evidence.write()


@pytest.fixture
def product_case_evidence(request, product_run_fixture):
    evidence = getattr(request.config, "product_evidence", None)
    if evidence is None:
        pytest.fail("Product cases require the pinned browser workflow evidence context")
    evidence.bind(product_run_fixture)
    return evidence.case(request.node.nodeid)


def pytest_collection_modifyitems(config, items):
    enabled = os.environ.get("E2E_NEW_UI_ENABLED", "").lower() in ("1", "true", "yes")
    expected = os.environ.get("E2E_NEW_UI_EXPECTED_FLAG", "")
    own_items = [item for item in items if Path(item.path).resolve().is_relative_to(PACKAGE)]
    if not own_items:
        return
    if not enabled:
        for item in own_items:
            item.add_marker(pytest.mark.skip(reason="Requires E2E_NEW_UI_ENABLED=1 and a deployed environment"))
        return
    if expected not in ("on", "off"):
        raise pytest.UsageError("Set E2E_NEW_UI_EXPECTED_FLAG=on or off explicitly for a live new-UI run")
    opposite = "preview_off" if expected == "on" else "preview_on"
    deselected = [item for item in own_items if item.get_closest_marker(opposite)]
    if deselected:
        config.hook.pytest_deselected(items=deselected)
        items[:] = [item for item in items if item not in deselected]


@pytest.fixture(scope="session")
def base_url():
    return CLOUDFRONT_URL.rstrip("/")


@pytest.fixture(scope="session")
def cognito_tokens():
    return SessionTokens(get_cognito_tokens(fetch_test_credentials()))


@pytest.fixture(scope="package")
def browser_instance():
    from playwright.sync_api import sync_playwright

    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True)
        yield browser
        browser.close()


@pytest.fixture(scope="package", autouse=True)
def deployed_features(browser_instance, cognito_tokens, base_url):
    """Verify the real deployment independently of later browser simulations."""
    context = browser_instance.new_context()
    try:
        response = context.request.get(
            base_url + "/api/features",
            headers={"Authorization": "Bearer " + cognito_tokens["access_token"]},
            timeout=30_000,
        )
        assert response.status == 200, f"Live features read failed: HTTP {response.status}"
        features = response.json().get("features")
        assert isinstance(features, dict), "Live features response has no features object"
        assert isinstance(features.get("new_ui"), bool), "Live new_ui flag is missing or not boolean"
        expected = os.environ["E2E_NEW_UI_EXPECTED_FLAG"] == "on"
        assert features["new_ui"] is expected, "Live preview flag differs from E2E_NEW_UI_EXPECTED_FLAG"
        return features
    finally:
        context.close()


@pytest.fixture
def page(browser_instance):
    context = browser_instance.new_context(viewport={"width": 1440, "height": 1000}, service_workers="block")
    page = context.new_page()
    yield page
    context.close()


@pytest.fixture
def authed_page(page, cognito_tokens):
    """Real Cognito tokens restored by the shared helper; not hosted OAuth."""
    inject_tokens_and_navigate(page, cognito_tokens, path="/activity")
    yield page


@pytest.fixture(scope="package")
def product_provider(browser_instance, cognito_tokens, base_url):
    from .product_fixture_provider import build_provider

    context = browser_instance.new_context(service_workers="block")
    try:
        provider = build_provider(os.environ, base_url, context.request, cognito_tokens)
        try:
            yield provider
        finally:
            provider.recover()
    finally:
        context.close()


@pytest.fixture
def product_run_fixture(request, product_provider):
    evidence = getattr(request.config, "product_evidence", None)
    if evidence is None:
        pytest.fail("Product fixture requires the pinned workflow evidence context")
    case = {"test_product_create": "create", "test_product_conflict_denial": "conflict",
            "test_product_evidence": "evidence"}[request.node.name]
    with product_provider.fixture(case, evidence.case(request.node.nodeid)) as fixture:
        evidence.bind(fixture)
        yield fixture


@pytest.fixture
def product_scope_fixture(product_provider):
    import json

    fixture_path = Path(os.environ["PRODUCT_SCOPE_FIXTURE_PATH"])
    if fixture_path.stat().st_mode & 0o077:
        raise ValueError("Protected scope fixture must not be group or world readable")
    fixture = json.loads(fixture_path.read_text())
    binding = product_provider.binding
    if any(fixture.get(key) != binding[key] for key in ("run_id", "source_revision", "tenant_id", "actor_id")):
        raise ValueError("Scope fixture differs from the protected browser run")
    if fixture["source_revision"] != os.environ["PRODUCT_EXPECTED_REVISION"] or fixture.get("owned_fixture") is not True:
        raise ValueError("Scope fixture requires pinned source and run ownership")
    scopes = fixture.get("scopes")
    if not isinstance(scopes, list) or len(scopes) != 2 or len({scope["project_id"] for scope in scopes}) != 2:
        raise ValueError("Exactly two distinct run-owned delivery scopes are required")
    return fixture


@pytest.fixture(scope="package")
def product_resume_provider(browser_instance, cognito_tokens, base_url):
    from .product_fixture_provider import build_provider

    context = browser_instance.new_context(service_workers="block")
    try:
        provider = build_provider(os.environ, base_url, context.request, cognito_tokens, onboarding_enabled=True)
        try:
            yield provider
        finally:
            provider.recover()
    finally:
        context.close()


@pytest.fixture
def product_resume_fixture(request, product_resume_provider, page):
    from .product_release import private_capture_directory
    from tests.e2e.product_onboarding.product_v05_record import ResumeEvidence

    evidence = getattr(request.config, "product_resume_evidence", None)
    if evidence is None:
        if not os.environ.get("PRODUCT_EXPECTED_REVISION") or not os.environ.get("E2E_NEW_UI_ENABLED") == "1":
            pytest.fail("Resume needs pinned browser workflow evidence")
        evidence = ResumeEvidence(Path("test-results"), os.environ)
        request.config.product_resume_evidence = evidence
    cases = {"test_resume_ui_to_cli": "resume_ui", "test_resume_cli_to_ui": "resume_cli",
             "test_progress_math": "progress", "test_resume_recovery": "recovery"}
    record = evidence.case(request.node.nodeid)
    if record is None:
        pytest.fail("Resume case is missing from the V05 evidence inventory")
    directory = private_capture_directory(os.environ["E2E_SCREENSHOT_DIR"])
    with product_resume_provider.fixture(cases[request.node.name], record) as fixture:
        evidence.bind(fixture)
        fixture["evidence_record"] = record
        page.context.tracing.start(screenshots=True, snapshots=True)
        try:
            yield fixture
        finally:
            screenshot = directory / f"{fixture['run_id']}-{cases[request.node.name]}.png"
            trace = directory / f"{fixture['run_id']}-{cases[request.node.name]}.zip"
            try:
                page.screenshot(path=str(screenshot))
                screenshot.chmod(0o600)
            finally:
                page.context.tracing.stop(path=str(trace))
                trace.chmod(0o600)
            record.viewports.append({"screenshot": str(screenshot), "trace": str(trace)})


@pytest.hookimpl(tryfirst=True, hookwrapper=True)
def pytest_runtest_makereport(item, call):
    outcome = yield
    report = outcome.get_result()
    evidence = getattr(item.config, "product_evidence", None)
    record = evidence.case(item.nodeid) if evidence is not None else None
    if record is not None:
        record.phases[report.when] = report.outcome
    resume_evidence = getattr(item.config, "product_resume_evidence", None)
    resume_record = resume_evidence.case(item.nodeid) if resume_evidence is not None else None
    if resume_record is not None:
        resume_record.phases[report.when] = report.outcome
    if Path(item.path).resolve().is_relative_to(PACKAGE) and report.when == "call" and report.failed:
        page = item.funcargs.get("page")
        if page:
            try:
                path = take_failure_screenshot(page, item.name)
                os.chmod(path, 0o600)
                report.sections.append(("Private failure screenshot", path))
            except Exception:
                pass
