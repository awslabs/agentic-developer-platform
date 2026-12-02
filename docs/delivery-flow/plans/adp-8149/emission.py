"""Rebind the reviewed refinement to the existing private draft; never submit it.

Read back the existing flow's plans first, then pass that private JSON file via
--plans-readback. The gateway preview/save still checks its version and hash.
The original proposal.review.json is retained as historical evidence.
"""

import argparse
import copy
import hashlib
import json
from pathlib import Path

PLAN = Path(__file__).resolve().parent


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--plans-readback", type=Path, required=True)
    args = parser.parse_args()
    private = PLAN / ".private"
    if args.plans_readback.resolve().parent != private.resolve():
        parser.error("Keep the exact plan readback in this plan's .private directory.")
    plans = json.loads(args.plans_readback.read_text())
    current = [plan for plan in plans if plan["superseded_at"] is None]
    if len(current) != 1:
        parser.error("Expected exactly one current registered plan.")
    stored = current[0]["plan_document"]
    if stored.get("execution_policy") or stored.get("execution_continuation"):
        parser.error("This helper only prepares an unaccepted draft revision.")
    path = PLAN / "proposal.refinement.review.json"
    refinement = json.loads((PLAN / "flow-refinement.json").read_text())
    if (
        hashlib.sha256(path.read_bytes()).hexdigest()
        != refinement["proposed_public_proposal_sha256"]
    ):
        parser.error("Review proposal changed; reconcile its review receipt first.")
    proposal = json.loads(path.read_text())
    stored_policy = copy.deepcopy(stored["proposed_execution_policy"])
    # Server serialization includes null stamp fields on an unaccepted policy.
    for field in ("policy_id", "policy_hash", "principal_id"):
        if stored_policy.get(field) is None:
            stored_policy.pop(field, None)
    if (
        any(proposal[key] != stored[key] for key in ("flow_slug", "intent_ref"))
        or proposal["proposed_execution_policy"] != stored_policy
    ):
        parser.error(
            "Refinement must preserve the existing flow, intent and proposed bounds."
        )
    for key in ("org_id", "product_id", "project_id"):
        if not stored.get(key):
            parser.error(f"Existing draft lacks its verified {key} binding.")
        proposal[key] = stored[key]
    bindings = {}
    for node in stored["nodes"]:
        if not node.get("repository_connection"):
            continue
        key = (node["repository_identity"], node["provider_repository_id"])
        binding = node["repository_connection"]
        if key in bindings and bindings[key] != binding:
            parser.error("Stored repository has conflicting connection bindings.")
        bindings[key] = binding
    for node in proposal["nodes"]:
        if "repository_connection" not in node:
            continue
        key = (node["repository_identity"], node["provider_repository_id"])
        if key not in bindings:
            parser.error("Refinement introduces an unverified repository binding.")
        node["repository_connection"] = copy.deepcopy(bindings[key])
    output = private / "proposal.refinement.authored.json"
    output.touch(mode=0o600, exist_ok=True)
    output.chmod(0o600)
    output.write_text(json.dumps(proposal, indent=2) + "\n")
    print(
        f"Prepared {len(proposal['nodes'])} authored nodes and {len(proposal['edges'])} edges; no API writes."
    )


if __name__ == "__main__":
    main()
