"""Prepare real financial refusal inputs without fabricating effect observations.

Ordinary edits use Product APIs; expiry uses the protected fixture-retirement
capability. The denial driver independently reads saved financial values,
execution accounting, operation history and the connected source document.
"""

from copy import deepcopy
from datetime import date, timedelta
from urllib.parse import quote

from tests.e2e.product_onboarding.product_v06_live import api_json
from tests.e2e.product_onboarding.product_v07_live import cli_arguments, scope_url
from tests.e2e.product_onboarding.product_v09_live import financial_key


def prepare_denial_input(provider, fixture, prepared, binary, checksums, record, case):
    from tests.e2e.new_ui.test_product_resume import installed_cli, read_profile, read_session

    if case == "expired":
        from tests.e2e.product_onboarding.product_v09_expiry import expire_financial_input

        fixture["denial_key"] = financial_key(fixture, "deny_expired")
        return expire_financial_input(provider, fixture, prepared, record)
    if case not in ("stale", "revoked", "invalid_period"):
        raise ValueError("Unknown financial denial case")
    request = record.request(provider.request)
    session_id, proposal_id = prepared["session_id"], prepared["proposal_id"]
    before = read_profile(provider, provider.base_url, fixture)
    session = read_session(provider, provider.base_url, fixture, session_id)
    candidates = [item for item in session.get("proposals", []) if item.get("id") == proposal_id]
    if len(candidates) != 1 or session.get("revision") != before["revision"]:
        raise ValueError("Financial denial needs its current independently read proposal")
    proposal = candidates[0]
    selected = prepared["binding"]
    listing = api_json(request, fixture["observer"], "get", scope_url(provider.base_url, fixture, "/bindings?limit=50"))
    bindings = [item for item in listing.get("items", []) if item.get("id") == selected["id"]]
    if (listing.get("next_cursor") or len(bindings) != 1
            or bindings[0].get("project_id") != fixture["project_id"]
            or bindings[0].get("selection", {}).get("native_id") != selected["native_id"]
            or bindings[0].get("selection", {}).get("kind") != "document"
            or bindings[0].get("status") not in ("unverified", "healthy", "degraded")):
        raise ValueError("Financial denial source is not the owned active document binding")
    current = deepcopy(before.get("configuration", {}).get("financials", {}))
    if not current.get("allocations"):
        raise ValueError("Financial denial needs its existing proposed allocation")
    fixture["denial_key"] = financial_key(fixture, "deny_" + case)
    observed = {"case": case, "profile_before": before, "session_before": session}
    if case == "stale":
        suggested = proposal["configuration"]["financials"]["release_target_date"]
        base = proposal["base_values"]["/configuration/financials/release_target_date"]
        if current.get("release_target_date") != base:
            raise ValueError("Recover the existing financial conflict instead of overwriting it")
        changed_date = (date.fromisoformat(suggested) + timedelta(days=1)).isoformat()
        if changed_date == base:
            changed_date = (date.fromisoformat(suggested) + timedelta(days=2)).isoformat()
        saved = installed_cli(binary, checksums, fixture["owner"], provider.base_url,
            cli_arguments(fixture, "step", session_id, extra=("--section", "financials", "--revision", str(before["revision"]),
                          "--idempotency-key", financial_key(fixture, "conflicting_date"), "--input", "-")),
            input_body={"action": "save", "configuration": {"financials": {**current, "release_target_date": changed_date}}}, record=record)
        after = read_profile(provider, provider.base_url, fixture)
        resumed = read_session(provider, provider.base_url, fixture, session_id)
        # The API may project provenance as conflicting after a direct edit.
        # The source candidate, base values and remaining selections stay fixed.
        def source_value(item):
            return {**item, "provenance": [{key: value for key, value in proof.items() if key != "state"}
                                           for proof in item.get("provenance", [])]}

        if (after["revision"] != before["revision"] + 1
                or after["configuration"]["financials"] != {**current, "release_target_date": changed_date}
                or saved != resumed
                or [source_value(item) for item in resumed.get("proposals", [])]
                != [source_value(item) for item in session.get("proposals", [])]):
            raise AssertionError("Installed CLI conflict setup did not preserve the pending source suggestion")
        observed.update(profile_after=after, session_after=resumed)
    elif case == "revoked":
        unlinked = api_json(request, fixture["owner"], "delete",
            scope_url(provider.base_url, fixture, "/bindings/" + quote(selected["id"], safe="")),
            headers={"If-Profile-Revision": str(before["revision"]), "Idempotency-Key": financial_key(fixture, "revoke_document")})
        after = read_profile(provider, provider.base_url, fixture)
        resumed = read_session(provider, provider.base_url, fixture, session_id)
        if (unlinked.get("id") != selected["id"] or unlinked.get("status") != "unlinked"
                or after["configuration"]["financials"] != current
                or any(item.get("id") == proposal_id for item in resumed.get("proposals", []))):
            raise AssertionError("Document revocation did not hide the suggestion while preserving saved financial values")
        observed.update(unlinked=unlinked, profile_after=after, session_after=resumed)
    else:
        # The served form supplies the reversed dates. Setup must not submit a
        # successful edit or replace the allocation before that denied action.
        observed.update(profile_after=before, session_after=session)
    return observed
