"""Check authoring requirements the engine intentionally treats as optional."""

import json
import re
import sys
from pathlib import Path


def check_prerequisites(document: dict) -> None:
    """Static authoring checks; never require future receipts or probe credentials.

    Kept outside accepted-plan validation to preserve historical plan identities.
    The gateway schema validator remains authoritative for field shapes.
    """
    policy = document["proposed_execution_policy"]
    nodes = {node["address"]: node for node in document["nodes"]}
    if len(nodes) != len(document["nodes"]):
        raise ValueError("prerequisites require unique node addresses")
    parents = {address: set() for address in nodes}
    errors = []

    def fail(address, message):
        errors.append(f"node {address}: {message}")

    for edge in document.get("edges", []):
        source, target = edge["from_address"], edge["to_address"]
        if source not in nodes or target not in nodes:
            fail(target, f"dependency {source} -> {target} must name existing nodes")
        else:
            parents[target].add(source)
    for address, node in nodes.items():
        executor = node.get("executor") or {}
        operating = executor.get("role") == "operate"
        inputs = node.get("required_inputs", [])
        sources = []
        names = set()
        for item in inputs:
            name, source = item.get("name"), item.get("source")
            if not isinstance(name, str) or not name.strip() or name in names:
                fail(address, "required_inputs need distinct nonblank names")
            if isinstance(name, str):
                names.add(name)
            if not isinstance(source, str) or ":" not in source:
                fail(address, f"input {name}: use a supported source reference")
                continue
            sources.append(source)
            kind, value = source.split(":", 1)
            if kind == "node":
                if value not in nodes:
                    fail(address, f"input {name}: producer {value} does not exist")
                else:
                    parents[address].add(value)
            elif kind in {"environment", "environment_connection"}:
                if not value or value not in policy.get("environment_connection_ids", []):
                    fail(address, f"input {name}: environment connection {value} is outside the proposed policy")
            elif kind == "repository":
                if not value or value not in policy.get("repository_ids", []):
                    fail(address, f"input {name}: repository {value} is outside the proposed policy")
            elif kind in {"deployment_workflow", "deployment_source_revision", "deployment_definition_revision", "deployment_branch"}:
                pattern = {"deployment_workflow": r"[A-Za-z0-9][A-Za-z0-9_.-]*\.ya?ml",
                           "deployment_source_revision": r"[0-9a-f]{40}",
                           "deployment_definition_revision": r"[0-9a-f]{40}",
                           "deployment_branch": r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}"}[kind]
                if not operating or not re.fullmatch(pattern, value):
                    fail(address, f"input {name}: {kind} requires an operate executor and a valid value")
            else:
                fail(address, f"input {name}: unsupported source type {kind}")
        binding = node.get("operational_release_binding")
        evidence = node.get("evidence_expectations", [])
        deployment = binding is not None or any(s.startswith("deployment_") for s in sources) or any(e.startswith("runtime_verified:") for e in evidence)
        if operating or deployment:
            if (node.get("repository_connection") or {}).get("provider") != "github":
                fail(address, "operations require the supported GitHub operations adapter")
        if operating:
            if executor.get("kind") != "agent" or executor.get("persona") not in {"operations", "agent-codex-operations"}:
                fail(address, "operate executor requires a supported operations persona")
            if "operate" not in policy.get("allowed_actions", []):
                fail(address, "operate executor requires operate in proposed policy.allowed_actions")
            if not inputs:
                fail(address, "operate executor needs named required_inputs for its actual prerequisites")
        if not deployment:
            continue
        if not operating or node.get("kind") != "story":
            fail(address, "deployment requires an operate story executor")
        if node.get("delivery_mode") == "code_only":
            fail(address, "deployment cannot have a code_only completion boundary")
        if len(evidence) != 1 or not re.fullmatch(r"runtime_verified:[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", evidence[0]):
            fail(address, "deployment needs exactly one runtime_verified:<component> evidence expectation")
        workflows = [s.split(":", 1)[1] for s in sources if s.startswith("deployment_workflow:")]
        if len(workflows) != 1:
            fail(address, "deployment needs exactly one deployment_workflow input")
        if not any(s.startswith(("environment:", "environment_connection:")) for s in sources):
            fail(address, "deployment needs a named environment connection input within the proposed policy")
        pins = [s for s in sources if s.startswith(("deployment_source_revision:", "deployment_definition_revision:", "deployment_branch:"))]
        if binding is None:
            for prefix in ("deployment_source_revision:", "deployment_definition_revision:", "deployment_branch:"):
                if sum(s.startswith(prefix) for s in pins) != 1:
                    fail(address, f"deployment needs a release binding or exactly one {prefix} input; bind future builds to producer nodes")
            continue
        if pins:
            fail(address, "release binding cannot be mixed with literal deployment pins")
        for key in ("repository", "target", "component", "default_branch"):
            if not isinstance(binding.get(key), str) or not binding[key].strip():
                fail(address, f"release binding is missing {key}")
        if binding.get("repository") != node.get("repository_identity"):
            fail(address, "release repository must match the node repository")
        if binding.get("workflows") != workflows:
            fail(address, "release workflows must match the single deployment_workflow input")
        if evidence != [f"runtime_verified:{binding.get('component')}"]:
            fail(address, "release component must match runtime_verified evidence")
        predecessors = binding.get("predecessors", [])
        if not predecessors:
            fail(address, "release binding needs predecessor receipt producers")
        receipts = {}
        for predecessor in predecessors:
            producer = predecessor.get("address")
            receipt = predecessor.get("receipt_kind")
            if producer in receipts:
                fail(address, f"duplicate release predecessor {producer}")
            receipts[producer] = receipt
            if f"node:{producer}" not in sources:
                fail(address, f"release predecessor {producer} needs a named node: input")
            upstream = nodes.get(producer, {})
            upstream_operates = (upstream.get("executor") or {}).get("role") == "operate"
            if receipt == "verified_merge":
                runtime_producer = any(e.startswith("runtime_verified:") for e in upstream.get("evidence_expectations", []))
                if upstream.get("kind") != "story" or runtime_producer or upstream.get("repository_identity") != binding.get("repository"):
                    fail(address, f"release predecessor {producer} must produce a verified merge in the release repository")
            elif receipt == "verified_operations_release":
                if not upstream_operates or not upstream.get("operational_release_binding"):
                    fail(address, f"release predecessor {producer} must produce a verified operations release")
            else:
                fail(address, f"release predecessor {producer} needs a supported receipt_kind")
        builds = binding.get("build_prerequisites", [])
        if not builds or any(receipts.get(producer) != "verified_merge" for producer in builds):
            fail(address, "build_prerequisites must name verified_merge release predecessors")
        if binding.get("definition_predecessor") is not None and binding["definition_predecessor"] not in receipts:
            fail(address, "definition_predecessor must name a release predecessor")

    # node: inputs are dependency edges in the engine, including future outputs.
    remaining = {address: set(dependencies) for address, dependencies in parents.items()}
    while remaining:
        ready = {address for address, dependencies in remaining.items() if not dependencies}
        if not ready:
            for address in sorted(remaining):
                fail(address, "prerequisite dependency cycle (or dependency on a cycle); move its producer upstream")
            break
        remaining = {address: dependencies - ready for address, dependencies in remaining.items() if address not in ready}
    if errors:
        raise ValueError("prerequisites incomplete:\n" + "\n".join(errors))


