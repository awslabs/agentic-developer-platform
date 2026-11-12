"""Owned deferred-peer acceptance using real membership and operation readbacks."""

import os
import re
from contextlib import contextmanager
from copy import deepcopy
from pathlib import Path
from urllib.parse import quote

from tests.e2e.product_onboarding.product_v02_record import private_json


def show_peer_availability(page, fixture, directory):
    from playwright.sync_api import expect

    from tests.e2e.new_ui.product_navigation import open_product_section

    open_product_section(page)
    details = page.get_by_text("Product profile sharing", exact=True).locator("..")
    if details.get_attribute("open") is None:
        details.locator("summary").click()
    for title in ("Product Context", "Service profile sharing"):
        expect(details.get_by_role("heading", name=title + ": unavailable", exact=True)).to_be_visible()
    expect(details.get_by_text(re.compile("saved Product remains available"))).to_have_count(2)
    screenshot = directory / (fixture["run_id"] + "-peer-availability.png")
    page.screenshot(path=str(screenshot))
    screenshot.chmod(0o600)
    return {"screenshot": str(screenshot), "text": details.inner_text()}


def resume_peer_session(page, provider, fixture, session_id):
    from playwright.sync_api import expect

    from tests.e2e.chat.helpers import inject_tokens_and_navigate
    from tests.e2e.new_ui.product_navigation import open_product_section, product_session_status
    from tests.e2e.new_ui.test_product_resume import read_session

    route = "/products/" + quote(fixture["product_id"], safe="") + "/projects/" + quote(fixture["project_id"], safe="")
    inject_tokens_and_navigate(page, fixture["owner"], path=route)
    open_product_section(page, "Financials")
    # Returning to the saved tab resumes its stored session automatically.
    # Clicking Start again creates a separate start receipt even for that same
    # session, which is not an effect of the rejected peer requests.
    expect(product_session_status(page)).to_contain_text("Session " + session_id + " · Revision")
    return read_session(provider, provider.base_url, fixture, session_id)


def peer_fixture(request):
    from tests.e2e.product_onboarding.product_operation_observer import operation_inventory
    from tests.e2e.product_onboarding.product_v10_live import journeys_fixture

    journeys = journeys_fixture(request)
    # This selector runs in its own suite namespace. Reuse the existing owned
    # Idea Product lifecycle and its durable retirement instead of a new kind.
    with journeys["journeys"]["idea"]() as run:
        provider, fixture, record = run["provider"], run["fixture"], run["record"]
        directory = Path(os.environ["E2E_SCREENSHOT_DIR"])
        fixture["foreign"] = fixture["nonmember"]
        fixture["revoked"] = fixture["owner"]
        membership = provider.membership
        observations, membership_reads, browser_reads = [], [], []
        record.peer_attempts = []

        def observe_effects():
            operations = operation_inventory(provider, fixture, record)
            ref = private_json(directory / (fixture["run_id"] + f"-peer-operations-{len(observations) + 1}.json"), operations)
            result = {"operations": operations, "observation_ref": ref}
            observations.append(result)
            return result

        @contextmanager
        def revoked_access():
            baseline = membership.baseline()
            membership_reads.append({"phase": "before", "value": baseline})
            try:
                membership.revoke(provider.state)
                observed = membership.read()
                if observed["resource"]["membership_status"] != "revoked":
                    raise AssertionError("Peer denial actor was not independently revoked")
                membership_reads.append({"phase": "revoked", "value": observed})
                yield
            finally:
                membership.restore(provider.state)
                restored = membership.baseline()
                if membership.shape(restored) != membership.shape(baseline):
                    raise AssertionError("Peer denial membership was not restored")
                membership_reads.append({"phase": "restored", "value": restored})

        def create_ui_session():
            session, _message = run["create_ui_session"]()
            browser_reads.append(show_peer_availability(run["page"], fixture, directory))
            return session

        def resume_ui_session(session_id):
            session = resume_peer_session(run["page"], provider, fixture, session_id)
            browser_reads.append({"resumed_session": deepcopy(session)})
            return session

        try:
            yield {**run, "expected_cli_hashes": journeys["expected_cli_hashes"],
                   "create_ui_session": create_ui_session, "resume_ui_session": resume_ui_session,
                   "observe_effects": observe_effects, "revoked_access": revoked_access}
        finally:
            private_json(directory / (fixture["run_id"] + "-peer-observations.json"), {
                "source_revision": fixture["source_revision"], "run_id": fixture["run_id"],
                "requirements_revision": run["requirements_revision"], "suite_id": os.environ.get("PRODUCT_SUITE_ID"),
                "operations": observations, "membership": membership_reads, "browser": browser_reads,
                "attempts": record.peer_attempts,
            })
