"""Compile the confirmed plan with the installed skill, preserving private facts.

Run from the repository root. Real bindings and executable proposals stay in the
ignored .private directory. proposal.review.json is a sanitized review copy only.
"""

import copy
import importlib.util
import json
import os
from pathlib import Path
import sys

PLAN = Path(__file__).resolve().parent
ROOT = PLAN.parents[3]


def write_json(path, value, private=False):
    path.write_text(json.dumps(value, indent=2) + "\n")
    if private:
        path.chmod(0o600)


def main():
    skill = Path.home() / ".codex/skills/adp-flow/scripts/plan_writer.py"
    spec = importlib.util.spec_from_file_location("adp_flow_writer", skill)
    writer = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(writer)
    private = PLAN / ".private"
    private.mkdir(mode=0o700, exist_ok=True)
    os.chmod(private, 0o700)
    facts = json.loads((private / "facts.json").read_text())
    intent = writer.load_intent(PLAN / "intent.md")
    ledger = json.loads((PLAN / "story-mapping.json").read_text())
    intent["policy"]["limits"]["max_spend_usd"] = facts["delivery_allowance_usd"]
    proposal, policy, _ = writer.build_plan(intent, ledger, facts)
    proposal["project_id"] = facts["project_id"]
    groups = json.loads((PLAN / "file-groups.json").read_text())
    sys.path[:0] = [
        str(ROOT / "modules/gateway"),
        str(ROOT / "libs/python/deployment-evidence/src"),
        str(ROOT / "modules/agent-context/eval/product_context"),
    ]
    from src.orchestration.repository_evaluation_contract import harness_digest
    from runner import selected_cases

    addresses = {
        node["address"].rsplit("/", 1)[1]: node["address"]
        for node in proposal["nodes"]
        if node["kind"] == "story"
    }
    for node in proposal["nodes"]:
        if node["kind"] == "story":
            node["file_groups"] = groups[node["address"].rsplit("/", 1)[1]]
        if node["kind"] != "eval":
            continue
        wave = node["address"].split("/")[-2]
        terminal = {"w1": "s3", "w2": "s8", "w3": "s12"}[wave]
        mode = "live" if wave == "w3" else "integration"
        cases = [case["id"] for case in selected_cases(wave)]
        expected = {
            "schema_version": 1,
            "mode": mode,
            "wave": wave,
            "accepted": True,
            "required_runs": 1,
        }
        predicates = [
            {
                "criterion_id": f"{wave}-{key}",
                "pointer": "/" + key,
                "operation": "equals",
                "expected": value,
            }
            for key, value in expected.items()
        ]
        for key, value in {
            "accepted": True,
            "cleanup_status": "passed",
            "counts": {
                "required": len(cases),
                "passed": len(cases),
                "failed": 0,
                "blocked": 0,
                "skipped": 0,
                "not_run": 0,
            },
        }.items():
            predicates.append(
                {
                    "criterion_id": f"{wave}-run-{key}",
                    "pointer": "/runs/0/" + key,
                    "operation": "equals",
                    "expected": value,
                }
            )
        predicates.append(
            {
                "criterion_id": f"{wave}-cases",
                "pointer": "/runs/0/results",
                "operation": "records",
                "expected": cases,
                "id_field": "case_id",
                "required_fields": {
                    "status": ["passed"],
                    "assertions": [
                        {
                            "selector_executed": True,
                            "no_skip_or_failure": True,
                            "process_succeeded": True,
                        }
                    ],
                },
            }
        )
        # Exactly one report, independently checked against the versioned case set.
        predicates.append(
            {
                "criterion_id": f"{wave}-runs",
                "pointer": "/runs",
                "operation": "records",
                "expected": [True],
                "id_field": "accepted",
            }
        )
        parents = [
            edge["from_address"]
            for edge in proposal["edges"]
            if edge["to_address"] == node["address"]
            and edge["from_address"] in addresses.values()
        ]
        node["repository_connection"] = {
            "provider": "github",
            "installation_id": facts["repositories"][facts["home_repository"]][
                "installation_id"
            ],
        }
        node["evaluation"] = {
            "schema_version": 1,
            "acceptance_mode": "machine",
            "evidence_schema": "repository-evaluation/v1",
            "runner": {
                "adapter": "engine-repository-evidence-v1",
                "repository": facts["home_repository"],
                "repository_id": node["provider_repository_id"],
                "harness_sha256": harness_digest(),
            },
            "predecessors": [
                {
                    "address": address,
                    "required_checks": [{"name": "check", "app_id": 15368}],
                }
                for address in parents
            ],
            "workflows": [
                {
                    "criterion_id": wave + "-workflow",
                    "path": ".github/workflows/product-context-evaluation.yml",
                    "source": {"predecessor": addresses[terminal]},
                    "definition": {"predecessor": addresses[terminal]},
                    "dispatch_only": True,
                    "required_jobs": ["Evaluate Product Context"],
                    "artifacts": [
                        {
                            "name": "product-context-evaluation",
                            "path": "report.json",
                            "predicates": predicates,
                        }
                    ],
                }
            ],
            "max_age_seconds": 604800,
        }
        proposal["proposed_execution_policy"]["evaluation_acceptance"][
            node["address"]
        ] = "machine"
    write_json(private / "proposal.authored.json", proposal, True)
    policy["proposed_execution_policy"] = proposal["proposed_execution_policy"]
    policy["financial_limits_status"] = (
        "separate accepted-plan financial API; not applied by draft registration"
    )
    policy["proposed_financial_limits"] = {
        "max_spend_usd": facts["delivery_allowance_usd"],
        "max_chain_spend_usd": facts["delivery_allowance_usd"],
        "max_run_spend_usd": "300",
    }
    write_json(PLAN / "policy-intent.json", policy)
    review = copy.deepcopy(proposal)
    review["org_id"] = "example-organization"
    review["product_id"] = "00000000-0000-0000-0000-000000000000"
    review["project_id"] = "00000000-0000-0000-0000-000000000001"
    for node in review["nodes"]:
        if "repository_connection" in node:
            node["repository_connection"]["installation_id"] = 1
    write_json(PLAN / "proposal.review.json", review)
    print(
        f"Compiled {len(proposal['nodes'])} nodes; private executable and sanitized review copy written."
    )


if __name__ == "__main__":
    main()
