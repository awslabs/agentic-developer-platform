"""Module packaging checks for explicit Superplane asset staging.

The core agent image stages only core assets. These tests opt in to the
Superplane source tree to verify its personas, skills, and collision safety
without requiring cloud credentials. Docker stager checks additionally exercise
the real build when a Docker-compatible builder is available.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from unittest.mock import Mock

import pytest

# tests/acceptance/[0] tests/[1] superplane/[2] domain-apps/[3] modules/[4] root/[5]
_REPO_ROOT = Path(__file__).resolve().parents[5]

_WORKER_IMAGE_DIR = _REPO_ROOT / "modules" / "agent-factory" / "agent-worker-image"
_STAGE_SCRIPT = _WORKER_IMAGE_DIR / "stage-personas.sh"
_DOCKERFILE = _WORKER_IMAGE_DIR / "Dockerfile"
_WORKER_IMAGE_WORKFLOW = _REPO_ROOT / ".github" / "workflows" / "agent-worker-image.yml"

_SUPERPLANE_AGENT = _REPO_ROOT / "modules" / "domain-apps" / "superplane" / "agent"
_CORE_PERSONAS = _REPO_ROOT / "modules" / "agent-factory" / "rules" / "personas"
_CORE_SKILLS = _REPO_ROOT / "modules" / "agent-factory" / "skills"
_DOMAIN_APPS = _REPO_ROOT / "modules" / "domain-apps"

# The assets this unit ships. Named explicitly rather than globbed from the source
# directory: a glob would make this test tautological — it would assert that whatever
# happens to be in the source tree is in the explicit module stage, and would pass unchanged if a
# persona were deleted.
_EXPECTED_PERSONAS = ("superplane-operator", "superplane-researcher")
_EXPECTED_SKILLS = ("superplane", "skypilot")


@pytest.fixture(scope="module")
def staged_tree(tmp_path_factory) -> Path:
    """Run the real staging script over the real source tree.

    Explicitly stage this module alongside the core inputs. The core image does
    not copy this module. Scoped so the staging script runs once.
    """
    if shutil.which("bash") is None:  # pragma: no cover - bash is present in CI
        pytest.skip("bash unavailable")

    source = tmp_path_factory.mktemp("source")
    stage = tmp_path_factory.mktemp("stage")

    shutil.copytree(_CORE_PERSONAS, source / "agent-factory" / "personas")
    shutil.copytree(_CORE_SKILLS, source / "agent-factory" / "skills")
    shutil.copytree(_SUPERPLANE_AGENT, source / "domain-apps" / "superplane" / "agent")

    result = subprocess.run(
        ["bash", str(_STAGE_SCRIPT), str(source), str(stage)],
        capture_output=True,
        text=True,
        timeout=120,
        # Handled explicitly below so the failure message carries the script's
        # stdout/stderr — a bare CalledProcessError would hide why staging failed.
        check=False,
    )
    assert result.returncode == 0, (
        f"stage-personas.sh failed:\nstdout:\n{result.stdout}\nstderr:\n{result.stderr}"
    )
    return stage


def test_staging_produced_a_populated_tree(staged_tree: Path) -> None:
    """Guard against a vacuous pass.

    Every assertion below is about presence. If staging silently produced nothing,
    they would all fail loudly — but the *override* tests would pass trivially, so
    the tree's sanity is asserted first.
    """
    personas = list((staged_tree / "personas").glob("*.md"))
    skills = [d for d in (staged_tree / "skills").iterdir() if d.is_dir()]
    assert len(personas) >= 10, f"only {len(personas)} personas staged"
    assert len(skills) >= 2, f"only {len(skills)} skills staged"


@pytest.mark.parametrize("persona", _EXPECTED_PERSONAS)
def test_superplane_persona_is_staged_when_selected(
    staged_tree: Path, persona: str
) -> None:
    """The selected module persona reaches the flat staging namespace."""
    staged = staged_tree / "personas" / f"{persona}.md"
    assert staged.is_file(), (
        f"{persona}.md did not reach the staged persona tree. `stage-personas.sh` "
        f"globs `<domain>/agent/personas/*.md` — a file in a subdirectory is "
        f"silently dropped."
    )
    # Non-empty and the expected persona, not a stray file of the same name.
    text = staged.read_text(encoding="utf-8")
    assert f"@agent-{persona}" in text, (
        f"{persona}.md is staged but does not identify itself as @agent-{persona}"
    )


@pytest.mark.parametrize("skill", _EXPECTED_SKILLS)
def test_superplane_skill_is_staged_when_selected(
    staged_tree: Path, skill: str
) -> None:
    """The selected module skill reaches staging with its SKILL.md."""
    staged = staged_tree / "skills" / skill
    assert staged.is_dir(), f"skill {skill!r} did not reach the staged skill tree"
    skill_md = staged / "SKILL.md"
    assert skill_md.is_file(), f"{skill}/SKILL.md missing from the staged tree"
    body = skill_md.read_text(encoding="utf-8")
    assert body.startswith("---"), f"{skill}/SKILL.md has no YAML frontmatter"
    assert f"name: {skill}" in body, (
        f"{skill}/SKILL.md frontmatter name does not match its directory name — "
        f"the loader keys on the frontmatter, so they must agree"
    )


def test_staged_grouped_serving_helper_is_standalone(
    staged_tree: Path, tmp_path: Path
) -> None:
    result = subprocess.run(
        [
            sys.executable,
            "-I",
            str(staged_tree / "skills/skypilot/scripts/grouped_serving.py"),
            "--help",
        ],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=True,
    )
    assert "apply,status,cleanup" in result.stdout
    assert "--receipt-file" in result.stdout
    assert (staged_tree / "skills/skypilot/references/flexible-serving.md").is_file()


def test_staged_node_preparation_uses_broker_environment_without_source_imports(
    staged_tree: Path, tmp_path: Path
) -> None:
    target = {
        "cluster_arn": "arn:aws:eks:eu-west-1:123456789012:cluster/example",
        "region": "eu-west-1",
        "role_arn": "arn:aws:iam::123456789012:role/registered",
        "endpoint": "https://cluster.example.test",
    }
    receipt = tmp_path / "execution.json"
    receipt.write_text(
        json.dumps(
            {
                "deployment_id": "deployment",
                "operation_id": "operation",
                "cluster_name": "capacity",
                "target": target,
                "nodes": [],
            }
        )
    )
    caller = {
        "Account": "123456789012",
        "Arn": "arn:aws:sts::123456789012:assumed-role/registered/session",
    }
    config = {
        "clusters": [{"cluster": {"server": target["endpoint"]}}],
        "users": [
            {
                "user": {
                    "exec": {
                        "command": "aws",
                        "args": [
                            "--region",
                            "eu-west-1",
                            "eks",
                            "get-token",
                            "--cluster-name",
                            "example",
                            "--output",
                            "json",
                        ],
                    }
                }
            }
        ],
    }
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    calls = tmp_path / "calls.jsonl"
    for name, payload in (("aws", caller), ("kubectl", config)):
        executable = fake_bin / name
        executable.write_text(
            f"#!{sys.executable}\nimport json, sys\n"
            f"with open({str(calls)!r}, 'a') as f: "
            f"f.write(json.dumps([{name!r}, *sys.argv[1:]]) + '\\n')\n"
            f"payload = {payload!r}\n"
            "if '--raw' in sys.argv: payload = {'items': []}\n"
            "print(json.dumps(payload))\n"
        )
        executable.chmod(0o700)
    result = subprocess.run(
        [
            sys.executable,
            "-I",
            str(staged_tree / "skills/skypilot/scripts/prepare_nodes.py"),
            "prepare",
            "--execution-file",
            str(receipt),
            "--context",
            target["cluster_arn"],
            "--apply",
        ],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=False,
        env={**os.environ, "PATH": str(fake_bin)},
    )
    assert result.returncode == 0, result.stderr
    report = json.loads(result.stdout)
    assert report["awaiting_node_receipts"] == ["operation"]
    assert report["nodes"] == []
    assert report["execution_observation_required"] is True
    observed = [json.loads(line) for line in calls.read_text().splitlines()]
    assert observed[0] == ["aws", "sts", "get-caller-identity", "--output", "json"]
    assert observed[-1][-3:] == ["get", "--raw", "/api/v1/nodes?limit=1"]
    assert all(
        call[1:3] == ["--context", target["cluster_arn"]]
        for call in observed
        if call[0] == "kubectl"
    )


def test_staged_skypilot_task_builder_runs_without_source_tree_imports(
    staged_tree: Path, tmp_path: Path
) -> None:
    result = subprocess.run(
        [
            sys.executable,
            "-I",
            str(staged_tree / "skills/skypilot/scripts/capacity_task.py"),
            "--name",
            "issue-123",
            "--gpu",
            "H100:1",
            "--nodes",
            "1",
            "--disk-gb",
            "100",
            "--hold-seconds",
            "600",
        ],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=True,
    )
    request = json.loads(result.stdout)
    assert request["resources"]["accelerators"] == {"H100": 1}
    assert "instance_type" not in request["resources"]
    assert "cloud" not in request["resources"]
    assert (staged_tree / "skills/skypilot/references/eks-hybrid.md").is_file()


def test_staged_superplane_persona_content_is_the_domain_pack_version(
    staged_tree: Path,
) -> None:
    """The staged bytes are the domain pack's file, not something else's.

    Byte-comparison rather than a substring check: this is what catches a same-named
    file from another source root winning the flat copy.
    """
    for persona in _EXPECTED_PERSONAS:
        source = _SUPERPLANE_AGENT / "personas" / f"{persona}.md"
        staged = staged_tree / "personas" / f"{persona}.md"
        assert staged.read_bytes() == source.read_bytes(), (
            f"staged {persona}.md differs from "
            f"modules/domain-apps/superplane/agent/personas/{persona}.md — another "
            f"source root overwrote it during staging"
        )


def test_no_core_persona_was_replaced_by_the_superplane_pack(staged_tree: Path) -> None:
    """Adding this pack must not have displaced any core persona.

    The concrete hazard: domain personas are copied flat and last, so a domain
    `developer.md` would overwrite ADP's core `developer` persona in the image with
    no error and no log line — changing the behaviour of every agent run on the
    platform. Asserted against the built tree, byte for byte, because that is where
    the overwrite would happen; the source-tree filename collision test in
    webhook-ingress catches the same hazard earlier.
    """
    for core in sorted(_CORE_PERSONAS.glob("*.md")):
        staged = staged_tree / "personas" / core.name
        assert staged.is_file(), (
            f"core persona {core.name} vanished from the staged tree"
        )
        assert staged.read_bytes() == core.read_bytes(), (
            f"core persona {core.name} was overwritten during staging by a "
            f"same-named domain persona. Namespace the domain filename."
        )


def test_no_core_skill_was_replaced_by_the_superplane_pack(staged_tree: Path) -> None:
    """Same override hazard, for skills.

    `stage-personas.sh` `rm -rf`s the target before copying a domain skill, so a
    name collision does not merge — it replaces the core skill wholesale.
    """
    for core in sorted(d for d in _CORE_SKILLS.iterdir() if d.is_dir()):
        staged = staged_tree / "skills" / core.name
        assert staged.is_dir(), f"core skill {core.name} vanished from the staged tree"
        core_md = core / "SKILL.md"
        if core_md.is_file():
            assert (staged / "SKILL.md").read_bytes() == core_md.read_bytes(), (
                f"core skill {core.name} was replaced during staging by a "
                f"same-named domain skill"
            )


def test_superplane_skill_does_not_collide_with_another_domain_pack() -> None:
    """No two domain packs may ship the same skill directory name.

    Whichever domain sorts later wins the `rm -rf` + copy, so the effective skill
    would depend on directory iteration order.
    """
    owners: dict[str, list[str]] = {}
    for domain in sorted(d for d in _DOMAIN_APPS.iterdir() if d.is_dir()):
        skills_dir = domain / "agent" / "skills"
        if not skills_dir.is_dir():
            continue
        for skill in sorted(d for d in skills_dir.iterdir() if d.is_dir()):
            owners.setdefault(skill.name, []).append(domain.name)
    collisions = {name: doms for name, doms in owners.items() if len(doms) > 1}
    assert not collisions, f"domain packs ship colliding skill names: {collisions}"


# ---------------------------------------------------------------------------
# Core image boundaries and explicit module staging.
# ---------------------------------------------------------------------------


def test_dockerfile_copies_the_staged_tree_into_the_image() -> None:
    """Core staging still reaches the runtime image's persona and skill paths."""
    dockerfile = _DOCKERFILE.read_text(encoding="utf-8")
    for source, dest in (
        ("/stage/personas/", "/app/personas/"),
        ("/stage/skills/", "/app/skills/"),
    ):
        pattern = re.compile(
            rf"^COPY\s+--from=stager\b[^\n]*{re.escape(source)}\s+{re.escape(dest)}",
            re.MULTILINE,
        )
        assert pattern.search(dockerfile), (
            f"Dockerfile has no `COPY --from=stager ... {source} {dest}` line — the "
            f"staged assets would not reach the image, and every other assertion in "
            f"this module would still pass."
        )


