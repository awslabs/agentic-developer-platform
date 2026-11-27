"""Operational pods reuse deployed source images after immutable publication."""
import json
import os
from pathlib import Path
import subprocess

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[4]
DIGEST = "sha256:" + "a" * 64
STEPS = [
    ("agent-context-verb-ops.yml", "verb-ops", "Resolve deployed ingestion image", "ingestion", "INGESTION_IMAGE"),
    ("agent-context-verb-ops.yml", "verb-ops", "Resolve deployed Door image", "context-mcp", "CTX_IMAGE"),
    ("agent-context-verify-dispatch.yml", "verify", "Check Postgres (via in-cluster pod)", "ingestion", None),
]


@pytest.mark.parametrize("workflow,job,step,image,output", STEPS)
@pytest.mark.parametrize("selector", ["@" + DIGEST, ":" + "b" * 40, ":latest", ":abc123"])
def test_actual_workflow_step_resolves_deployed_immutable_image_before_operations(tmp_path, workflow, job, step, image, output, selector):
    document = yaml.safe_load((ROOT / ".github/workflows" / workflow).read_text())
    script = next(row["run"] for row in document["jobs"][job]["steps"] if row.get("name") == step)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    client = '''#!/usr/bin/env python3
import json, os, pathlib, sys
tool = pathlib.Path(sys.argv[0]).name
args = sys.argv[1:]
log = pathlib.Path(os.environ["API_CALLS"])
rows = json.loads(log.read_text()) if log.exists() else []
rows.append([tool, *args])
log.write_text(json.dumps(rows))
if tool == "kubectl" and args[0] == "get":
    print(os.environ["LIVE_IMAGE"])
elif tool == "aws" and args[:2] == ["ecr", "describe-images"]:
    print(os.environ["RESOLVED_DIGEST"])
elif tool == "kubectl" and args[0] == "run":
    sys.stdin.read()
else:
    sys.exit("unexpected API operation")
'''
    for name in ("kubectl", "aws"):
        path = bin_dir / name
        path.write_text(client)
        path.chmod(0o755)
    repo = "123456789012.dkr.ecr.us-east-1.amazonaws.com/adp-test-agent-context-" + image
    env = {**os.environ, "PATH": str(bin_dir) + os.pathsep + os.environ["PATH"], "LIVE_IMAGE": repo + selector,
           "RESOLVED_DIGEST": DIGEST, "API_CALLS": str(tmp_path / "api.json"), "GITHUB_ENV": str(tmp_path / "env")}
    result = subprocess.run(["bash", "-c", script], cwd=ROOT, env=env, capture_output=True, text=True, timeout=10)
    calls = json.loads((tmp_path / "api.json").read_text())
    if selector in {":latest", ":abc123"}:
        assert result.returncode != 0
        assert len(calls) == 1 and calls[0][:2] == ["kubectl", "get"]
        assert not (tmp_path / "env").exists()
    else:
        assert result.returncode == 0, result.stdout + result.stderr
        assert calls[1][:3] == ["aws", "ecr", "describe-images"]
        if output:
            assert (tmp_path / "env").read_text() == output + "=" + repo + "@" + DIGEST + "\n"
            assert len(calls) == 2
        else:
            assert calls[2][:2] == ["kubectl", "run"]
            assert "--image=" + repo + "@" + DIGEST in calls[2]
