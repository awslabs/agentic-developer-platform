"""Real Product-team connection handoff, installed CLI resume and owned cleanup."""

import os
from pathlib import Path
import re
from urllib.parse import urlencode

from tests.e2e.cli_uplift.operation_keys import project_operation_key
from tests.e2e.cli_uplift.product_handoffs import observe_callback_receipt
from tests.e2e.product_onboarding import product_v08_connection as connection
from tests.e2e.product_onboarding.product_v07_live import cli_arguments, installed_cli_release, scope_url, session_url


def handoff_fixture(request):
    from tests.e2e.chat.helpers import inject_tokens_and_navigate
    from tests.e2e.new_ui.product_release import check_served_assets, private_capture_directory
    from tests.e2e.new_ui.product_session_recovery import assert_cleanup_receipt
    from tests.e2e.new_ui.test_product_resume import checked_fixture, installed_cli, read_profile, read_session
    from tests.e2e.product_onboarding.product_v02_record import CaseEvidence, private_json

    source, requirements = (os.environ.get("PRODUCT_V08_" + key, "") for key in ("SOURCE_REVISION", "REQUIREMENTS_REVISION"))
    if (os.environ.get("PRODUCT_V08_LIVE_ENABLED") != "1" or source != os.environ.get("PRODUCT_EXPECTED_REVISION")
            or not all(re.fullmatch(r"[a-f0-9]{40}", value) for value in (source, requirements))):
        raise ValueError("Connection handoff requires an authorized pinned deployed release")
    provider = request.getfixturevalue("product_onboarding_live_provider")
    page = request.getfixturevalue("product_onboarding_live_page")
    binary, checksums = installed_cli_release()
    record = CaseEvidence()
    record.cli_events = []
    directory = Path(private_capture_directory(os.environ["E2E_SCREENSHOT_DIR"]))
    case = "connection_handoff"
    with provider.fixture(case, record) as fixture:
        checked_fixture(fixture, source)
        fixture.update(owned_fixture=True, handoff_request={"target": "oauth_connection", "action": "connect", "provider": "github"})
        prefix = fixture["run_id"] + "-" + case
        cleanup_result = None
        callback_observations = []

        def key(action):
            return project_operation_key(fixture["run_id"], fixture["project_id"], "handoff_" + action)

        def cli(action, session_id=None, extra=(), body=None):
            return installed_cli(binary, checksums, fixture["owner"], provider.base_url,
                                 cli_arguments(fixture, action, session_id, extra=extra), input_body=body, record=record)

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

        try:
            check_served_assets(provider.request, provider.base_url, fixture["frontend_release"], source)
            profile = read_profile(provider, provider.base_url, fixture)
            session = cli("start", extra=("--revision", str(profile["revision"]), "--idempotency-key", key("start")))
            session = cli("step", session["id"], extra=("--section", "financials", "--revision", str(session["revision"]),
                          "--idempotency-key", key("later"), "--input", "-"),
                          body={"action": "later", "reason": "Retain this financial decision while connecting the Product"})
            if session != read_session(provider, provider.base_url, fixture, session["id"]):
                raise AssertionError("Installed CLI progress differs from the independent saved session")
            token = connection.prepare(provider, case, fixture, session)
            started = {"before": session, "session_url": session_url(provider.base_url, fixture, session["id"])}

            def complete_admin(operation_id):
                connection.complete(provider, case, fixture, operation_id, token)

            def observe(operation_id):
                journal = provider.state.document["cases"][case]["connection_handoff"]
                observed = observe_callback_receipt(provider.request, fixture, {
                    **started, "operation_id": operation_id,
                    "operation_url": scope_url(provider.base_url, fixture, "/operations/" + operation_id),
                }, journal["credential_id"])
                callback_observations.append(observed)
                return observed

            yield {
                "fixture": fixture, "requirements_revision": requirements, "deployment_source_revision": source,
                "cli_sha256": checksums["adp"], "page": page, "provider": provider, "base_url": provider.base_url,
                "session_id": session["id"], "key": key("start_external"), "complete_admin": complete_admin,
                "receipt_observer": observe, "resume_cli": lambda session_id: cli("resume", session_id),
                "navigate": lambda: inject_tokens_and_navigate(page, fixture["owner"], path="/products/" + fixture["product_id"] + "/projects/" + fixture["project_id"]),
                "cleanup": cleanup,
            }
        finally:
            try:
                cleanup()
            finally:
                private_json(directory / (prefix + "-clients.json"), {
                    "run_id": fixture["run_id"], "source_revision": source, "cli_events": record.cli_events,
                    "api_readbacks": record.reads, "viewports": record.viewports, "callback_observations": callback_observations,
                    "connection": provider.state.document["cases"][case].get("connection_handoff"), "cleanup": cleanup_result,
                })


