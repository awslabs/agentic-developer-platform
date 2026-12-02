"""Verify the canonical draft-to-granted plan transition and its human decision."""
import copy
from datetime import datetime, timezone
import re

from modules.gateway.src.orchestration.execution_policy import ExecutionPolicy, stamp_policy

from .common import digest, require


def stamped_reason(body):
    # Our fixed test reasons never contain a system marker. Refuse instead of
    # implementing the gateway's free-text marker escaping a second time.
    reason = body["reason"]
    require(len(reason) <= 2000 and not re.search(r"\[(input-path|plan-hash)=", reason, re.I), "invalid_test_gate_reason")
    return f"[input-path=dashboard] [plan-hash={body['expected_plan_hash']}] {reason}"


def approval_decision(decisions, *, node_id, body, owner, started_at):
    matches = [d for d in decisions if d.get("node_id") == node_id and d.get("kind") == "gate_approved"
               and d.get("actor_id") == owner["user_id"] and d.get("actor_kind") == "human"
               and d.get("reason") == stamped_reason(body) and d.get("to_state") == "passed"
               and datetime.fromisoformat(d["created_at"].replace("Z", "+00:00"))
                   .replace(tzinfo=timezone.utc).timestamp() >= started_at - 5]
    require(len(matches) == 1, "original_gate_decision_not_confirmed")
    return matches[0]


def granted_successor(versions, *, draft_binding, decision_id, owner):
    drafts = [p for p in versions if p["plan_hash"] == draft_binding["hash"] and p["version"] == draft_binding["version"]]
    active = [p for p in versions if not p.get("superseded_at")]
    require(len(versions) == 2 and len(drafts) == len(active) == 1, "unexpected_plan_versions_after_acceptance")
    draft, granted = drafts[0], active[0]
    require(digest(draft["plan_document"]) == draft_binding["document_sha256"] and draft.get("superseded_at")
            and granted["version"] == draft["version"] + 1 and granted["plan_hash"] != draft["plan_hash"]
            and granted.get("accepted_by_decision_id") == decision_id, "granted_plan_decision_binding_changed")
    expected = copy.deepcopy(draft["plan_document"])
    proposed = expected.get("proposed_execution_policy")
    require(proposed and not expected.get("execution_policy"), "reviewed_draft_policy_missing")
    # Same pure canonical model/stamping routine used by compile.accept_execution_policy.
    # This verifies defaults, normalized expiry and content-derived id/hash, as well
    # as the principal. No field outside this canonical promotion may change.
    stamped = stamp_policy(ExecutionPolicy.model_validate(proposed), principal_id=owner["user_id"], org_id=owner["org_id"])
    expected.update(proposed_execution_policy=None, execution_policy=stamped.model_dump(mode="json"))
    require(granted["plan_document"] == expected, "granted_plan_scope_changed")
    return {"hash": granted["plan_hash"], "version": granted["version"],
            "document_sha256": digest(granted["plan_document"]), "accepted_by_decision_id": decision_id}