def test_core_image_stager_does_not_consume_domain_apps() -> None:
    dockerfile = _DOCKERFILE.read_text(encoding="utf-8")
    assert not re.search(r"^COPY\s+modules/domain-apps/", dockerfile, re.MULTILINE)
    assert re.search(
        r'^RUN\s+REQUIRED_DOMAIN_ASSETS="\$DOMAIN_ASSETS"\s+/stage/stage-personas\.sh\s+/source\s+/stage',
        dockerfile,
        re.MULTILINE,
    )


def test_selected_worker_build_supplies_optional_assets_to_stager(
    tmp_path: Path,
) -> None:
    dockerfile = _DOCKERFILE.read_text(encoding="utf-8")
    assert "FROM scratch AS core-domain-assets" in dockerfile
    assert "ARG DOMAIN_ASSETS=core-domain-assets" in dockerfile.split("FROM", 1)[0]
    assert "FROM ${DOMAIN_ASSETS} AS selected-domain-assets" in dockerfile
    assert (
        "ARG DOMAIN_ASSETS\nCOPY --from=selected-domain-assets /agent/ /source/domain-apps/superplane/agent/"
        in dockerfile
    )
    assert (
        "COPY --from=stager --chown=agent:agent /stage/skills/ /app/skills/"
        in dockerfile
    )
    assert (
        "COPY --from=stager --chown=agent:agent /stage/personas/ /app/personas/"
        in dockerfile
    )

    source = tmp_path / "source"
    shutil.copytree(_CORE_PERSONAS, source / "agent-factory/personas")
    shutil.copytree(_CORE_SKILLS, source / "agent-factory/skills")
    shutil.copytree(_SUPERPLANE_AGENT, source / "domain-apps/superplane/agent")
    stage = tmp_path / "stage"
    subprocess.run(
        ["bash", str(_STAGE_SCRIPT), str(source), str(stage)],
        env={**os.environ, "REQUIRED_DOMAIN_ASSETS": "superplane-assets"},
        check=True,
    )
    installed = tmp_path / "app"
    shutil.copytree(stage / "personas", installed / "personas")
    shutil.copytree(stage / "skills", installed / "skills")
    assert (installed / "personas/superplane-operator.md").read_bytes() == (
        _SUPERPLANE_AGENT / "personas/superplane-operator.md"
    ).read_bytes()
    assert (installed / "skills/skypilot/SKILL.md").read_bytes() == (
        _SUPERPLANE_AGENT / "skills/skypilot/SKILL.md"
    ).read_bytes()
    assert (installed / "skills/skypilot/scripts/capacity_task.py").is_file()
    assert (installed / "skills/skypilot/references/eks-hybrid.md").is_file()


