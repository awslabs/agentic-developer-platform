"""Expire the owned financial fixture's real proposal through protected retirement."""

from copy import deepcopy
from datetime import datetime, timezone
import hashlib
import json

from tests.e2e.new_ui.test_product_resume import read_profile, read_session
from tests.e2e.product_onboarding.product_operation_observer import operation_inventory


def expire_financial_input(provider, fixture, prepared, record):
    case = "financial_expired"
    state = getattr(provider, "state", None)
    if not callable(getattr(provider, "retire", None)) or not isinstance(getattr(state, "document", None), dict):
        raise ValueError("Expiry requires the protected fixture retirement capability; it cannot manufacture an expired response")
    stored = state.document.get("cases", {}).get(case, {})
    manifest = stored.get("manifest")
    if (not isinstance(manifest, dict) or not stored.get("document")
            or any(manifest.get(key) != fixture[key] for key in ("tenant_id", "actor_id", "run_id", "source_revision", "product_id", "project_id"))):
        raise ValueError("Expiry requires the original owned financial-expired fixture manifest")
    session_id, proposal_id = prepared["session_id"], prepared["proposal_id"]
    journal = stored.get("proposal_retirement")
    if journal is None:
        before = read_profile(provider, provider.base_url, fixture)
        session = read_session(provider, provider.base_url, fixture, session_id)
        candidates = [item for item in session.get("proposals", []) if item.get("id") == proposal_id]
        if len(candidates) != 1:
            raise ValueError("Expiry needs the imported suggestion before its first control request")
        journal = {"selection": {"session_id": session_id, "proposal_id": proposal_id, "revision": before["revision"]},
                   "profile_before": before, "session_before": session, "original_expires_at": candidates[0]["expires_at"], "receipt": None}
    elif (journal.get("selection", {}).get("session_id") != session_id
          or journal.get("selection", {}).get("proposal_id") != proposal_id):
        raise ValueError("Resume the original proposal retirement instead of replacing its selection")
    manifest = deepcopy(manifest)
    if provider.binding.get("scope_fixture_mode") == "connected_scope":
        manifest.update(scope_fixture_mode="connected_scope", fixture_editor_id=provider.binding["editor_id"])
    value = deepcopy(state.document)
    value["cases"][case].update(manifest=manifest, proposal_retirement=journal)
    state.save(value)
    receipt = provider.retire({**manifest, "proposal_retirement": journal["selection"]})
    if (not isinstance(receipt, dict) or receipt.get("status") != "expired"
            or any(receipt.get(key) != fixture[key] for key in ("tenant_id", "product_id", "project_id", "run_id", "source_revision"))
            or any(receipt.get(key) != val for key, val in journal["selection"].items())
            or receipt.get("original_expires_at") != journal["original_expires_at"]
            or not receipt.get("operation_id") or journal["receipt"] is not None and journal["receipt"] != receipt):
        raise AssertionError("Protected proposal retirement did not return its original scoped receipt")
    expiry = datetime.fromisoformat(receipt["expires_at"].replace("Z", "+00:00"))
    if expiry.tzinfo is None or expiry > datetime.now(timezone.utc):
        raise AssertionError("Protected proposal retirement has not actually expired")
    inventory = operation_inventory(provider, fixture, record)
    matching = [item for item in inventory if item["id"] == receipt["operation_id"]]
    fingerprint = hashlib.sha256(json.dumps(receipt, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    if (len(matching) != 1 or matching[0]["kind"] != "expireFixtureProposal" or matching[0]["state"] != "succeeded"
            or matching[0]["has_provider_operation"] is not False or matching[0]["receipt_fingerprint"] != fingerprint):
        raise AssertionError("Proposal expiry receipt was not independently read from its stored operation")
    after = read_profile(provider, provider.base_url, fixture)
    resumed = read_session(provider, provider.base_url, fixture, session_id)
    if (after != journal["profile_before"] or resumed.get("proposals")
            or any(resumed.get(key) != journal["session_before"].get(key) for key in ("id", "tenant_id", "product_id", "project_id", "revision", "steps", "state"))):
        raise AssertionError("Proposal expiry changed saved values or left the retired suggestion available")
    value = deepcopy(state.document)
    value["cases"][case]["proposal_retirement"] = {**journal, "receipt": receipt}
    state.save(value)
    return {"case": "expired", "control_receipt": receipt, "operations": inventory,
            "profile_before": journal["profile_before"], "session_before": journal["session_before"],
            "profile_after": after, "session_after": resumed}
