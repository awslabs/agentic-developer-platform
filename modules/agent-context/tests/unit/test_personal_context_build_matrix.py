"""Execute the workflow selector against real changed-file Git fixtures."""

import json
import os
from pathlib import Path
import subprocess
import shutil

import pytest
import yaml

WORKFLOW = Path(__file__).resolve().parents[4] / ".github/workflows/agent-context-images-build.yml"


@pytest.mark.parametrize(
    ("path", "expected", "move_out"),
    [
        ("modules/agent-context/personal_context/graph.py", ["context-mcp", "ingestion"], False),
        ("modules/agent-context/door/server.py", ["context-mcp"], False),
        ("modules/agent-context/pipeline/scan.py", ["ingestion"], False),
        ("modules/agent-context/pipeline/retired.py", ["ingestion"], True),
        ("modules/agent-context/alembic/versions/019_fixture.py", ["context-mcp", "ingestion"], False),
        ("libs/python/adp-common/src/adp_platform_common/fixture.py", ["context-mcp"], False),
        ("modules/agent-context/images/shared/patch.py", ["codegraph-context", "ingestion"], False),
        (".github/workflows/agent-context-images-build.yml", ["codegraph-context", "context-mcp", "deepwiki", "ingestion", "litellm-proxy"], False),
        ("docs/unrelated.md", [], False),
    ],
)
def test_changed_sources_select_all_packaging_images(tmp_path, path, expected, move_out):
    def git(*args):
        subprocess.run(
            ["git", "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", *args],
            cwd=tmp_path,
            check=True,
            capture_output=True,
        )

    git("init")
    source = tmp_path / path
    source.parent.mkdir(parents=True)
    if move_out:
        source.write_text("fixture")
        git("add", path)
    git("commit", "--allow-empty", "-m", "base")
    before = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=tmp_path, text=True).strip()
    if move_out:
        git("mv", path, "retired.txt")
    else:
        source.write_text("fixture")
        git("add", path)
    git("commit", "-m", "change")
    # Multiple commits in one push must not lose the earlier packaged change.
    git("commit", "--allow-empty", "-m", "later unrelated commit")
    after = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=tmp_path, text=True).strip()
    workflow = yaml.safe_load(WORKFLOW.read_text())
    script = next(
        s["run"] for s in workflow["jobs"]["detect-changes"]["steps"] if s.get("id") == "detect"
    )
    selector = Path("modules/agent-context/scripts/select-build-images.py")
    (tmp_path / selector).parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(WORKFLOW.parents[2] / selector, tmp_path / selector)
    event = tmp_path / "event.json"
    event.write_text(json.dumps({"before": before, "after": after}))
    output = tmp_path / "output"
    subprocess.run(
        ["bash", "-e", "-o", "pipefail", "-c", script],
        cwd=tmp_path,
        env={**os.environ, "GITHUB_OUTPUT": str(output), "GITHUB_EVENT_NAME": "push",
             "GITHUB_EVENT_PATH": str(event), "GITHUB_SHA": after},
        check=True,
        capture_output=True,
    )
    assert json.loads(output.read_text().strip().removeprefix("matrix="))["image"] == expected