def repository_fixture(request, *, case="repository_recovery"):
    from tests.e2e.chat.helpers import inject_tokens_and_navigate
    from tests.e2e.new_ui.product_release import check_served_assets, private_capture_directory
    from tests.e2e.new_ui.product_session_recovery import assert_cleanup_receipt
    from tests.e2e.new_ui.test_product_resume import checked_fixture, installed_cli, read_profile, read_session
    from tests.e2e.product_onboarding.product_v02_record import CaseEvidence, private_json
    from tests.e2e.product_onboarding.product_v06_live import api_json, connection_pairs
    from tests.e2e.product_onboarding.product_v08_github import configured_transport
    from tests.e2e.product_onboarding.product_v08_repository import RepositoryRecovery, durable_observer
    from tests.e2e.product_onboarding.product_v08_callbacks import repository_callbacks

    source, requirements = (os.environ.get("PRODUCT_V08_" + key, "") for key in ("SOURCE_REVISION", "REQUIREMENTS_REVISION"))
    if (os.environ.get("PRODUCT_V08_LIVE_ENABLED") != "1" or source != os.environ.get("PRODUCT_EXPECTED_REVISION")
            or not all(re.fullmatch(r"[a-f0-9]{40}", value) for value in (source, requirements))):
        raise ValueError("Repository acceptance requires an authorized pinned deployed release")
    # Establish provider authority and a real template before opening a Product
    # fixture or permitting a browser to dispatch a provider mutation.
    github, installation, template, connection_id = configured_transport()
    binary, checksums = installed_cli_release()
    provider = request.getfixturevalue("product_onboarding_live_provider")
    page = request.getfixturevalue("product_onboarding_live_page")
    record = CaseEvidence()
    record.cli_events = []
    directory = Path(private_capture_directory(os.environ["E2E_SCREENSHOT_DIR"]))
    if case not in ("repository_recovery", "repository_cleanup"):
        raise ValueError("Unsupported owned repository fixture case")
    with provider.fixture(case, record) as fixture:
        checked_fixture(fixture, source)
        fixture["owned_fixture"] = True
        prefix = fixture["run_id"] + "-" + case
        cleanup_result = None

        def cli(action, session_id=None, extra=()):
            return installed_cli(binary, checksums, fixture["owner"], provider.base_url,
                                 cli_arguments(fixture, action, session_id, extra=extra), record=record)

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

        try:
            check_served_assets(provider.request, provider.base_url, fixture["frontend_release"], source)
            profile = read_profile(provider, provider.base_url, fixture)
            session = cli("start", extra=("--revision", str(profile["revision"]), "--idempotency-key",
                          project_operation_key(fixture["run_id"], fixture["project_id"], "repository_session")))
            if session != read_session(provider, provider.base_url, fixture, session["id"]):
                raise AssertionError("Repository CLI session differs from independent readback")
            options = api_json(provider.request, fixture["owner"], "get", session_url(provider.base_url, fixture, session["id"],
                "/repository-options?" + urlencode({"connection_id": connection_id, "template_id": str(template["id"])})))
            name = "eval-product-" + fixture["run_id"] + "-" + fixture["project_id"][:12]
            plan = {key: options[key] for key in ("connection_ref", "owner_native_id", "template_ref", "protections_ref")}
            plan.update(name=name, visibility="private", confirmed=False)
            source_url = scope_url(provider.base_url, fixture, "/sources?")
            cursor, source_item = None, None
            for _ in range(10):
                listing = api_json(provider.request, fixture["owner"], "get", source_url + urlencode({"limit": 50, **({"cursor": cursor} if cursor else {})}))
                # Validate the listing contract before selecting the exact
                # authorized connection; never choose the first GitHub item.
                connection_pairs(listing)
                source_item = next((item for item in listing["items"] if item.get("connection_ref") == plan["connection_ref"]), None)
                cursor = listing.get("next_cursor")
                if source_item is not None or not cursor:
                    break
            if not source_item or not source_item.get("label"):
                raise ValueError("Repository fixture cannot find its authorized connection in the served source list")
            recovery = RepositoryRecovery(provider, case, fixture, github, durable_observer(provider, case))
            recovery.prepare(session, plan, owner_login=installation["account"]["login"], installation_id=str(installation["id"]),
                             template_snapshot=template, expected_protections=options["protections"])
            fixture.update(owned_repository_name=name, owner_native_id=options["owner_native_id"], expected_protections=options["protections"],
                           source_label="GitHub connection" if source_item["label"].isdigit() else source_item["label"],
                           template_name=template.get("full_name") or template["name"], record_repository=recovery.record)
            yield {
                "fixture": fixture, "requirements_revision": requirements, "deployment_source_revision": source,
                "cli_sha256": checksums["adp"], "page": page, "provider": provider, "base_url": provider.base_url,
                "session_id": session["id"], "plan": plan, "keys": {"reconcile": project_operation_key(fixture["run_id"], fixture["project_id"], "repository_reconcile")},
                "provider_observer": recovery.observe, "resume_cli": lambda session_id: cli("resume", session_id),
                "verify_callbacks": lambda: repository_callbacks(provider, recovery, dict(os.environ), directory),
                "navigate": lambda: inject_tokens_and_navigate(page, fixture["owner"], path="/products/" + fixture["product_id"] + "/projects/" + fixture["project_id"]),
                "cleanup": cleanup,
                "repository_recovery": recovery, "record": record, "binary": binary, "checksums": checksums, "case": case,
            }
        finally:
            try:
                cleanup()
            finally:
                private_json(directory / (prefix + "-clients.json"), {
                    "run_id": fixture["run_id"], "source_revision": source, "cli_events": record.cli_events,
                    "api_readbacks": record.reads, "viewports": record.viewports,
                    "repository": provider.state.document["cases"][case].get("repository_recovery"),
                    "observations": provider.state.document["cases"][case].get("repository_observations"), "cleanup": cleanup_result,
                })
