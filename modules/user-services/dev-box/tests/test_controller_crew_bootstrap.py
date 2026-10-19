"""Controller readback acceptance for the user-data Crew bootstrap (#8055).

A release in user-data mode launches the base AMI; the controller must still verify the
installed profile on the box and, additionally, the first-boot receipt
/run/adp/crew-bootstrap.json. The readback command is executed here for real against a
temporary layout (paths and the trusted uid substituted, as the enrollment tests do), so
the fail-closed cases are observed behaviour rather than string assertions.
"""

import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from controller.identity import (  # noqa: E402
    attest_release_host,
    crew_profile_command,
    crew_source_revision,
    host_profile_command,
    workspace_mount_command,
)
from controller.launch import LaunchTemplate  # noqa: E402
from controller.worker import validate_release  # noqa: E402

PROFILE = "crew-r1"
BASE_SOURCE = "a" * 40
BUNDLE_SOURCE = "b" * 40
BUNDLE_SHA = "c" * 64
BUNDLE_URI = f"s3://adp-terraform-state-000000000000/dev-box/image-inputs/{BUNDLE_SHA}/crew.tar.gz"


def image_template(**overrides):
    values = dict(template_id="lt-example", version="4", region="us-east-1", image_id="ami-base", revision="r1",
                  profile_revision=PROFILE, source_revision=BASE_SOURCE)
    values.update(overrides)
    return LaunchTemplate(**values)


def user_data_template(**overrides):
    values = dict(crew_bootstrap="user-data", crew_bundle_sha256=BUNDLE_SHA, crew_source_revision=BUNDLE_SOURCE)
    values.update(overrides)
    return image_template(**values)


@pytest.fixture
def host(tmp_path):
    """An installed profile layout plus a receipt location, as the bootstrap leaves them."""
    prefix = tmp_path / "opt-adp-crew"
    unit_dir = tmp_path / "systemd"
    run_dir = tmp_path / "run-adp"
    revision = prefix / PROFILE
    for relative in ("venv/bin/kirocrew", "host/crew-host-dashboard.js", "host/crew-host-model.js", "host/crew-host-bootstrap.js"):
        (revision / relative).parent.mkdir(parents=True, exist_ok=True)
        (revision / relative).write_text("")
    (revision / "profile.json").write_text(json.dumps({"revision": PROFILE, "source_revision": BUNDLE_SOURCE}))
    (prefix / "current").symlink_to(PROFILE)
    (prefix / "renew_crew_host.py").write_text("")
    unit_dir.mkdir()
    for unit in ("adp-crew.service", "adp-crew-host.service"):
        (unit_dir / unit).write_text("[Unit]\n")
    run_dir.mkdir()
    return SimpleNamespace(prefix=prefix, unit_dir=unit_dir, run_dir=run_dir, marker=run_dir / "crew-bootstrap.json")


def run_on_host(host, command):
    localized = (command.replace("/opt/adp/crew", str(host.prefix)).replace("/etc/systemd/system", str(host.unit_dir))
                 .replace("/run/adp", str(host.run_dir)).replace("st_uid==0", f"st_uid=={os.getuid()}"))
    return subprocess.run(["bash", "-c", localized], capture_output=True, text=True, check=False)


def write_receipt(host, **overrides):
    receipt = {"schema_version": 1, "crew_bootstrap": "user-data", "status": "ok", "profile_revision": PROFILE,
               "source_revision": BUNDLE_SOURCE, "bundle_sha256": BUNDLE_SHA}
    receipt.update(overrides)
    host.marker.write_text(json.dumps(receipt))
    host.marker.chmod(0o600)


def test_image_mode_command_is_unchanged_and_needs_no_receipt(host):
    template = image_template(source_revision=BUNDLE_SOURCE)
    assert host_profile_command(template) == crew_profile_command(PROFILE, BUNDLE_SOURCE)
    assert "crew-bootstrap.json" not in host_profile_command(template)
    result = run_on_host(host, host_profile_command(template))
    assert result.returncode == 0 and result.stdout == "crew-profile-ok\n", result.stderr


