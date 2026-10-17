"""User-data Crew bootstrap (#8055): the rendered first-boot script is valid shell, pins
every input it fetches, installs exactly what image/crew.pkr.hcl installs and carries
no secret. Terraform renders infra/crew-bootstrap.sh.tftpl; this renders it the same way
offline so `bash -n` and the content checks run without a provider.
"""

import re
import subprocess
from pathlib import Path

import pytest

MODULE_DIR = Path(__file__).resolve().parents[1]
TEMPLATE = MODULE_DIR / "infra" / "crew-bootstrap.sh.tftpl"
TERRAFORM = MODULE_DIR / "infra" / "crew_bootstrap.tf"
PACKER = MODULE_DIR / "image" / "crew.pkr.hcl"
HELPERS = ("install_crew.py", "write_enrollment.py", "write_host_certificate.py", "verify_crew_ready.py",
           "restore_crew_host.py", "renew_crew_host.py", "crew_checkpoint.py")

VALUES = {
    "bundle_s3_uri": "s3://adp-terraform-state-000000000000/dev-box/image-inputs/" + "c" * 64 + "/crew.tar.gz",
    "manifest_s3_uri": "s3://adp-terraform-state-000000000000/dev-box/image-inputs/" + "c" * 64 + "/profile.json",
    "helper_s3_prefix": "s3://adp-terraform-state-000000000000/dev-box/image-inputs/" + "c" * 64 + "/adp",
    "helper_pins": " ".join(f"{name}={index:064x}" for index, name in enumerate(HELPERS)),
    "bundle_sha256": "c" * 64,
    "profile_revision": "crew-r1",
    "source_revision": "b" * 40,
    "region": "us-east-1",
}


def render(values=VALUES) -> str:
    """templatefile() semantics for the subset the template uses: ${name} and the $${ escape."""
    source = TEMPLATE.read_text()
    escaped = source.replace("$${", "\x00")
    unknown = set(re.findall(r"\$\{([^}]*)\}", escaped)) - set(values)
    assert not unknown, f"template references undeclared variables: {unknown}"
    rendered = re.sub(r"\$\{(\w+)\}", lambda match: values[match.group(1)], escaped)
    assert "%{" not in rendered, "template directives are not used; keep the template renderable offline"
    return rendered.replace("\x00", "${")


@pytest.fixture(scope="module")
def script() -> str:
    return render()


def test_rendered_bootstrap_is_valid_bash(script, tmp_path):
    path = tmp_path / "crew-bootstrap.sh"
    path.write_text(script)
    result = subprocess.run(["bash", "-n", str(path)], capture_output=True, text=True, check=False)
    assert result.returncode == 0, result.stderr
    assert script.startswith("#!/bin/bash\n")
    assert "set -euo pipefail" in script and "umask 077" in script


def test_bootstrap_verifies_every_download_before_use(script):
    fetch_lines = [line.strip() for line in script.splitlines() if line.strip().startswith("fetch ")]
    assert fetch_lines == [
        'fetch "$BUNDLE_URI" "$WORK/crew.tar.gz"',
        'fetch "$MANIFEST_URI" "$WORK/profile.json"',
        'fetch "$HELPER_PREFIX/$name" "$WORK/adp/$name"',
    ]
    assert script.index('echo "$BUNDLE_SHA256  $WORK/crew.tar.gz" | sha256sum -c --quiet -') < script.index('install_crew.py" --manifest')
    assert 'echo "$digest  $WORK/adp/$name" | sha256sum -c --quiet -' in script
    assert "aws s3 cp --region \"$REGION\" --only-show-errors" in script
    for forbidden in ("curl ", "wget ", "latest", "pip install", "npm install", "dnf install", "yum install"):
        assert forbidden not in script, forbidden


def test_bootstrap_uses_the_single_installer_with_both_expected_revisions(script):
    assert ('python3 "$WORK/adp/install_crew.py" --manifest "$WORK/profile.json" --bundle "$WORK/crew.tar.gz" \\\n'
            '  --expected-source-revision "$SOURCE_REVISION" --expected-profile-revision "$PROFILE_REVISION"') in script
    assert script.count("install_crew.py") == 1 + VALUES["helper_pins"].count("install_crew.py")
    assert "PROFILE_REVISION='crew-r1'" in script and f"SOURCE_REVISION='{'b' * 40}'" in script
    assert f"BUNDLE_SHA256='{'c' * 64}'" in script


