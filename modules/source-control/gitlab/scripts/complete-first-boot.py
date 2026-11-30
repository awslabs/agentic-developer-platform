#!/usr/bin/env python3
"""Verify a completed installation or recover the known initial package failure.

This is deliberately not a generic cloud-init retry. A retained successful
installation is verified without replay; an unrelated first-boot failure must
not enter package-hook recovery.
"""

import argparse
import gzip
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess


class RecoveryError(RuntimeError):
    pass


def require(condition, message):
    if not condition:
        raise RecoveryError(message)


def sha256(value):
    return hashlib.sha256(value).hexdigest()


def save(path, value):
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(value, sort_keys=True, indent=2) + "\n")
    temporary.chmod(0o600)
    temporary.replace(path)


def errors(value):
    result = []
    if isinstance(value, dict):
        for key, item in value.items():
            if key == "errors" and isinstance(item, list):
                result.extend(str(error) for error in item)
            elif key != "recoverable_errors":
                result.extend(errors(item))
    elif isinstance(value, list):
        for item in value:
            result.extend(errors(item))
    return sorted(set(result))


def preserves(before, after):
    if isinstance(before, dict):
        return isinstance(after, dict) and all(key in after and preserves(value, after[key]) for key, value in before.items())
    return before == after


def retained_configuration(root, portal_url):
    """Check the installed serving contract, not a new first-boot script's hash.

    First boot is immutable history. Normal same-package maintenance converges
    the selected browser/CLI handlers separately; it must not replay package
    installation just because those artifacts or backup templates changed.
    """
    config = root / "etc/gitlab/gitlab.rb"
    require(config.is_file() and not config.is_symlink(), "Retained GitLab configuration is missing or indirect")
    source = config.read_text()
    expected = {
        "external_url": portal_url.rstrip("/") + "/gitlab",
        "gitlab_rails['relative_url_root']": "/gitlab",
        "nginx['relative_url_root']": "/gitlab",
        "nginx['listen_port']": 80,
        "nginx['listen_https']": False,
        "letsencrypt['enable']": False,
    }
    for name, value in expected.items():
        key = re.escape(name).replace("'", "['\"]")
        separator = r"\s+" if name == "external_url" else r"\s*=\s*"
        expressions = re.findall(r"(?m)^\s*" + key + separator + r"([^\n]+)$", source)
        if isinstance(value, str):
            accepted = {json.dumps(value), "'" + value + "'"}
        else:
            accepted = {json.dumps(value)}
        # Older recovery scripts appended the same serving settings twice.
        # Keep those bytes; identical assignments do not change the contract.
        require(bool(expressions) and all(expression.strip() in accepted for expression in expressions),
                "Retained GitLab serving configuration differs from the selected portal/HTTP path")


def retained_secrets(root, *, recovered):
    current = root / "etc/gitlab/gitlab-secrets.json"
    require(current.is_file() and not current.is_symlink(), "Retained GitLab secrets are missing or indirect")
    value = json.loads(current.read_text())
    require(isinstance(value, dict) and bool(value), "Retained GitLab secrets are invalid")
    if recovered:
        baseline = root / "var/lib/adp-gitlab/gitlab-secrets.before-package-recovery.json"
        require(baseline.is_file() and not baseline.is_symlink(), "Completed recovery lacks its retained-secret baseline")
        before = json.loads(baseline.read_text())
        require(isinstance(before, dict) and bool(before) and preserves(before, value),
                "An existing GitLab secret changed after completed recovery; stop for review")


