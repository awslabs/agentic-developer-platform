"""Prepare source-backed financial proposals for the deployed V09 clients.

The caller owns the Product and document binding and must retire them in its
fixture finalizer. This preparation uses the served CLI and independent API
readbacks; it does not turn generated setup data into acceptance evidence.
"""

from copy import deepcopy
import os
from pathlib import Path
import re
from urllib.parse import quote

from tests.e2e.cli_uplift.product_financials import DATE_PATH
from tests.e2e.product_onboarding.product_v06_live import api_json
from tests.e2e.product_onboarding.product_v07_live import (
    cli_arguments,
    document_source_ref,
    document_binding,
    guidance_key,
    scope_url,
    installed_cli_release,
)

ALLOCATION_PATH = "/configuration/financials/allocations"


def financial_key(fixture, action):
    """Different Projects in one workflow attempt must not reuse an operation key."""
    return guidance_key(fixture["run_id"], "financial_" + action, project_id=fixture["project_id"])


def prepare_financial_import(provider, fixture, binding, binary, checksums, record):
    """Seed a proposed allocation, then import an authorized connected document.

    ``binding`` is a document association created by the caller on this owned
    Project. Validate its live identity before starting the onboarding session.
    The source itself is only read; the pending suggestion is never confirmed.
    """
    from tests.e2e.new_ui.test_product_resume import (
        checked_fixture,
        installed_cli,
        read_profile,
        read_session,
    )

    checked_fixture(fixture, fixture["source_revision"])
    if not isinstance(binding, dict) or not all(
        isinstance(binding.get(name), str) and binding[name] for name in ("id", "native_id")
    ):
        raise ValueError("Financial setup needs the owned document binding receipt")
    base_url = provider.base_url
    request = record.request(provider.request)
    current = read_profile(provider, base_url, fixture)
    # Binding listings are bounded here because this setup owns one fresh
    # Project. Do not pick an arbitrary document from another Project or page.
    listing = api_json(request, fixture["observer"], "get", scope_url(base_url, fixture, "/bindings?limit=50"))
    selected = [item for item in listing.get("items", []) if item.get("id") == binding["id"]]
    selection = selected[0].get("selection", {}) if len(selected) == 1 else {}
    if (
        listing.get("next_cursor")
        or len(selected) != 1
        or selected[0].get("project_id") != fixture["project_id"]
        or selection.get("kind") != "document"
        or selection.get("provider") != "github"
        or selection.get("native_id") != binding["native_id"]
        or selected[0].get("status") not in ("unverified", "healthy", "degraded")
    ):
        raise ValueError("Financial setup document is not an accessible binding of this Project")
    if (current.get("configuration") or {}).get("financials"):
        raise ValueError("Financial setup must not overwrite an existing financial plan")
    history = api_json(request, fixture["observer"], "get", scope_url(base_url, fixture, "/changes?limit=100"))
    targets = [item for item in history.get("items", []) if item.get("revision") == current["revision"]]
    if len(targets) != 1 or not targets[0].get("event_id") or any(
        targets[0].get(key) != fixture[key] for key in ("tenant_id", "product_id", "project_id")
    ):
        raise ValueError("Financial setup has no independently readable target revision")

    session = installed_cli(
        binary, checksums, fixture["owner"], base_url,
        cli_arguments(fixture, "start", extra=(
            "--revision", str(current["revision"]),
            "--idempotency-key", financial_key(fixture, "start"),
        )), record=record,
    )
    session_id = session["id"]
    allocation = {
        "id": "manual-" + fixture["project_id"],
        "name": "Existing proposed cloud plan",
        "amount": {"amount": "75.00", "currency": "USD"},
        "category": "cloud",
        "period_start": "2026-10-01",
        "period_end": "2026-12-31",
        "approval_status": "proposed",
        "owner_ref": {"kind": "user", "id": fixture["actor_id"]},
        "target_ref": {
            "tenant_id": fixture["tenant_id"],
            "project_id": fixture["project_id"],
            "source_connection_id": "adp.profile",
            "record_type": "product",
            "record_id": fixture["product_id"],
            "record_revision": targets[0]["event_id"],
        },
    }
    saved = installed_cli(
        binary, checksums, fixture["owner"], base_url,
        cli_arguments(fixture, "step", session_id, extra=(
            "--section", "financials", "--revision", str(session["revision"]),
            "--idempotency-key", financial_key(fixture, "seed"), "--input", "-",
        )), input_body={"action": "save", "configuration": {"financials": {"allocations": [allocation]}}},
        record=record,
    )
    before = read_profile(provider, base_url, fixture)
    if before["configuration"].get("financials") != {"allocations": [allocation]} or saved != read_session(
        provider, base_url, fixture, session_id
    ):
        raise AssertionError("The installed CLI seed disagrees with independent saved financial values")

    imported = installed_cli(
        binary, checksums, fixture["owner"], base_url,
        cli_arguments(fixture, "guide", session_id, extra=(
            "--revision", str(before["revision"]),
            "--idempotency-key", financial_key(fixture, "import"),
            "--mode", "financial", "--input", "-",
        )), input_body={"message": "Import the connected financial document"}, record=record,
    )
    pending = read_session(provider, base_url, fixture, session_id)
    after = read_profile(provider, base_url, fixture)
    # Source observation can update derived readiness when the document is
    # read. The persisted profile values and their revision must stay intact.
    saved_fields = ("tenant_id", "product_id", "project_id", "revision", "product", "configuration", "provenance")
    if any(after[key] != before[key] for key in saved_fields):
        raise AssertionError("Importing a financial suggestion changed the saved Product profile")
    if imported.get("mode") != "financial" or imported.get("proposals") != pending.get("proposals"):
        raise AssertionError("Installed CLI proposals disagree with the independently resumed session")
    candidates = pending.get("proposals", [])
    if len(candidates) != 1 or set(candidates[0].get("remaining_paths", [])) != {DATE_PATH, ALLOCATION_PATH}:
        raise AssertionError("Selective import requires one pending date-and-allocation proposal")
    candidate = candidates[0]
    suggested = candidate.get("configuration", {}).get("financials", {})
    if not suggested.get("release_target_date") or suggested.get("allocations") == [allocation]:
        raise AssertionError("Financial source must propose independently selectable changes")
    source_ref = document_source_ref(pending, binding["native_id"])
    if any(source_ref.get(key) != fixture[key] for key in ("tenant_id", "project_id")):
        raise AssertionError("Financial proposal provenance belongs to another scope")
    return {
        "session_id": session_id,
        "proposal_id": candidate["id"],
        "source_ref": source_ref,
        "binding": deepcopy(binding),
        "profile_before_confirmation": after,
        "session_before_confirmation": pending,
        "session_path": scope_url(base_url, fixture, "/onboarding-sessions/" + quote(session_id, safe="")),
    }