@pytest.mark.parametrize("selected", [False, True], ids=["core-only", "superplane"])
def test_docker_stager_resolves_optional_asset_source(
    tmp_path: Path, selected: bool
) -> None:
    if shutil.which("docker") is None:
        pytest.skip("Docker unavailable; actual stager build not exercised")
    legacy = False
    try:
        builder = subprocess.run(
            ["docker", "buildx", "inspect", "--bootstrap", "--format", "{{json .}}"],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        if builder.returncode != 0 and "unknown flag: --format" in builder.stderr:
            legacy = True
            builder = subprocess.run(
                ["docker", "buildx", "inspect", "--bootstrap"],
                capture_output=True,
                text=True,
                timeout=30,
                check=False,
            )
    except subprocess.TimeoutExpired:
        pytest.skip("Docker builder unavailable: readiness probe timed out")
    if builder.returncode != 0:
        pytest.skip(f"Docker builder unavailable: {builder.stderr}")
    if legacy:
        # Older Buildx can build with named contexts but lacks inspect --format.
        # Read only node sections, preserving per-node errors and remote support.
        sections = re.split(r"(?m)^Nodes:\s*$", builder.stdout, maxsplit=1)
        nodes = (
            [
                dict(re.findall(r"(?m)^(Status|Error):\s*([^\n]*)", section))
                for section in re.split(r"(?m)^Name:", sections[-1])[1:]
            ]
            if len(sections) == 2
            else []
        )
    else:
        nodes = json.loads(builder.stdout)["Nodes"]
    if not any(
        node.get("Status") == "running" and not node.get("Error") for node in nodes
    ):
        pytest.skip(f"Docker builder unavailable: no ready nodes: {builder.stdout}")
    output = tmp_path / "image"
    command = [
        "docker",
        "buildx",
        "build",
        "--file",
        str(_DOCKERFILE),
        "--target",
        "stager",
        "--output",
        f"type=local,dest={output}",
    ]
    if selected:
        command.extend(
            [
                "--build-context",
                f"superplane-assets={_SUPERPLANE_AGENT.parent}",
                "--build-arg",
                "DOMAIN_ASSETS=superplane-assets",
            ]
        )
    command.append(str(_REPO_ROOT))
    result = subprocess.run(
        command, capture_output=True, text=True, timeout=300, check=False
    )
    assert result.returncode == 0, f"{result.stdout}\n{result.stderr}"
    staged = output / "stage"
    assert (staged / "personas/developer.md").read_bytes() == (
        _CORE_PERSONAS / "developer.md"
    ).read_bytes()
    if selected:
        manifest = json.loads((_SUPERPLANE_AGENT / "package-manifest.json").read_text())
        for relative in manifest["assets"]:
            assert (staged / relative).read_bytes() == (
                _SUPERPLANE_AGENT / relative
            ).read_bytes()
    else:
        for persona in _EXPECTED_PERSONAS:
            assert not (staged / "personas" / f"{persona}.md").exists()
        for skill in _EXPECTED_SKILLS:
            assert not (staged / "skills" / skill).exists()


@pytest.mark.parametrize("selected", [False, True], ids=["core-only", "superplane"])
@pytest.mark.parametrize(
    "probe",
    [
        subprocess.CompletedProcess(
            [],
            0,
            json.dumps(
                {
                    "Nodes": [
                        {
                            "Status": "error",
                            "Error": "failed to connect to docker API: no such file or directory",
                        }
                    ]
                }
            ),
            "",
        ),
        subprocess.CompletedProcess(
            [],
            0,
            json.dumps({"Nodes": [{"Status": "running", "Error": "unreachable"}]}),
            "",
        ),
        subprocess.CompletedProcess(
            [], 0, json.dumps({"Nodes": [{"Status": "stopped"}]}), ""
        ),
        subprocess.CompletedProcess([], 0, json.dumps({"Nodes": []}), ""),
        subprocess.CompletedProcess([], 1, "", "builder unavailable"),
        subprocess.TimeoutExpired(["docker", "buildx", "inspect"], 30),
    ],
    ids=[
        "zero-exit-error",
        "running-with-error",
        "stopped",
        "no-nodes",
        "nonzero-exit",
        "timeout",
    ],
)
def test_docker_stager_skips_unavailable_builder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, selected: bool, probe
) -> None:
    monkeypatch.setattr(shutil, "which", lambda executable: "/fixture/bin/docker")
    runner = Mock()
    if isinstance(probe, Exception):
        runner.side_effect = probe
    else:
        runner.side_effect = [
            probe,
            subprocess.CompletedProcess(
                [], 1, "", "build cannot connect to docker API"
            ),
        ]
    monkeypatch.setattr(subprocess, "run", runner)

    with pytest.raises(pytest.skip.Exception, match="Docker builder unavailable"):
        test_docker_stager_resolves_optional_asset_source(tmp_path, selected)

    runner.assert_called_once()