def complete(bootstrap, expected_sha256, version, portal_url, instance_id, *, root=Path("/"), run=subprocess.run):
    def path(value):
        return root / value.lstrip("/")
    def package():
        result = run(["dpkg-query", "-W", "-f=${db:Status-Abbrev}\t${Version}", "gitlab-ce"], capture_output=True, text=True)
        require(result.returncode == 0, "Expected GitLab package is not installed; first-boot recovery refused")
        parts = result.stdout.strip().split("\t")
        require(len(parts) == 2 and parts[1] == version, "Installed GitLab package differs from the selected bootstrap")
        return parts[0].strip()
    def installed():
        marker = path("/var/log/gitlab-install.log")
        return marker.is_file() and version in marker.read_text()

    source = Path(bootstrap).read_bytes()
    require(sha256(source) == expected_sha256, "Selected first-boot source hash does not match Terraform")
    result = run(["cloud-init", "status", "--wait", "--format", "json"], capture_output=True, text=True)
    state = json.loads(result.stdout)
    cached = path("/var/lib/cloud/instance/user-data.txt").read_bytes()
    if cached.startswith(b"\x1f\x8b"):
        cached = gzip.decompress(cached)
    receipt_path = path("/var/lib/adp-gitlab/first-boot.json")
    failure = errors(state)
    error_sha = sha256(json.dumps(failure, sort_keys=True).encode())
    fresh_done = result.returncode == 0 and state.get("status") == "done" and not failure
    original_failure = (result.returncode == 1 and state.get("status") == "error" and failure and
                        all("scripts_user" in item and "Runparts: 1 failures (part-001) in 1 attempted commands" in item for item in failure))
    previous = json.loads(receipt_path.read_text()) if receipt_path.is_file() else None
    if previous and previous.get("status") == "complete":
        recovered = previous.get("method") == "package-hook-recovery"
        historical_source = previous.get("bootstrap_sha256", "")
        require(isinstance(historical_source, str) and re.fullmatch(r"[a-f0-9]{64}", historical_source) and
                previous.get("package_version") == version and previous.get("instance_id") == instance_id,
                "Completed installation does not match this host and package")
        if recovered:
            require(previous.get("original_bootstrap_sha256") == sha256(cached) and previous.get("retained_secret_values_preserved") is True and
                    (fresh_done or (original_failure and previous.get("cloud_init_error_sha256") == error_sha)),
                    "Completed recovery does not match this host and original failure")
        else:
            require(previous.get("method") == "cloud-init" and fresh_done and historical_source == sha256(cached),
                    "Completed installation does not match its original cloud-init history")
        require(package() == "ii" and installed(), "Previously completed installation is no longer healthy")
        retained_secrets(root, recovered=recovered)
        retained_configuration(root, portal_url)
        # Reboots may report done without changing immutable birth user-data.
        # The receipt proves the historical installation, not execution of the
        # current release's first-boot script. Preserve it byte-for-byte and let
        # the canonical handler/configuration stages do same-package updates.
        return
    if fresh_done:
        require(sha256(cached) == expected_sha256, "Completed cloud-init used different bootstrap source; a reviewed host update is required")
        require(package() == "ii" and installed(), "Cloud-init completed without a fully configured GitLab installation")
        retained_secrets(root, recovered=False)
        retained_configuration(root, portal_url)
        save(receipt_path, {"status": "complete", "method": "cloud-init", "bootstrap_sha256": expected_sha256, "package_version": version, "instance_id": instance_id})
        return

    require(original_failure,
            "Cloud-init failure is outside the supported initial package-hook recovery")

    require(not path("/var/log/gitlab-install.log").exists(), "An existing GitLab install marker must not enter initial-package recovery")
    old_line = f'EXTERNAL_URL="{portal_url.rstrip("/")}/gitlab" apt-get install -y gitlab-ce=\'{version}\''
    old_source = cached.decode()
    require(old_line in old_source and "letsencrypt['enable'] = false" in old_source and
            old_source.index(old_line) < old_source.index("letsencrypt['enable'] = false"),
            "Original first-boot source does not match the known package-hook ordering failure")
    log = path("/var/log/cloud-init-output.log").read_text(errors="replace")
    expected_certificate = "letsencrypt_certificate[" + portal_url.removeprefix("https://").rstrip("/") + "]"
    require(any(expected_certificate in line and "acme_certificate[" in line and "Validation failed" in line for line in log.splitlines()),
            "The original package-hook failure is not the expected CloudFront ACME failure")
    status = package()
    if previous:
        require(previous.get("method") == "package-hook-recovery" and previous.get("status") in {"running", "failed"} and
                previous.get("package_version") == version and previous.get("instance_id") == instance_id and previous.get("cloud_init_error_sha256") == error_sha and
                previous.get("original_bootstrap_sha256") == sha256(cached) and
                previous.get("retained_secret_values_preserved") is not False and status in {"iF", "ii"},
                "Interrupted recovery does not match the retained first-boot failure")
        # Retain earlier selected-source attempts rather than rewriting history.
        previous_path = receipt_path.with_name("first-boot-" + sha256(receipt_path.read_bytes()) + ".json")
        if not previous_path.exists():
            shutil.copy2(receipt_path, previous_path)
    else:
        require(status == "iF", "Only the known half-configured first package installation can be recovered")

    secrets_path = path("/etc/gitlab/gitlab-secrets.json")
    require(secrets_path.is_file(), "Expected retained GitLab secrets are missing; recovery refused")
    secrets_backup = path("/var/lib/adp-gitlab/gitlab-secrets.before-package-recovery.json")
    secrets_backup.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    if previous:
        require(secrets_backup.is_file(), "Interrupted recovery lacks its retained-secret baseline")
        original_secrets = json.loads(secrets_backup.read_text())
        require(preserves(original_secrets, json.loads(secrets_path.read_text())), "An existing secret changed during interrupted recovery; stop for review")
    else:
        require(not secrets_backup.exists(), "Unowned earlier recovery baseline exists; stop for review")
        original_secrets = json.loads(secrets_path.read_text())
        shutil.copy2(secrets_path, secrets_backup)
        secrets_backup.chmod(0o600)
    config = path("/etc/gitlab/gitlab.rb")
    backup = path("/var/lib/adp-gitlab/gitlab.rb.before-package-recovery")
    backup.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    if not backup.exists():
        shutil.copy2(config, backup)
        backup.chmod(0o600)
    receipt = {"status": "running", "method": "package-hook-recovery", "bootstrap_sha256": expected_sha256,
               "original_bootstrap_sha256": sha256(cached), "cloud_init_error_sha256": error_sha,
               "package_version": version, "instance_id": instance_id}
    save(receipt_path, receipt)
    result = run(["bash", str(bootstrap), "--complete-initial-package"])
    retained = preserves(original_secrets, json.loads(secrets_path.read_text()))
    receipt.update(status="failed", retained_secret_values_preserved=retained)
    save(receipt_path, receipt)
    require(retained, "GitLab bootstrap changed an existing secret value; stop for reviewed recovery")
    require(result.returncode == 0 and package() == "ii" and installed(), "Selected canonical bootstrap did not complete; retain the private host log")
    receipt["status"] = "complete"
    save(receipt_path, receipt)
    print("Selected canonical first-boot recovery completed; existing secret values preserved.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bootstrap", required=True, type=Path)
    parser.add_argument("--sha256", required=True)
    parser.add_argument("--version", required=True)
    parser.add_argument("--portal-url", required=True)
    parser.add_argument("--instance-id", required=True)
    args = parser.parse_args()
    try:
        os.umask(0o077)
        complete(args.bootstrap, args.sha256, args.version, args.portal_url, args.instance_id)
    except RecoveryError as error:
        raise SystemExit(str(error)) from None