def test_bootstrap_installs_the_same_root_only_helpers_as_the_crew_image(script):
    packer = PACKER.read_text()
    installs = re.findall(r'"sudo install -m (0[0-7]{3}) -o root -g root /tmp/adp-[a-z-]+\.py (/opt/adp/crew/([a-z_]+\.py))"', packer)
    assert len(installs) == 6, installs
    for mode, destination, name in installs:
        assert f'install -m {mode} -o root -g root "$WORK/adp/{name}" {destination}' in script, name
    assert "openssl version >/dev/null" in script
    helper_lines = re.findall(r'^install -m 0[0-7]{3} -o root -g root "\$WORK/adp/[a-z_]+\.py" /opt/adp/crew/[a-z_]+\.py$', script, re.M)
    assert len(helper_lines) == 6


def test_terraform_pins_exactly_the_helpers_the_crew_image_ships():
    terraform = TERRAFORM.read_text()
    pinned = dict(re.findall(r'"([a-z_]+\.py)"\s+= filesha256\("\$\{path\.module\}/(\S+)"\)', terraform))
    assert set(pinned) == set(HELPERS)
    for name, relative in pinned.items():
        assert (MODULE_DIR / "infra" / relative).resolve().is_file(), relative
        assert relative.endswith("/" + name)
    packer_sources = set(re.findall(r'source\s+= "\$\{path\.root\}/(?:\.\./)*[^"]*?([a-z_]+\.py)"', PACKER.read_text()))
    assert packer_sources == set(HELPERS)
    assert 'user_data = local.crew_bootstrap_user_data' in (MODULE_DIR / "infra" / "main.tf").read_text()
    assert 'crew_user_data_bootstrap ? base64encode(templatefile("${path.module}/crew-bootstrap.sh.tftpl"' in terraform
    assert '"arn:aws:s3:::${local.crew_bootstrap_bucket}/dev-box/image-inputs/*"' in terraform
    assert "kms:" not in terraform


def test_bootstrap_runs_the_readiness_preflight_and_records_a_receipt(script):
    assert "STEP=preflight" in script
    assert "python3 -I /opt/adp/crew/verify_crew_ready.py --help >/dev/null" in script
    assert "systemctl cat adp-crew.service adp-crew-host.service >/dev/null" in script
    for required in ("/etc/systemd/system/adp-crew.service", "/opt/adp/crew/current/venv/bin/kirocrew",
                     "/opt/adp/crew/current/host/crew-host-bootstrap.js"):
        assert required in script
    assert '"/run/adp/crew-bootstrap.json"' in script and '"/var/lib/adp/crew-bootstrap.json"' in script
    assert "C /run/adp/crew-bootstrap.json 0600 root root - /var/lib/adp/crew-bootstrap.json" in script
    assert 'write_marker ok "crew profile installed from the pinned bundle"' in script
    assert "trap on_error ERR" in script and 'write_marker failed "exit $code at step $STEP"' in script
    assert script.index("write_marker ok") > script.index("STEP=preflight")
    assert "os.fchmod(out.fileno(), 0o600)" in script
    assert "systemctl enable" not in script and "systemctl start" not in script


def test_bootstrap_carries_no_secret_shaped_content(script):
    for pattern in (r"AKIA[0-9A-Z]{16}", r"(?i)aws_secret_access_key", r"(?i)session_token", r"PRIVATE KEY",
                    r"(?i)x-amz-security-token", r"(?i)bearer ", r"(?i)api[_-]?key"):
        assert re.search(pattern, script) is None, pattern
    assert "${" not in script.replace("${", "", 0) or "$${" not in script


def test_bootstrap_does_not_leave_unescaped_terraform_interpolation():
    source = TEMPLATE.read_text()
    assert "%{" not in source
    shell_expansions = re.findall(r"(?<!\$)\$\{([^}]*)\}", source)
    assert set(shell_expansions) <= set(VALUES), f"bash parameter expansions must be written as $${{...}}: {set(shell_expansions) - set(VALUES)}"