@pytest.mark.parametrize("selected", [False, True])
@pytest.mark.parametrize(
    "node", ["Status: stopped\n", "Status: running\nError: unreachable\n", ""]
)
def test_docker_stager_legacy_probe_refuses_unavailable_nodes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, selected: bool, node: str
) -> None:
    monkeypatch.setattr(shutil, "which", lambda executable: "/fixture/bin/docker")
    runner = Mock(
        side_effect=[
            subprocess.CompletedProcess([], 125, "", "unknown flag: --format"),
            subprocess.CompletedProcess(
                [], 0, "Name: fixture\nNodes:\nName: fixture-node\n" + node, ""
            ),
        ]
    )
    monkeypatch.setattr(subprocess, "run", runner)
    with pytest.raises(pytest.skip.Exception, match="no ready nodes"):
        test_docker_stager_resolves_optional_asset_source(tmp_path, selected)
    assert runner.call_count == 2


@pytest.mark.parametrize("selected", [False, True], ids=["core-only", "superplane"])
@pytest.mark.parametrize(
    "build_error", [False, True], ids=["success", "dockerfile-error"]
)
@pytest.mark.parametrize("legacy", [False, True], ids=["json", "legacy-text"])
def test_docker_stager_uses_ready_remote_builder(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    selected: bool,
    build_error: bool,
    legacy: bool,
) -> None:
    monkeypatch.setenv("BUILDX_BUILDER", "remote-fixture")
    monkeypatch.setenv("DOCKER_HOST", f"unix://{tmp_path}/missing-docker.sock")
    monkeypatch.setattr(shutil, "which", lambda executable: "/fixture/bin/docker")
    probe = subprocess.CompletedProcess(
        [],
        0,
        json.dumps(
            {
                "Name": "remote-fixture",
                "Driver": "remote",
                "Nodes": [
                    {"Endpoint": "tcp://builder.example.test:1234", "Status": "running"}
                ],
            }
        ),
        "",
    )
    result = subprocess.CompletedProcess(
        [], 1 if build_error else 0, "", "Dockerfile parse error" if build_error else ""
    )
    probes = [probe]
    if legacy:
        probes = [
            subprocess.CompletedProcess([], 125, "", "unknown flag: --format"),
            subprocess.CompletedProcess(
                [],
                0,
                "Name: remote-fixture\nDriver: remote\n\nNodes:\n"
                "Name: remote-node\nEndpoint: tcp://builder.example.test:1234\n"
                "Status: running\nBuildKit version: v0.26.2\n",
                "",
            ),
        ]
    runner = Mock(side_effect=[*probes, result])
    monkeypatch.setattr(subprocess, "run", runner)
    if not build_error:
        staged = tmp_path / "image/stage"
        shutil.copytree(_CORE_PERSONAS, staged / "personas")
        if selected:
            manifest = json.loads(
                (_SUPERPLANE_AGENT / "package-manifest.json").read_text()
            )
            for relative in manifest["assets"]:
                destination = staged / relative
                destination.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(_SUPERPLANE_AGENT / relative, destination)

    try:
        if build_error:
            with pytest.raises(AssertionError, match="Dockerfile parse error"):
                test_docker_stager_resolves_optional_asset_source(tmp_path, selected)
        else:
            test_docker_stager_resolves_optional_asset_source(tmp_path, selected)
    except pytest.skip.Exception as error:
        pytest.fail(f"A usable builder must execute the build: {error}")

    assert runner.call_count == 2 + legacy
    assert runner.call_args_list[0].args[0] == [
        "docker",
        "buildx",
        "inspect",
        "--bootstrap",
        "--format",
        "{{json .}}",
    ]
    if legacy:
        assert runner.call_args_list[1].args[0] == [
            "docker",
            "buildx",
            "inspect",
            "--bootstrap",
        ]
    assert runner.call_args_list[-1].args[0][:3] == ["docker", "buildx", "build"]
    assert all("env" not in call.kwargs for call in runner.call_args_list)


