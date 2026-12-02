"""Upgrade only the obsolete Browser provider selection; never touch state."""

import json
import os
from pathlib import Path
import re
import shutil
import subprocess
from unittest.mock import patch

import pytest

from test_first_install import config, installer
from release_plan import Refused


AWS_LOCK = b'''provider "registry.terraform.io/hashicorp/aws" {
  version     = "6.0.0"
  constraints = "~> 6.0"
  hashes = ["h1:AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA="]
}
'''
KUBE_LOCK = b'''provider "registry.terraform.io/hashicorp/kubernetes" {
  version     = "2.38.0"
  constraints = "~> 2.0"
  hashes = ["h1:AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA="]
}
'''


@pytest.mark.parametrize("stage", ["shared", "foundation", "targets"])
def test_initialization_migrates_only_shared_lock_and_retains_original_backend(tmp_path, stage):
    root = tmp_path / "source"
    module = root / installer.ROOTS[stage]
    module.mkdir(parents=True)
    lock = module / ".terraform.lock.hcl"
    original = AWS_LOCK + b"\n" + KUBE_LOCK
    lock.write_bytes(original)
    with patch.object(installer, "ROOT", root):
        owner = installer.Installer(config(), tmp_path / "operation")
        directory = owner.attempt / "initialize"

        def tf(selected, env, *args):
            assert selected == stage
            assert env["AWS_PROFILE"] == config()["aws_profile"]
            assert Path(env["TF_DATA_DIR"]) == directory / "terraform-data"
            if args[0] == "init":
                assert args == ("init", "-input=false", "-no-color", "-reconfigure", f"-backend-config={directory / 'backend.json'}")
                expected = {**config()["backends"][installer.BACKEND[stage]], "allowed_account_ids": [config()["account"]]}
                assert json.loads((directory / "backend.json").read_text()) == expected
                assert lock.read_bytes() == (AWS_LOCK + b"\n" if stage == "shared" else original)
            else:
                assert args == ("validate", "-no-color")
            return b""

        try:
            with patch.object(owner, "tf", side_effect=tf) as calls:
                owner.initialize(stage, directory)
            assert calls.call_count == 2
            if stage == "shared":
                assert (directory / "dependency-lock.before.hcl").read_bytes() == original
            else:
                assert not (directory / "dependency-lock.before.hcl").exists()
        finally:
            owner.lock.close()


def test_shared_lock_migration_refuses_symlink(tmp_path):
    original = tmp_path / "retained.hcl"
    original.write_bytes(KUBE_LOCK)
    link = tmp_path / ".terraform.lock.hcl"
    link.symlink_to(original)
    with pytest.raises(Refused, match="regular shared provider lock"):
        installer.migrate_browser_provider_lock(link, tmp_path)
    assert original.read_bytes() == KUBE_LOCK


@pytest.mark.skipif(shutil.which("terraform") is None, reason="offline native lock test requires Terraform")
@pytest.mark.parametrize("previous", [None, "2.38.0", "3.2.1"])
def test_native_init_resolves_new_browser_provider_preserving_aws_and_state(tmp_path, previous):
    module = tmp_path / "module"
    module.mkdir()
    mirror = tmp_path / "mirror"
    # Init resolves/checksums packages but never executes them. An executable
    # sentinel makes any unexpected provider execution fail this offline test.
    platform = json.loads(subprocess.check_output(["terraform", "version", "-json"], env={**os.environ, "CHECKPOINT_DISABLE": "1"}))["platform"]
    executed = tmp_path / "provider-was-executed"
    for provider, versions in (("aws", ("6.0.0", "6.1.0")), ("kubernetes", ("2.38.0", "3.2.1"))):
        for version in versions:
            package = mirror / "registry.terraform.io/hashicorp" / provider / version / platform
            package.mkdir(parents=True)
            binary = package / f"terraform-provider-{provider}_v{version}"
            binary.write_text(f"#!/bin/sh\ntouch '{executed}'\nexit 99\n")
            binary.chmod(0o755)
    cli = tmp_path / "terraform.rc"
    cli.write_text(f'disable_checkpoint = true\nprovider_installation {{\n filesystem_mirror {{ path = "{mirror}" }}\n}}\n')
    env = {key: value for key, value in os.environ.items() if not key.startswith(("AWS_", "TF_"))}
    env.update(TF_CLI_CONFIG_FILE=str(cli), CHECKPOINT_DISABLE="1", AWS_EC2_METADATA_DISABLED="true")

    def source(kubernetes, aws):
        (module / "main.tf").write_text('terraform {\n required_providers {\n'
            f' kubernetes = {{ source = "hashicorp/kubernetes", version = "{kubernetes}" }}\n'
            f' aws = {{ source = "hashicorp/aws", version = "{aws}" }}\n }}\n}}\n')

    def initialize(name):
        return subprocess.run(["terraform", f"-chdir={module}", "init", "-input=false", "-no-color", "-reconfigure", "-backend=false"],
                              env={**env, "TF_DATA_DIR": str(tmp_path / name)}, capture_output=True, text=True, timeout=30)

    lock = module / ".terraform.lock.hcl"
    if previous:
        source("= " + previous, "= 6.0.0")
        seeded = initialize("seed")
        assert seeded.returncode == 0, seeded.stdout + seeded.stderr
    original = lock.read_bytes() if previous else None
    source("~> 3.2.1", "~> 6.0")
    state = module / "terraform.tfstate"
    state.write_text('{"version":4,"lineage":"original-lineage","serial":17,"resources":[]}\n')
    original_state = state.read_bytes()
    if previous == "2.38.0":
        refused = initialize("before-fix")
        assert refused.returncode != 0 and "does not match configured" in refused.stderr
    evidence = tmp_path / "evidence"
    evidence.mkdir()
    assert installer.migrate_browser_provider_lock(lock, evidence) is (previous == "2.38.0")
    if previous == "2.38.0":
        assert (evidence / "dependency-lock.before.hcl").read_bytes() == original
    elif previous:
        assert lock.read_bytes() == original
    result = initialize("fresh-data")
    assert result.returncode == 0, result.stdout + result.stderr
    versions = dict(re.findall(r'provider "registry.terraform.io/hashicorp/([^"]+)" \{\s*version\s*=\s*"([^"]+)"', lock.read_text()))
    assert versions == {"aws": "6.0.0" if previous else "6.1.0", "kubernetes": "3.2.1"}
    assert state.read_bytes() == original_state
    assert not executed.exists()