def selective_fixture(request):
    """One durable owned Product per browser/CLI parameter, with real cleanup."""
    mode = request.getfixturevalue("mode")
    if mode not in ("browser", "cli"):
        raise ValueError("Financial selective fixture needs a browser or CLI parameter")
    yield from financial_fixture(request, "financial_" + mode, mode)


def resume_fixture(request):
    """Owned cross-client recovery with independent receipt and source readback."""
    yield from financial_fixture(request, "financial_resume", "browser")


def denial_fixture(request):
    case, mode = (request.getfixturevalue(name) for name in ("case", "mode"))
    modes = {"stale": "browser", "expired": "cli", "revoked": "api", "invalid_period": "browser"}
    if case not in modes or modes[case] != mode:
        raise ValueError("Financial denial requires the selected case and real client surface")
    yield from financial_fixture(request, "financial_" + case, mode, denial_case=case)


def financial_fixture(request, case, mode, *, denial_case=None):
    """Share owned preparation and retirement for financial acceptance cases."""
    from tests.e2e.new_ui.product_release import check_served_assets, private_capture_directory
    from tests.e2e.new_ui.product_session_recovery import assert_cleanup_receipt
    from tests.e2e.new_ui.test_product_resume import checked_fixture
    from tests.e2e.product_onboarding.product_v02_record import CaseEvidence, private_json

    source, requirements = (os.environ.get("PRODUCT_V09_" + key, "") for key in ("SOURCE_REVISION", "REQUIREMENTS_REVISION"))
    if (not all(re.fullmatch(r"[a-f0-9]{40}", value) for value in (source, requirements))
            or source != os.environ.get("PRODUCT_EXPECTED_REVISION")
            or os.environ.get("PRODUCT_V09_LIVE_ENABLED") != "1"):
        raise ValueError("Financial fixture requires an authorized pinned deployment")
    directory = Path(private_capture_directory(os.environ["E2E_SCREENSHOT_DIR"]))
    provider = request.getfixturevalue("product_onboarding_live_provider")
    page = request.getfixturevalue("product_onboarding_live_page")
    binary, checksums = installed_cli_release()
    record = CaseEvidence()
    record.cli_events = []
    record.denial_events = []
    with provider.fixture(case, record) as fixture:
        fixture["evidence_record"] = record
        checked_fixture(fixture, source)
        fixture["owned_fixture"] = True
        fixture["confirmation_key"] = financial_key(fixture, "confirm")
        prefix = fixture["run_id"] + "-" + case
        cleanup_result = None
        source_observations = []
        denial_setup = None
        operation_observations = []

        def cleanup():
            nonlocal cleanup_result
            if cleanup_result is None:
                try:
                    if mode == "browser":
                        screenshot = directory / (prefix + ".png")
                        page.screenshot(path=str(screenshot))
                        screenshot.chmod(0o600)
                        record.viewports.append({"viewport": page.viewport_size, "screenshot": str(screenshot)})
                finally:
                    # Reconcile committed receipts even when setup, capture or
                    # confirmation lost its response. No provider is deleted.
                    observed = provider.cleanup(case, record.request(provider.request))
                    assert_cleanup_receipt(observed, fixture)
                    receipt_ref = private_json(directory / (prefix + "-cleanup.json"), observed)
                    cleanup_result = {**observed, "source_revision": source, "status": "verified", "receipt_ref": receipt_ref}
            return cleanup_result

        try:
            check_served_assets(provider.request, provider.base_url, fixture["frontend_release"], source)
            binding = document_binding(provider, fixture, provider.base_url, idempotency_key=financial_key(fixture, "document"))
            prepared = prepare_financial_import(provider, fixture, binding, binary, checksums, record)
            observers = {}
            if case == "financial_resume" or denial_case:
                from tests.e2e.product_onboarding.product_v09_observe import document_observer

                source_readback = document_observer(binding, prepared["source_ref"])

                def observe_source():
                    observed = source_readback()
                    source_observations.append(observed)
                    return observed

            if case == "financial_resume":
                from tests.e2e.product_onboarding.product_v09_observe import confirmation_receipts

                fixture["exclusion_key"] = financial_key(fixture, "exclude")
                observers = {
                    "observe_source": observe_source,
                    "observe_receipts": lambda: confirmation_receipts(provider, fixture, prepared["session_id"], record),
                }
            if denial_case:
                from tests.e2e.product_onboarding.product_operation_observer import operation_inventory
                from tests.e2e.product_onboarding.product_v09_denial import prepare_denial_input

                denial_setup = prepare_denial_input(provider, fixture, prepared, binary, checksums, record, denial_case)

                def observe_effects():
                    operations = operation_inventory(provider, fixture, record)
                    operation_observations.append(operations)
                    return {"operations": operations, "source_document": observe_source()}

                observers = {"case": denial_case, "observe_effects": observe_effects,
                             "source_markers": [binding["native_id"], prepared["source_ref"]["source_connection_id"]]}
            yield {
                **prepared, **observers, "fixture": fixture, "page": page, "provider": provider,
                "base_url": provider.base_url, "binary": binary, "checksums": checksums,
                "record": record, "mode": mode, "requirements_revision": requirements,
                "deployment_source_revision": source, "cleanup": cleanup,
            }
        finally:
            try:
                cleanup()
            finally:
                # Retain actual observations even when setup, assertions or
                # cleanup failed. Pytest's JUnit report owns the result status.
                private_json(directory / (prefix + "-clients.json"), {
                    "run_id": fixture["run_id"], "source_revision": source, "mode": mode,
                    "cli_events": record.cli_events, "api_readbacks": record.reads, "viewports": record.viewports,
                    "source_observations": source_observations, "operation_observations": operation_observations,
                    "denial_setup": denial_setup, "denial_events": record.denial_events, "cleanup": cleanup_result,
                })