def test_user_data_mode_checks_the_bundle_source_not_the_image_source(host):
    template = user_data_template()
    assert crew_source_revision(template) == BUNDLE_SOURCE != template.source_revision
    command = host_profile_command(template)
    assert BUNDLE_SOURCE in command and BASE_SOURCE not in command and BUNDLE_SHA in command
    assert "/run/adp/crew-bootstrap.json" in command
    write_receipt(host)
    result = run_on_host(host, command)
    assert result.returncode == 0 and result.stdout == "crew-profile-ok\n", result.stderr


@pytest.mark.parametrize(
    "receipt",
    [
        None,
        {"status": "failed"},
        {"status": "running"},
        {"bundle_sha256": "d" * 64},
        {"profile_revision": "crew-r2"},
        {"source_revision": BASE_SOURCE},
        {"crew_bootstrap": "image"},
    ],
    ids=["missing", "failed", "running", "other-bundle", "other-profile", "image-source", "image-mode-receipt"],
)
def test_user_data_mode_fails_closed_without_a_matching_ok_receipt(host, receipt):
    if receipt is not None:
        write_receipt(host, **receipt)
    result = run_on_host(host, host_profile_command(user_data_template()))
    assert result.returncode != 0 and result.stdout == ""


def test_user_data_mode_rejects_a_writable_or_linked_receipt(host):
    write_receipt(host)
    host.marker.chmod(0o666)
    assert run_on_host(host, host_profile_command(user_data_template())).returncode != 0
    host.marker.chmod(0o600)
    assert run_on_host(host, host_profile_command(user_data_template())).returncode == 0
    linked = host.run_dir / "real.json"
    host.marker.rename(linked)
    host.marker.symlink_to(linked)
    assert run_on_host(host, host_profile_command(user_data_template())).returncode != 0


def test_user_data_mode_still_requires_the_installed_profile(host):
    write_receipt(host)
    (host.prefix / PROFILE / "host" / "crew-host-bootstrap.js").unlink()
    assert run_on_host(host, host_profile_command(user_data_template())).returncode != 0


def test_user_data_release_without_a_digest_cannot_pass(host):
    write_receipt(host)
    template = user_data_template(crew_bundle_sha256=None)
    assert host_profile_command(template) == "false"
    assert run_on_host(host, host_profile_command(template)).returncode != 0


@pytest.mark.asyncio
async def test_attestation_refuses_a_user_data_release_without_a_digest_before_any_provider_call():
    class Untouched:
        def __getattr__(self, name):
            raise AssertionError(f"provider call {name} must not happen")

    template = user_data_template(crew_bundle_sha256=None)
    assert await attest_release_host(Untouched(), Untouched(), None, None, None, template) is False


