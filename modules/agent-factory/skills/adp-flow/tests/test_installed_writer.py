"""Exercise the shipped skill after the real client sync, without contacting ADP."""

import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tarfile
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parents[5]
SOURCE = ROOT / "modules/agent-factory/skills"
CLI = ROOT / "modules/gateway/cli"
SPEC = importlib.util.spec_from_file_location("adp_skills", CLI / "adp_skills.py")
INSTALLER = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(INSTALLER)


@pytest.mark.parametrize("client,client_directory", [("codex", ".codex"), ("claude-code", ".claude")])
@pytest.mark.parametrize("layout", ["default", "adp_home", "prefix_bin", "beside_cli", "refreshed"])
@pytest.mark.parametrize("provider", ["github", "gitlab"])
def test_installed_writer_resolves_bundle_policy(tmp_path, client, client_directory, layout, provider):
    home = tmp_path / "home"
    private_root = home / ".adp" if layout != "adp_home" else tmp_path / "private"
    bundle = private_root / "skills"
    bin_dir = tmp_path / "bin"
    if layout in {"prefix_bin", "beside_cli"}:
        bin_dir = tmp_path / "prefix" / "bin" if layout == "prefix_bin" else tmp_path / "prefix"
        bundle = tmp_path / "prefix" / "skills"
    bin_dir.mkdir(parents=True)
    if layout in {"prefix_bin", "beside_cli"}:
        shutil.copyfile(CLI / "adp", bin_dir / "adp")
        (bin_dir / "adp").chmod(0o755)
    output = tmp_path / "archive"
    subprocess.run(["bash", str(ROOT / "modules/gateway/scripts/build-skills-archive.sh"),
                    "--build", str(SOURCE), str(output), str(CLI / "adp")], check=True)
    with tarfile.open(output / "adp-skills.tar.gz", "r:gz") as archive:
        for member in archive:
            relative = Path(member.name)
            if relative.parts[0] == "skills":
                relative = Path(*relative.parts[1:])
            target = bundle / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(archive.extractfile(member).read())
    if layout == "refreshed":
        # A stale pinned CLI remains first on PATH; provenance must select the
        # verified cache's matching policy/templates instead of that bundle.
        import hashlib
        body = (output / "adp-skills.tar.gz").read_bytes()
        cache = home / ".adp/skills-cache/fixture-gateway"
        cache.mkdir(parents=True)
        bundle = INSTALLER.cached_bundle(cache, body, hashlib.sha256(body).hexdigest())
        shutil.copyfile(CLI / "adp", bin_dir / "adp")
        (bin_dir / "adp").chmod(0o755)
        stale = bin_dir / "skills/_shared"
        stale.mkdir(parents=True)
        (stale.parent / "MANIFEST.json").write_text('{"version":"old"}')
        (stale / "policy.default.json").write_text("invalid stale policy")
    INSTALLER.sync(client, bundle, home, refreshed=layout == "refreshed")
    installed = home / client_directory / "skills"
    assert not (installed / "_shared").exists()
    directory = tmp_path / "plan"
    shutil.copytree(SOURCE / "adp-flow/tests/fixtures/recorded-interview", directory)
    if provider == "gitlab":
        facts = json.loads((directory / "facts.json").read_text())
        facts["project_id"] = "example-adp-project"
        for binding in facts["repositories"].values():
            binding.pop("installation_id")
            binding["repository_connection"] = {"provider": "gitlab", "instance": "https://gitlab.example.com/gitlab",
                                                "project_id": binding["provider_repository_id"]}
        ledger = json.loads((directory / "story-mapping.json").read_text())
        ledger["context"] = {key: facts[key] for key in ("org_id", "product_id", "project_id", "home_repository", "repositories")}
        for issue in ledger["issues"].values():
            issue["repository_connection"] = facts["repositories"][issue["repository"]]["repository_connection"]
            issue["url"] = f"https://gitlab.example.com/gitlab/{issue['repository']}/-/issues/{issue['number']}"
        (directory / "facts.json").write_text(json.dumps(facts))
        (directory / "story-mapping.json").write_text(json.dumps(ledger))
    environment = {**os.environ, "HOME": str(home), "ADP_HOME": str(private_root), "PATH": str(bin_dir)}
    if layout == "default":
        environment.pop("ADP_HOME")
    writer = installed / "adp-flow/scripts/plan_writer.py"
    result = subprocess.run([sys.executable, str(writer), str(directory), str(directory / "facts.json")],
                            env=environment, capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    document = json.loads((directory / "proposal.authored.json").read_text())
    assert len(document["wave_metadata"]) == 3
    assert document["proposed_execution_policy"]["limits"]["max_spend_usd"] == "600"
    assert all(node["repository_connection"]["provider"] == provider for node in document["nodes"] if node["kind"] == "story")
    if provider == "gitlab":
        assert document["project_id"] == "example-adp-project"
        assert document["origin_ref"]["provider"] == "gitlab"
    assert (installed / "adp-flow/scripts/publish.py").is_file()
    assert (installed / "adp-flow/scripts/gitlab_repositories.py").is_file()
    resolved = subprocess.run([sys.executable, str(writer), "--shared-dir"],
                              env=environment, capture_output=True, text=True, check=True)
    assert Path(resolved.stdout.strip()) == bundle / "_shared"

    # The actual installed writer must carry contracts and run its matching checker.
    intent_path = directory / "intent.md"
    intent = json.loads(intent_path.read_text().split("```json\n", 1)[1].split("```", 1)[0])
    if provider == "github":
        intent["policy"] = {"allowed_actions": ["develop", "review", "repair", "merge", "operate"],
                            "environment_connection_ids": ["example-connection"]}
        intent["waves"][-1].update(actions=["operate"], readiness_gate={"title": "Owner confirms readiness"})
        intent["node_contracts"] = {"story-three": {
            "executor": {"schema_version": 1, "kind": "agent", "role": "operate", "persona": "operations"},
            "required_inputs": [{"name": "build", "source": "node:story-two"},
                                {"name": "environment", "source": "environment_connection:example-connection"},
                                {"name": "workflow", "source": "deployment_workflow:deploy.yml"}],
            "evidence_expectations": ["runtime_verified:component"],
            "operational_release_binding": {
                "repository": "example/component", "target": "example-target", "component": "component",
                "default_branch": "main", "workflows": ["deploy.yml"],
                "predecessors": [{"address": "story-two", "receipt_kind": "verified_merge"}],
                "build_prerequisites": ["story-two"],
            },
        }}
        facts = json.loads((directory / "facts.json").read_text())
        facts["project_id"] = "example-project"
        facts["repositories"]["example/component"]["default_branch"] = "main"
        facts["product_profile"] = {
            "product_id": facts["product_id"], "revision": 1,
            "resources": [{"id": "example-resource", "bindings": [{"project_id": "example-project", "status": "healthy"}]}],
            "environments": [{"id": "development", "name": "Development", "environment_class": "development",
                              "resource_id": "example-resource", "deployment_target": "example-target"}],
        }
        facts["deployment_manifests"] = {"example/component": {"schema_version": 1, "entries": [
            {"entry_id": "example-target", "status": "enabled", "connection_id": "example-connection",
             "component_selectors": ["component"], "workflow": {"path": ".github/workflows/deploy.yml"}},
        ]}}
        (directory / "facts.json").write_text(json.dumps(facts))
        contract = intent["node_contracts"]["story-three"]
        contract["required_inputs"] = contract["required_inputs"][:1]
        for field in ("target", "workflows", "default_branch"):
            contract["operational_release_binding"].pop(field)
        intent_path.write_text("```json\n" + json.dumps(intent) + "\n```\n")
        result = subprocess.run([sys.executable, str(writer), str(directory), str(directory / "facts.json")],
                                env=environment, capture_output=True, text=True)
        assert result.returncode == 0, result.stderr
        document = json.loads((directory / "proposal.authored.json").read_text())
        release = next(node for node in document["nodes"] if node["address"].endswith("/story-three"))
        assert release["executor"]["role"] == "operate"
        assert release["operational_release_binding"]["target"] == "example-target"
        assert "Product profile revision 1" in (directory / "README.md").read_text()
        assert release["operational_release_binding"]["build_prerequisites"][0].endswith("/w2/story-two")
        assert (bundle / "_shared/prerequisites.md").is_file()
    intent.setdefault("node_contracts", {})["story-one"] = {
        "required_inputs": [{"name": "unavailable", "source": "environment_connection:outside-policy"}],
    }
    intent_path.write_text("```json\n" + json.dumps(intent) + "\n```\n")
    before = (directory / "proposal.authored.json").read_bytes()
    result = subprocess.run([sys.executable, str(writer), str(directory), str(directory / "facts.json")],
                            env=environment, capture_output=True, text=True)
    assert result.returncode == 1
    assert "outside the proposed policy" in result.stderr
    assert (directory / "proposal.authored.json").read_bytes() == before