def test_installed_asset_manifest_and_helper_run_from_selected_package(
    staged_tree: Path, tmp_path: Path
) -> None:
    manifest = json.loads((_SUPERPLANE_AGENT / "package-manifest.json").read_text())
    assert manifest["python_dependencies"] == []
    assert not (_SUPERPLANE_AGENT / "requirements.txt").exists()
    expected = {
        "personas/superplane-operator.md",
        "personas/superplane-researcher.md",
        "skills/skypilot/SKILL.md",
        "skills/skypilot/scripts/capacity_task.py",
        "skills/skypilot/scripts/aws_capacity_check.py",
        "skills/skypilot/scripts/grouped_serving.py",
        "skills/skypilot/scripts/workspace_kubeconfig.py",
        "skills/skypilot/scripts/hybrid_node.py",
        "skills/skypilot/scripts/approve_serving_csr.py",
        "skills/skypilot/scripts/prepare_nodes.py",
        "skills/skypilot/scripts/setup_network.py",
        "skills/skypilot/references/node-preparation.md",
        "skills/skypilot/references/serving-inference.md",
        "skills/skypilot/scripts/hybrid_wireguard.py",
        "skills/skypilot/scripts/workload_baselines/nebius.py",
        "skills/skypilot/scripts/workload_baselines/qwen_probe.py",
        "skills/skypilot/references/hybrid-node-scripts.md",
        "skills/skypilot/references/flexible-serving.md",
        "skills/skypilot/references/nebius-issue-execution.md",
        "skills/skypilot/references/aws-hybrid-issue-execution.md",
        "skills/skypilot/references/eks-hybrid.md",
        "skills/skypilot/references/model-workload.json",
        "skills/superplane/SKILL.md",
        "skills/superplane/PORT-NOTES.md",
    }
    assert set(manifest["assets"]) == expected
    installed = tmp_path / "app"
    shutil.copytree(staged_tree / "personas", installed / "personas")
    shutil.copytree(staged_tree / "skills", installed / "skills")
    for relative in manifest["assets"]:
        assert (installed / relative).read_bytes() == (
            _SUPERPLANE_AGENT / relative
        ).read_bytes()
    result = subprocess.run(
        [
            sys.executable,
            "-I",
            str(installed / "skills/skypilot/scripts/capacity_task.py"),
            "--name",
            "fixture-spot",
            "--gpu",
            "H100:1",
            "--nodes",
            "1",
            "--disk-gb",
            "100",
            "--hold-seconds",
            "600",
            "--cloud",
            "aws",
            "--spot",
        ],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=True,
    )
    task = json.loads(result.stdout)
    assert task["resources"]["cloud"] == "aws"
    assert task["resources"]["use_spot"] is True
    helper = subprocess.run(
        [
            sys.executable,
            "-I",
            str(installed / "skills/skypilot/scripts/setup_network.py"),
            "--help",
        ],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=True,
    )
    assert "--progress-file" in helper.stdout
    quota_helper = subprocess.run(
        [
            sys.executable,
            "-I",
            str(installed / "skills/skypilot/scripts/aws_capacity_check.py"),
            "--help",
        ],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=True,
    )
    assert "--account-id" in quota_helper.stdout
    assert "--instance" in quota_helper.stdout


