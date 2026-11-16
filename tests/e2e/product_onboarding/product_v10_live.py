"""Real V10 journeys share a workflow identity and own separate Product scopes."""

from contextlib import contextmanager
from functools import partial
import json
import os
import re
from urllib.parse import quote

from tests.e2e.cli_uplift.product_guidance import REQUIRED_CHECKS
from tests.e2e.product_onboarding.product_v06_live import api_json
from tests.e2e.product_onboarding.product_v07_live import installed_cli_release, scope_url


def source_inventory(provider, fixture, record):
    """Read complete connection identities and bindings with an observer session.

    Resource previews inside the connection catalogue are deliberately excluded:
    this observes the source selections owned by the Project, not all resources
    in accounts to which this user happens to have access.
    """
    result = {}
    request = record.request(provider.request)
    for collection in ("sources", "bindings"):
        cursor, seen, items = None, set(), []
        for _ in range(5):
            suffix = "/" + collection + "?limit=50" + ("&cursor=" + quote(cursor, safe="") if cursor else "")
            page = api_json(request, fixture["observer"], "get", scope_url(provider.base_url, fixture, suffix))
            if not isinstance(page.get("items"), list) or len(page["items"]) > 50:
                raise ValueError("Journey source inventory is not a bounded page")
            for item in page["items"]:
                if collection == "sources":
                    reference = item.get("connection_ref")
                    if not isinstance(reference, dict) or not all(reference.get(key) for key in ("kind", "id")):
                        raise ValueError("Journey source inventory has an unidentified connection")
                    value = {"connection_ref": reference, "provider": item.get("provider")}
                else:
                    if not item.get("id") or item.get("project_id") != fixture["project_id"]:
                        raise ValueError("Journey source inventory includes another Project")
                    value = item
                encoded = json.dumps(value, sort_keys=True, separators=(",", ":"))
                if encoded in items:
                    raise ValueError("Journey source inventory repeated an item")
                items.append(encoded)
            cursor = page.get("next_cursor")
            if cursor is None:
                result[collection] = sorted(items)
                break
            if not isinstance(cursor, str) or not cursor or cursor in seen:
                raise ValueError("Journey source inventory has an invalid cursor")
            seen.add(cursor)
        else:
            raise ValueError("Journey source inventory exceeded its page bound")
    return result


def journeys_fixture(request, *, release=False):
    """Return factories; each Product is created and retired before the next one."""
    from tests.e2e.new_ui.product_release import check_served_assets, private_capture_directory
    from tests.e2e.new_ui.product_session_recovery import assert_cleanup_receipt
    from tests.e2e.new_ui.test_product_guidance import start_guidance_in_browser
    from tests.e2e.new_ui.test_product_resume import checked_fixture
    from tests.e2e.product_onboarding.product_v02_record import CaseEvidence, private_json

    source, requirements = (os.environ.get("PRODUCT_V10_" + name, "") for name in ("SOURCE_REVISION", "REQUIREMENTS_REVISION"))
    if (not all(re.fullmatch(r"[a-f0-9]{40}", value) for value in (source, requirements))
            or source != os.environ.get("PRODUCT_EXPECTED_REVISION") or os.environ.get("PRODUCT_V10_LIVE_ENABLED") != "1"):
        raise ValueError("V10 journeys require an authorized pinned deployment")
    directory = private_capture_directory(os.environ["E2E_SCREENSHOT_DIR"])
    provider = request.getfixturevalue("product_onboarding_live_provider")
    page = request.getfixturevalue("product_onboarding_live_page")
    binary, checksums = installed_cli_release()

    @contextmanager
    def owned_journey(starting_point):
        # The existing release lifecycle permits direct edit/replay tests;
        # guidance lifecycles deliberately restrict edits to their journey.
        case = "v11_release" if release else "cli_" + starting_point
        record = CaseEvidence()
        record.cli_events = []
        with provider.fixture(case, record) as fixture:
            fixture["evidence_record"] = record
            checked_fixture(fixture, source)
            fixture["owned_fixture"] = True
            prefix = fixture["run_id"] + "-" + case
            cleanup_result = None
            inventories = []

            def cleanup():
                nonlocal cleanup_result
                if cleanup_result is None:
                    try:
                        screenshot = directory / (prefix + ".png")
                        page.screenshot(path=str(screenshot))
                        screenshot.chmod(0o600)
                        record.viewports.append({"viewport": page.viewport_size, "screenshot": str(screenshot)})
                    finally:
                        observed = provider.cleanup(case, record.request(provider.request))
                        assert_cleanup_receipt(observed, fixture)
                        reference = private_json(directory / (prefix + "-cleanup.json"), observed)
                        cleanup_result = {**observed, "source_revision": source, "status": "verified", "receipt_ref": reference}
                return cleanup_result

            def observe_provider():
                observed = source_inventory(provider, fixture, record)
                inventories.append(observed)
                return observed

            try:
                check_served_assets(provider.request, provider.base_url, fixture["frontend_release"], source)
                yield {
                    "fixture": fixture, "provider": provider, "page": page, "base_url": provider.base_url,
                    "binary": binary, "checksums": checksums, "record": record,
                    "deployment_source_revision": source, "requirements_revision": requirements,
                    "create_ui_session": lambda: start_guidance_in_browser(page, provider, provider.base_url, fixture),
                    "observe_provider": observe_provider, "cleanup": cleanup,
                }
            finally:
                try:
                    cleanup()
                finally:
                    private_json(directory / (prefix + "-clients.json"), {
                        "run_id": fixture["run_id"], "product_id": fixture["product_id"], "project_id": fixture["project_id"],
                        "source_revision": source, "starting_point": starting_point, "cli_events": record.cli_events,
                        "requirements_revision": requirements, "suite_id": os.environ.get("PRODUCT_SUITE_ID"),
                        "api_readbacks": record.reads, "viewports": record.viewports, "source_inventories": inventories,
                        "cleanup": cleanup_result,
                    })

    points = ("idea",) if release else REQUIRED_CHECKS
    return {"run_id": provider.run_id, "journeys": {point: partial(owned_journey, point) for point in points},
            "expected_cli_hashes": checksums}
