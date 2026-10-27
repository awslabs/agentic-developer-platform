"""Audit this authored flow against canonical stories and the source revision."""

import json
import re
import subprocess
import sys
from collections import defaultdict
from pathlib import Path
from urllib.parse import unquote, urlsplit


def main():
    folder = Path(__file__).resolve().parent
    root = folder.parents[3]
    design = root / "docs/integrations/devlake-connector-service"
    plan = json.loads((folder / "proposal.authored.json").read_text())
    stories = json.loads((design / "story-contracts.json").read_text())["stories"]
    mapping = json.loads((folder / "story-mapping.json").read_text())
    acceptance = json.loads((folder / "acceptance-mapping.json").read_text())
    subprocess.run(
        [sys.executable, str(root / ".github/scripts/validate_loop_proposal.py"),
         "--authored", str(folder / "proposal.authored.json")], check=True, cwd=root,
    )
    nodes = {n["address"]: n for n in plan["nodes"]}
    parents = defaultdict(set)
    for edge in plan["edges"]:
        parents[edge["to_address"]].add(edge["from_address"])

    def upstream(a, b):
        pending, seen = list(parents[b]), set()
        while pending:
            item = pending.pop()
            if item == a:
                return True
            if item not in seen:
                seen.add(item)
                pending.extend(parents[item])
        return False

    assert "execution_policy" not in plan
    assert plan["org_id"] == ""
    assert plan["proposed_execution_policy"]["environment_connection_ids"] == []
    assert not any(n["address"].endswith("/accept") for n in nodes.values())
    waves = {"/".join(n["address"].split("/")[:3]) for n in nodes.values()}
    for wave in waves:
        members = [n for n in nodes.values() if n["address"].startswith(wave + "/")]
        evaluators = [n for n in members if n["kind"] == "eval"]
        assert len(evaluators) == 1, wave
        evaluator = evaluators[0]
        assert evaluator.get("issue_ref", "").isdigit(), "Missing real evaluation issue"
        assert evaluator["evaluation"]["acceptance_mode"] == "human"
        for node in members:
            if node["kind"] == "story":
                assert node["address"] in parents[evaluator["address"]], node["address"]

    assert {m["alias"] for m in mapping} == {s["alias"] for s in stories}
    mapped = {m["issue"]: m for m in mapping}
    expected = {(s["alias"], a, c) for s in stories for a, c in zip(s["acceptance_ids"], s["scenario_ids"])}
    actual = {(a["story"], a["acceptance_id"], a["scenario_id"]) for a in acceptance["criteria"]}
    assert len(acceptance["criteria"]) == len(actual) == 44
    assert expected == actual
    assert {e["id"] for e in acceptance["epic_criteria"]} == {f"EC-{i:02}" for i in range(1, 11)}
    for item in acceptance["criteria"]:
        assert item["status"] == "not-run"
        evaluator = nodes[item["acceptance_node"]]
        assert item["criterion_id"] in evaluator["criteria"]
        source = next(s for s in stories if s["alias"] == item["story"])
        text = (design / source["design"]).read_text()
        assert f"| {item['scenario_id']} | {item['acceptance_id']} |" in text
        assert item["scenario_reference"] in text
    for story in stories:
        item = mapped[story["issue"]]
        assert item["native_blocked_by"] == story["dependencies"]
        node = nodes[item["build_node"]]
        assert int(node["issue_ref"]) == story["issue"]
        assert node["delivery_mode"] == "code_only"
        assert upstream(node["address"], item["acceptance_node"])
        assert node["file_groups"]
        for dep in story["dependencies"]:
            if dep in mapped:
                assert upstream(mapped[dep]["build_node"], node["address"])
            else:
                assert any(i["source"] == f"repository:aws-e/adp#{dep}" for i in node["required_inputs"])

    # Existence means at the immutable authoring revision, not after future work.
    revision = plan["spec_revision"]
    existing = set(subprocess.check_output(
        ["git", "ls-tree", "-r", "--name-only", revision], cwd=root, text=True
    ).splitlines())
    creators, writers = {}, defaultdict(set)
    after_edits = []
    counts = defaultdict(int)
    for node in nodes.values():
        for group in node.get("file_groups", []):
            for path in group.get("create", []):
                assert path not in existing, ("create exists", path)
                assert path not in creators, ("duplicate creator", path)
                creators[path] = node["address"]
                writers[path].add(node["address"])
                counts["create"] += 1
            for path in group.get("modify", []):
                assert path in existing, ("modify absent", path)
                writers[path].add(node["address"])
                counts["modify"] += 1
            for edit in group.get("modify_after", []):
                after_edits.append((node["address"], edit))
                writers[edit["path"]].add(node["address"])
                counts["modify_after"] += 1
    for address, edit in after_edits:
        assert creators[edit["path"]] == edit["created_by"]
        assert upstream(edit["created_by"], address)
    for path, addresses in writers.items():
        for a in addresses:
            for b in addresses:
                assert a == b or upstream(a, b) or upstream(b, a), ("unordered writers", path, a, b)
    identities = defaultdict(list)
    for n in nodes.values():
        if n["kind"] == "story":
            identities[n["issue_ref"]].append(n["address"])
    for addresses in identities.values():
        for a in addresses:
            for b in addresses:
                assert a == b or upstream(a, b) or upstream(b, a), ("duplicate work", a, b)
    for path in folder.glob("issues/*.md"):
        body = path.read_text()
        assert len(body.encode()) <= 8192, path
        assert "## Defect protocol" in body
        assert "## Evaluation report" in body
    for path in folder.rglob("*.md"):
        for link in re.findall(r"\[[^\]\n]+\]\(([^\s)]+)\)", path.read_text()):
            parsed = urlsplit(link)
            if not parsed.scheme:
                target = path.parent / unquote(parsed.path) if parsed.path else path
                assert target.is_file(), (path.name, "missing local link", link)
    stages = json.loads((folder / "delivery-stages.json").read_text())
    assert stages["planned_campaigns"] == 1 and stages["per_story_deployments"] == 0
    assert stages["failure_finalization"]["outside_success_dag"] is True
    print(json.dumps({"nodes": len(nodes), "edges": len(plan["edges"]), "waves": len(waves),
                      "feature_stories": len(stories), "ac_scenario_pairs": len(actual),
                      "epic_criteria": 10, "planned_unique_files": len(writers),
                      "file_operations": dict(counts), "unordered_writers": 0,
                      "planned_release_campaigns": 1, "per_story_deployments": 0}, indent=2))


if __name__ == "__main__":
    main()
