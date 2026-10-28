"""Protected real-client Security scenarios; missing live authority is not acceptance."""

import os
import sys
from urllib.parse import urlsplit
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "live"))
from clients_setup import LiveSetupDriver
from fixtures import load_live_fixture
from scenarios import clients_and_setup


def test_clients_and_setup():
    path = os.environ.get("ADP_L5_SECURITY_LIVE_CONFIG")
    if not path:
        pytest.skip("deployed-target: protected owner-authorized configuration is required")
    if os.environ.get("ADP_L5_SECURITY_LIVE_ENABLED") != "I_ACCEPT_PAID_TESTS":
        pytest.fail("explicit protected paid-test enablement is required before live setup")
    fixture = load_live_fixture(path)
    from playwright.sync_api import sync_playwright

    for case in fixture["cases"]:
        case = {**case, "deadline_seconds": fixture["limits"]["deadline_seconds"],
                "max_attempts": fixture["limits"]["max_attempts"]}
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=True)
            context = browser.new_context()
            import json
            access = json.dumps(os.environ[case["ui_access_token_env"]])
            identity = json.dumps(os.environ[case["ui_id_token_env"]])
            ui_origin = urlsplit(case["ui_url"])
            expected_origin = ui_origin.scheme + "://" + ui_origin.netloc
            context.add_init_script(script=(
                f"if (location.origin === {json.dumps(expected_origin)}) {{"
                f"sessionStorage.setItem('cognito_access_token', {access});"
                f"sessionStorage.setItem('cognito_id_token', {identity});"
                "sessionStorage.setItem('cognito_token_expiry', String(Date.now() + 3600000));}"
            ))
            driver = LiveSetupDriver(case, context.new_page())
            try:
                clients_and_setup(case, fixture["limits"], driver)
            finally:
                driver.close()
                context.close()
                browser.close()


def test_real_security_assessments():
    path = os.environ.get("ADP_L5_SECURITY_LIVE_CONFIG")
    if not path:
        pytest.skip("deployed-target: protected provider and source fixture required")
    if os.environ.get("ADP_L5_SECURITY_LIVE_ENABLED") != "I_ACCEPT_PAID_TESTS":
        pytest.fail("explicit protected paid-test enablement required before assessment")
    from assessment_live import LiveAssessmentDriver
    from assessment_scenarios import real_security_assessments

    fixture = load_live_fixture(path)
    for selected in fixture["cases"]:
        case = {**selected, "deadline_seconds": fixture["limits"]["deadline_seconds"],
                "max_attempts": fixture["limits"]["max_attempts"]}
        driver = LiveAssessmentDriver(case)
        try:
            real_security_assessments(case, driver)
        finally:
            driver.close()


def test_isolation_recovery_cleanup():
    path = os.environ.get("ADP_L5_SECURITY_LIVE_CONFIG")
    if not path:
        pytest.skip("deployed-target: protected fault and independent readback fixtures required")
    if os.environ.get("ADP_L5_SECURITY_LIVE_ENABLED") != "I_ACCEPT_PAID_TESTS":
        pytest.fail("explicit protected paid-test enablement required before recovery faults")
    from recovery_live import LiveRecoveryDriver
    from recovery_scenarios import isolation_recovery_cleanup

    fixture = load_live_fixture(path)
    selected, foreign = fixture["cases"]
    case = {**selected, "deadline_seconds": fixture["limits"]["deadline_seconds"],
            "max_attempts": fixture["limits"]["max_attempts"]}
    driver = LiveRecoveryDriver(case, foreign)
    try:
        isolation_recovery_cleanup(case, foreign, driver)
    finally:
        driver.close()


def test_context_reuse():
    path = os.environ.get("ADP_L5_SECURITY_LIVE_CONFIG")
    if not path:
        pytest.skip("deployed-target: protected Context and later agent fixtures required")
    if os.environ.get("ADP_L5_SECURITY_LIVE_ENABLED") != "I_ACCEPT_PAID_TESTS":
        pytest.fail("explicit protected paid-test enablement required before Context replay")
    from context_live import LiveContextDriver
    from context_scenarios import context_reuse

    fixture = load_live_fixture(path)
    selected, foreign = fixture["cases"]
    case = {**selected, "deadline_seconds": fixture["limits"]["deadline_seconds"],
            "max_attempts": fixture["limits"]["max_attempts"]}
    driver = LiveContextDriver(case, foreign)
    try:
        context_reuse(case, foreign, driver)
    finally:
        driver.close()