def manifest(**overrides):
    document = {
        "component": "dev-box", "deployment_id": "test-deployment", "account_id": "000000000000", "region": "us-east-1",
        "image_id": "ami-base", "template_revision": "r1", "instance_size": "t3.small", "workspace_disk_gb": 40,
        "source_revision": BASE_SOURCE, "kms_key_arn": "arn:aws:kms:us-east-1:000000000000:key/example",
        "run_table_arn": "arn:aws:dynamodb:us-east-1:000000000000:table/runs",
        "gateway_execute_arn": "arn:aws:execute-api:us-east-1:000000000000:api/dev", "crew_profile_revision": PROFILE,
        "crew_model_id": "example-model", "dashboard_enabled": True,
    }
    document.update({key: value for key, value in overrides.items() if value is not None})
    for key, value in overrides.items():
        if value is None:
            document.pop(key, None)
    document["manifest_sha256"] = hashlib.sha256(json.dumps(document, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    return document


def outputs(**overrides):
    values = {"image_id": "ami-base", "source_revision": BASE_SOURCE, "template_revision": "r1", "launch_template_id": "lt-example",
              "launch_template_version": 4, "run_table_arn": "arn:aws:dynamodb:us-east-1:000000000000:table/runs"}
    values.update(overrides)
    return {key: {"value": value} for key, value in values.items()}


def test_validate_release_defaults_to_image_mode_without_bootstrap_fields():
    template = validate_release(manifest(), outputs(), "test-deployment")
    assert template.crew_bootstrap == "image" and template.crew_bundle_sha256 is None and template.crew_source_revision is None


def test_validate_release_carries_user_data_pins_when_the_foundation_agrees():
    template = validate_release(
        manifest(crew_bootstrap="user-data", crew_bundle_s3_uri=BUNDLE_URI, crew_bundle_sha256=BUNDLE_SHA, crew_source_revision=BUNDLE_SOURCE),
        outputs(crew_bootstrap="user-data"), "test-deployment",
    )
    assert template.crew_bootstrap == "user-data" and template.crew_bundle_sha256 == BUNDLE_SHA
    assert template.crew_source_revision == BUNDLE_SOURCE and template.source_revision == BASE_SOURCE


@pytest.mark.parametrize(
    "manifest_changes,output_changes,message",
    [
        ({"crew_bootstrap": "user-data", "crew_bundle_sha256": BUNDLE_SHA, "crew_source_revision": BUNDLE_SOURCE}, {}, "differs from deployed infrastructure"),
        ({}, {"crew_bootstrap": "user-data"}, "differs from deployed infrastructure"),
        ({"crew_bootstrap": "user-data", "crew_source_revision": BUNDLE_SOURCE}, {"crew_bootstrap": "user-data"}, "user-data bootstrap is not pinned"),
        ({"crew_bootstrap": "user-data", "crew_bundle_sha256": BUNDLE_SHA}, {"crew_bootstrap": "user-data"}, "user-data bootstrap is not pinned"),
        ({"crew_bootstrap": "user-data", "crew_bundle_sha256": BUNDLE_SHA, "crew_source_revision": BUNDLE_SOURCE, "crew_profile_revision": None,
          "gateway_execute_arn": None, "crew_model_id": None, "dashboard_enabled": False}, {"crew_bootstrap": "user-data"}, "user-data bootstrap is not pinned"),
        ({"crew_bootstrap": "ssm"}, {"crew_bootstrap": "ssm"}, "bootstrap mode is unknown"),
    ],
    ids=["foundation-still-image", "manifest-still-image", "no-digest", "no-source", "no-profile", "unknown-mode"],
)
def test_validate_release_fails_closed_on_unpinned_or_disagreeing_bootstrap(manifest_changes, output_changes, message):
    with pytest.raises(ValueError, match=message):
        validate_release(manifest(**manifest_changes), outputs(**output_changes), "test-deployment")


def test_workspace_mount_command_addresses_the_disk_by_volume_id_and_never_formats_a_used_disk():
    """The owner's retained workspace disk is the Crew home (#8223: it sat blank and unmounted on dev).
    The command names the device by EBS volume id, formats only a disk with no filesystem, mounts
    idempotently, records fstab with nofail and prints nothing to stdout."""
    command = workspace_mount_command("vol-09b67859b1a446c98")
    assert subprocess.run(["bash", "-n", "-c", command], capture_output=True).returncode == 0
    assert "/dev/disk/by-id/nvme-Amazon_Elastic_Block_Store_vol09b67859b1a446c98" in command
    assert "/dev/xvdf" not in command and "nvme1n1" not in command
    # format guard: only when blkid reports no TYPE at all; an xfs disk is reused untouched
    assert 'blkid -o value -s TYPE "$WS"' in command and "mkfs.xfs -q -L adp-crew" in command
    assert command.index("= xfs ]") < command.index("mkfs.xfs")
    assert "mountpoint -q /mnt/crew || mount -t xfs -o noatime,nodev,nosuid" in command
    assert "LABEL=adp-crew /mnt/crew xfs noatime,nodev,nosuid,nofail 0 2" in command
    assert command.endswith('{ [ -n "$(ls -A /mnt/crew)" ] || chown root:root /mnt/crew; }'), (
        "an EMPTY home goes back to root for the restore helper's trust check; content is never touched"
    )
    assert "stat -c" not in command, "after a restore the home belongs to agent; readiness must not insist on root"
    assert "echo" not in command and "printf 'crew" not in command


@pytest.mark.parametrize("volume_id", ["", None, "vol-XYZ", "vol-09b67859b1a446c98; rm -rf /", "i-0123456789abcdef0"])
def test_workspace_mount_command_refuses_anything_but_a_volume_id(volume_id):
    assert workspace_mount_command(volume_id) == "false"
