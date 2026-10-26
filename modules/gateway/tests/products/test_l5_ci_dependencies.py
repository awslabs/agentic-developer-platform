"""Gateway shards install the packages required by mounted L5 tests."""

import shlex
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[4]


def test_gateway_shards_install_l5_before_collecting_tests():
    workflow = yaml.safe_load((ROOT / ".github/workflows/gateway-ci.yml").read_text())
    steps = workflow["jobs"]["test-shard"]["steps"]
    install_index, install = next((index, step) for index, step in enumerate(steps) if step.get("name") == "Install dependencies")
    test_index = next(index for index, step in enumerate(steps) if step.get("name") == "Run Tests")
    command = shlex.split(install["run"])
    directory = ROOT / install["working-directory"]
    packages = {(directory / command[index + 1].split("[", 1)[0]).resolve() for index, token in enumerate(command) if token == "-e"}
    assert {ROOT / "modules/gateway", ROOT / "modules/L5-services"} <= packages
    assert install_index < test_index
    assert "if" not in install
    assert not install.get("continue-on-error", False)