def check(document: dict, preview: dict | None = None) -> None:
    if not document.get("product_id"):
        raise ValueError("product_id is required for a new Product-bound proposal")
    policy = document.get("proposed_execution_policy")
    if not isinstance(policy, dict):
        raise ValueError("proposed_execution_policy is required; unbounded previews must not be emitted")
    eval_addresses = {node["address"] for node in document["nodes"] if node["kind"] == "eval"}
    if policy.get("evaluation_acceptance") != dict.fromkeys(eval_addresses, "human"):
        raise ValueError("evaluation_acceptance must explicitly map every eval address to human")
    if preview is not None and (
        preview.get("execution_is_unbounded") is not False
        or preview.get("proposed_execution_policy") is None
        or preview.get("would_register") is not True
    ):
        raise ValueError("preview is unbounded or would not register; do not emit the proposal")
    for node in document["nodes"]:
        if node["kind"] != "story":
            continue
        connection = node.get("repository_connection")
        github = (isinstance(connection, dict) and connection.get("provider") == "github"
                  and type(connection.get("installation_id")) is int and connection["installation_id"] > 0)
        gitlab = (isinstance(connection, dict) and connection.get("provider") == "gitlab"
                  and isinstance(connection.get("instance"), str) and connection["instance"].startswith("https://")
                  and type(connection.get("project_id")) is int and connection["project_id"] == node.get("provider_repository_id")
                  and "installation_id" not in connection and bool(document.get("project_id")))
        if (
            node.get("repository_identity") not in policy.get("repository_ids", [])
            or type(node.get("provider_repository_id")) is not int
            or node["provider_repository_id"] <= 0
            or not (github or gitlab)
        ):
            raise ValueError(f"story {node['address']} is missing verified repository binding")

    check_prerequisites(document)


if __name__ == "__main__":
    try:
        if len(sys.argv) not in (2, 4) or len(sys.argv) == 4 and sys.argv[2] != "--preview":
            raise ValueError("usage: check_proposal.py proposal.json [--preview preview.json]")
        document = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
        preview = json.loads(Path(sys.argv[3]).read_text(encoding="utf-8")) if len(sys.argv) == 4 else None
        check(document, preview)
    except (ValueError, KeyError, IndexError, OSError) as exc:
        print(f"proposal authoring check failed: {exc}", file=sys.stderr)
        sys.exit(1)
