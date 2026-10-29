"""Offline checks for selected release fixtures and driver boundaries."""

import importlib.util
import json
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "scripts/qualification-dispatch.py"
SPEC = importlib.util.spec_from_file_location("qualification_dispatch", SCRIPT)
dispatch = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(dispatch)
SOURCE = "a" * 40


def test_private_json_materializes_without_logging_content_or_using_a_path_secret(tmp_path):
    payload = json.dumps({"authorization": {"source_sha": SOURCE}, "fixture_owner": "fictional",
                          "release": {"worker": SOURCE}})
    github_env = tmp_path / "github-env"
    github_env.touch()
    location = dispatch.materialize("security", SOURCE, payload, tmp_path, github_env)
    assert location.read_text() == payload
    assert location.stat().st_mode & 0o077 == 0
    assert location.parent.stat().st_mode & 0o077 == 0
    assert (location.parent / "evidence").stat().st_mode & 0o077 == 0
    recorded = github_env.read_text()
    assert f"PRIVATE_FIXTURE={location}\n" in recorded
    assert f"PRIVATE_EVIDENCE_DIR={location.parent / 'evidence'}\n" in recorded
    assert "L5_FIXTURE_DIGEST=" in recorded and "fictional" not in recorded
    with pytest.raises(FileExistsError):
        dispatch.materialize("security", SOURCE, payload, tmp_path, github_env)


@pytest.mark.parametrize("service", ["devops", "finops", "transform", "well_architected", "well-architected"])
def test_unavailable_sibling_driver_fails_before_any_provider_step(service, tmp_path):
    with pytest.raises(ValueError, match="Missing executable native qualification driver"):
        dispatch.check_driver(service, tmp_path)


@pytest.mark.parametrize("payload", [
    "", "not-json", "[]", json.dumps({"release": {"source_sha": "b" * 40}}),
    json.dumps({"release": {"worker": SOURCE, "source_sha": "b" * 40}}),
    json.dumps({"authorized": True}),
])
def test_missing_or_wrong_revision_private_fixture_fails_before_write(tmp_path, payload):
    github_env = tmp_path / "github-env"
    github_env.touch()
    with pytest.raises((ValueError, TypeError)):
        dispatch.materialize("finops", SOURCE, payload, tmp_path, github_env)
    assert not (tmp_path / "l5-services-qualification").exists()
    assert github_env.read_text() == ""


def test_rejects_checkout_or_public_private_fixture_directory(tmp_path):
    github_env = tmp_path / "github-env"
    github_env.touch()
    payload = json.dumps({"source_sha": SOURCE})
    with pytest.raises(ValueError, match="outside the checkout"):
        dispatch.materialize("security", SOURCE, payload, dispatch.ROOT, github_env)
    (tmp_path / "l5-services-qualification").mkdir(mode=0o755)
    with pytest.raises(ValueError, match="unsafe permissions"):
        dispatch.materialize("security", SOURCE, payload, tmp_path, github_env)
    assert github_env.read_text() == ""


def test_selected_driver_and_emitter_must_both_be_local_executables(tmp_path):
    driver = tmp_path / "qualify-devops-release.py"
    driver.write_text("#!/usr/bin/env python3\n")
    driver.chmod(0o700)
    with pytest.raises(ValueError, match="emit-devops-qualification.py"):
        dispatch.check_driver("devops", tmp_path)
    emitter = tmp_path / "emit-devops-qualification.py"
    emitter.write_text("#!/usr/bin/env python3\n")
    emitter.chmod(0o700)
    assert dispatch.check_driver("devops", tmp_path) == (driver.name, emitter.name)
    emitter.unlink()
    emitter.symlink_to(driver)
    with pytest.raises(ValueError, match="Missing executable"):
        dispatch.check_driver("devops", tmp_path)
