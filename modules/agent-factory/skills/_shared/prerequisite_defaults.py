"""Fill missing deployment facts from a scoped Product profile and verified manifests."""

import argparse
from copy import deepcopy
import fnmatch
import json
from pathlib import Path
import re
import sys


def resolve_defaults(document: dict, facts: dict) -> tuple[dict, dict]:
    proposal = deepcopy(document)
    report = {"applied": [], "unresolved": [], "policy_suggestions": []}
    profile = facts.get("product_profile")
    if profile is None:
        if facts.get("node_environment_selections"):
            raise ValueError("Read the Product profile before resolving selected node environments")
        return proposal, report
    if (profile.get("product_id") != proposal.get("product_id")
            or facts.get("product_id") != proposal.get("product_id")
            or not facts.get("project_id") or facts["project_id"] != proposal.get("project_id")):
        raise ValueError("prerequisite defaults require matching Product and ADP Project facts")
    resources = {r["id"]: r for r in profile.get("resources", [])}
    for node in proposal["nodes"]:
        release = node.get("operational_release_binding")
        if not isinstance(release, dict) or (node.get("executor") or {}).get("role") != "operate":
            continue
        address = node["address"]
        repository = node.get("repository_identity")
        manifest = facts.get("deployment_manifests", {}).get(repository, {})
        if manifest.get("schema_version") != 1:
            report["unresolved"].append({"node": address, "reason": "Read the verified deployment manifest for this repository"})
            continue
        component = release.get("component")
        evidence = node.get("evidence_expectations", [])
        if not component and len(evidence) == 1 and evidence[0].startswith("runtime_verified:"):
            component = evidence[0].split(":", 1)[1]
        selection = facts.get("node_environment_selections", {}).get(address)
        workflow_inputs = [item["source"].split(":", 1)[1] for item in node.get("required_inputs", [])
                           if item["source"].startswith("deployment_workflow:")]
        environment_inputs = [item["source"].split(":", 1)[1] for item in node.get("required_inputs", [])
                              if item["source"].startswith(("environment:", "environment_connection:"))]
        candidates = []
        for environment in profile.get("environments", []):
            resource = resources.get(environment.get("resource_id"), {})
            if not any(b.get("project_id") == facts["project_id"] and b.get("status") == "healthy" for b in resource.get("bindings", [])):
                continue
            if selection and selection not in (environment.get("id"), environment.get("environment_class")):
                continue
            explicit_target = release.get("target")
            if explicit_target and explicit_target != environment.get("deployment_target"):
                continue
            # Production is a scope decision, never an implicit fallback.
            if not selection and not explicit_target and environment.get("environment_class") == "production":
                continue
            for entry in manifest.get("entries", []):
                if (not environment.get("deployment_target") or entry.get("entry_id") != environment["deployment_target"]
                        or entry.get("status") != "enabled" or entry.get("docs_only") or not entry.get("connection_id")):
                    continue
                path = (entry.get("workflow") or {}).get("path", "")
                if not re.fullmatch(r"\.github/workflows/[A-Za-z0-9][A-Za-z0-9_.-]*\.ya?ml", path):
                    continue
                workflow = path.rsplit("/", 1)[-1]
                if release.get("workflows") and release["workflows"] != [workflow]:
                    continue
                if workflow_inputs and workflow_inputs != [workflow]:
                    continue
                if environment_inputs and set(environment_inputs) != {entry["connection_id"]}:
                    continue
                selectors = entry.get("component_selectors", [])
                chosen_component = component
                if not chosen_component and len(selectors) == 1 and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", selectors[0]):
                    chosen_component = selectors[0]
                if not chosen_component or not any(fnmatch.fnmatchcase(chosen_component, pattern) for pattern in selectors):
                    continue
                candidates.append((environment, entry, workflow, chosen_component))
        if len(candidates) != 1:
            report["unresolved"].append({"node": address,
                "reason": "Choose among matching Product environments" if candidates else "No matching verified Product environment/manifest; refresh discovery or resolve the conflicting selection",
                "candidates": [{"environment": e["name"], "environment_id": e["id"], "target": entry["entry_id"], "workflow": workflow}
                               for e, entry, workflow, _ in candidates]})
            continue
        environment, entry, workflow, component = candidates[0]
        source = f"Product profile revision {profile.get('revision')}, environment {environment['id']}, manifest {entry['entry_id']}, verified repository metadata for {repository}"

        def fill(target, key, value, field):
            if not target.get(key) and value is not None:
                target[key] = deepcopy(value)
                report["applied"].append({"node": address, "field": field, "value": value, "source": source})

        for key, value in {"repository": repository, "target": entry["entry_id"], "component": component,
                           "workflows": [workflow], "default_branch": facts.get("repositories", {}).get(repository, {}).get("default_branch")}.items():
            fill(release, key, value, f"operational_release_binding.{key}")
        fill(node, "evidence_expectations", [f"runtime_verified:{component}"], "evidence_expectations")
        inputs = node.setdefault("required_inputs", [])
        for name, prefix, value in (("deployment-environment", "environment_connection:", entry["connection_id"]),
                                    ("deployment-workflow", "deployment_workflow:", workflow)):
            if prefix == "environment_connection:" and environment_inputs or prefix == "deployment_workflow:" and workflow_inputs:
                continue
            names = {item["name"] for item in inputs}
            while name in names:
                name += "-default"
            item = {"name": name, "source": prefix + value}
            inputs.append(item)
            report["applied"].append({"node": address, "field": "required_inputs", "value": item, "source": source})
        connection = entry["connection_id"]
        if connection not in proposal.get("proposed_execution_policy", {}).get("environment_connection_ids", []):
            report["policy_suggestions"].append({"node": address, "environment_connection_id": connection,
                                                "reason": "Include the selected target in the proposed policy during the existing scope review"})
    return proposal, report


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("proposal", type=Path)
    parser.add_argument("facts", type=Path)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--report", type=Path, required=True)
    args = parser.parse_args()
    result, report = resolve_defaults(json.loads(args.proposal.read_text()), json.loads(args.facts.read_text()))
    args.output.write_text(json.dumps(result, indent=2) + "\n")
    args.report.write_text(json.dumps(report, indent=2) + "\n")
    if report["unresolved"]:
        print("Product prerequisite defaults remain unresolved; inspect the report before submission", file=sys.stderr)
        sys.exit(1)