def test_core_only_package_has_no_superplane_assets(tmp_path: Path) -> None:
    source = tmp_path / "source"
    shutil.copytree(_CORE_PERSONAS, source / "agent-factory/personas")
    shutil.copytree(_CORE_SKILLS, source / "agent-factory/skills")
    stage = tmp_path / "stage"
    subprocess.run(["bash", str(_STAGE_SCRIPT), str(source), str(stage)], check=True)
    installed = tmp_path / "app"
    shutil.copytree(stage / "personas", installed / "personas")
    shutil.copytree(stage / "skills", installed / "skills")
    assert (installed / "personas/developer.md").is_file()
    assert not (installed / "personas/superplane-operator.md").exists()
    assert not (installed / "skills/skypilot").exists()


@pytest.mark.parametrize(
    "missing", ["package-manifest.json", "skills/skypilot/scripts/capacity_task.py"]
)
def test_selected_package_fails_if_required_optional_asset_is_missing(
    tmp_path: Path, missing: str
) -> None:
    source = tmp_path / "source"
    shutil.copytree(_CORE_PERSONAS, source / "agent-factory/personas")
    shutil.copytree(_CORE_SKILLS, source / "agent-factory/skills")
    shutil.copytree(_SUPERPLANE_AGENT, source / "domain-apps/superplane/agent")
    (source / "domain-apps/superplane/agent" / missing).unlink()
    result = subprocess.run(
        ["bash", str(_STAGE_SCRIPT), str(source), str(tmp_path / "stage")],
        env={**os.environ, "REQUIRED_DOMAIN_ASSETS": "superplane-assets"},
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode != 0
    assert f"Required Superplane asset missing: {missing}" in result.stderr


def test_selected_package_requires_real_domain_while_core_only_still_stages(
    tmp_path: Path,
) -> None:
    source = tmp_path / "source"
    shutil.copytree(_CORE_PERSONAS, source / "agent-factory/personas")
    shutil.copytree(_CORE_SKILLS, source / "agent-factory/skills")
    missing = subprocess.run(
        ["bash", str(_STAGE_SCRIPT), str(source), str(tmp_path / "selected")],
        env={**os.environ, "REQUIRED_DOMAIN_ASSETS": "superplane-assets"},
        capture_output=True,
        text=True,
        check=False,
    )
    assert missing.returncode != 0
    assert "Required Superplane asset missing" in missing.stderr
    core = subprocess.run(
        ["bash", str(_STAGE_SCRIPT), str(source), str(tmp_path / "core")],
        capture_output=True,
        text=True,
        check=False,
    )
    assert core.returncode == 0, core.stderr
    assert (tmp_path / "core/personas/developer.md").is_file()
    assert not (tmp_path / "core/skills/skypilot").exists()


def test_staging_without_the_optional_module_excludes_its_assets(
    tmp_path: Path,
) -> None:
    source = tmp_path / "source"
    shutil.copytree(_CORE_PERSONAS, source / "agent-factory" / "personas")
    shutil.copytree(_CORE_SKILLS, source / "agent-factory" / "skills")
    stage = tmp_path / "stage"
    subprocess.run(["bash", str(_STAGE_SCRIPT), str(source), str(stage)], check=True)
    for persona in _EXPECTED_PERSONAS:
        assert not (stage / "personas" / f"{persona}.md").exists()
    for skill in _EXPECTED_SKILLS:
        assert not (stage / "skills" / skill).exists()


def test_module_assets_do_not_trigger_core_image_build() -> None:
    workflow = _WORKER_IMAGE_WORKFLOW.read_text(encoding="utf-8")
    assert "modules/domain-apps/*/agent/**" not in workflow
