"""Validate the design-only backlog, links and inert graph without live access."""

import hashlib
import json
import re
from pathlib import Path
from urllib.parse import unquote


ROOT = Path(__file__).resolve().parents[3]
PLAN = ROOT / "docs/delivery-flow/plans/adp-8149"
REVIEW = Path(__file__).resolve().parent
SECTIONS = [
    "The problem in plain terms",
    "Description",
    "Impact analysis",
    "Design",
    "Deployment",
    "Validation",
]


def load(path):
    return json.loads(path.read_text())


def main():
    backlog = load(PLAN / "backlog.json")
    mapping = load(PLAN / "story-mapping.json")
    entries = {entry["alias"]: entry for entry in backlog["issues"]}
    manifest = load(PLAN / "cases.refinement.proposed.json")["cases"]
    original_cases = load(
        ROOT / "modules/agent-context/eval/product_context/cases.json"
    )["cases"]
    assert {case["id"] for case in original_cases} <= {case["id"] for case in manifest}
    assert len({case["id"] for case in manifest}) == len(manifest) == 58
    for alias, entry in entries.items():
        body = (PLAN / entry["body_file"]).read_text()
        assert body == entry["body"], alias
        assert len(body.encode()) <= 8192, alias
        assert re.findall(r"^## (.+)$", body, re.M) == SECTIONS, alias
        assert "@agent-" not in body, alias
        if entry["kind"] == "story":
            assert (
                entry["size"] in {"Small", "Medium"}
                and "Reviewed / Approved Design" in body
            ), alias
            criteria = set(re.findall(r"^\| (AC-\d+) \|", body, re.M))
            assert criteria, alias
            for case in [case for case in manifest if case["story"] == alias]:
                assert (
                    case["ac"] in criteria and case["selector"].split("/")[-1] in body
                ), (alias, case["id"])
        digest = mapping["issues"][alias].get("body_sha256")
        assert digest == hashlib.sha256(body.encode()).hexdigest(), (
            alias,
            "issue readback hash",
        )
    groups = load(PLAN / "file-groups.json")
    for alias, file_groups in groups.items():
        assert file_groups == entries[alias]["file_groups"], alias
        for group in file_groups:
            for path in group.get("modify", []):
                assert (ROOT / path).is_file(), (
                    alias,
                    "missing existing modify path",
                    path,
                )
            for dependent in group.get("modify_after", []):
                producer = dependent["created_by"]
                produced = [
                    path
                    for group in groups[producer]
                    for path in group.get("create", []) + group.get("modify", [])
                ]
                assert dependent["path"] in produced, (alias, dependent)
    criteria = load(PLAN / "criterion-mapping.json")
    assert set(criteria) == {f"EC-{number:02}" for number in range(1, 9)}
    by_number = {
        str(mapping["issues"][alias]["number"]): entry
        for alias, entry in entries.items()
    }
    for links in criteria.values():
        for link in links:
            number, criterion = re.search(r"/issues/(\d+)#(AC-\d+)", link).groups()
            assert f"| {criterion} |" in by_number[number]["body"], link
    proposal = load(PLAN / "proposal.refinement.review.json")
    original = load(PLAN / "proposal.review.json")
    refinement = load(PLAN / "flow-refinement.json")
    assert (
        refinement["proposed_public_proposal_sha256"]
        == hashlib.sha256(
            (PLAN / "proposal.refinement.review.json").read_bytes()
        ).hexdigest()
    )
    assert proposal["spec_revision"] == refinement["requirements_revision"]
    assert (
        proposal["proposed_execution_policy"] == original["proposed_execution_policy"]
    )
    nodes = {node["address"]: node for node in proposal["nodes"]}
    edges = [(edge["from_address"], edge["to_address"]) for edge in proposal["edges"]]
    assert len(nodes) == 19 and len(edges) == len(set(edges)) == 53
    assert all(
        source in nodes and destination in nodes for source, destination in edges
    )
    remaining = set(nodes)
    while remaining:
        ready = {
            node
            for node in remaining
            if not any(
                destination == node and source in remaining
                for source, destination in edges
            )
        }
        assert ready, "cycle"
        remaining -= ready
    for node in nodes.values():
        if node["kind"] != "eval":
            continue
        wave = node["address"].split("/")[-2]
        expected = {case["id"] for case in manifest if case["wave"] <= wave}
        for workflow in node["evaluation"]["workflows"]:
            assert workflow["source"]["predecessor"] in nodes
            for artifact in workflow["artifacts"]:
                for predicate in artifact["predicates"]:
                    if predicate["pointer"] == "/runs/0/results":
                        assert set(predicate["expected"]) == expected
                    if predicate["pointer"] == "/runs/0/counts":
                        assert predicate["expected"]["required"] == len(expected)
    checked_links = 0
    documents = [
        *REVIEW.glob("*.md"),
        PLAN / "README.md",
        PLAN / "design-boundaries.md",
        PLAN / "test-strategy.md",
        PLAN / "evaluation-binding.md",
    ]
    for document in documents:
        text = document.read_text()
        for target in re.findall(r"\]\(([^)]+)\)", text):
            if target.startswith(("http://", "https://", "mailto:")):
                continue
            name, _, fragment = target.partition("#")
            path = (document.parent / unquote(name)).resolve() if name else document
            assert path.exists(), (document.relative_to(ROOT), target)
            if fragment.startswith("L") and fragment[1:].isdigit():
                assert int(fragment[1:]) <= len(path.read_text().splitlines()), target
            elif fragment and path.suffix == ".md":
                headings = re.findall(r"^#+ (.+)$", path.read_text(), re.M)
                anchors = {
                    re.sub(r"[^\w\- ]", "", heading.lower()).replace(" ", "-")
                    for heading in headings
                }
                assert fragment in anchors, (path, fragment)
            checked_links += 1
    print(
        json.dumps(
            {
                "issue_bodies": len(entries),
                "core_stories": len(groups),
                "cases": len(manifest),
                "nodes": len(nodes),
                "edges": len(edges),
                "local_links": checked_links,
                "result": "passed",
            }
        )
    )


if __name__ == "__main__":
    main()
