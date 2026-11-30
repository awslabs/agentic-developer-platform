#!/usr/bin/env python3
"""Plan/converge only the existing Omnibus registry; never create credentials.

The canonical installer transports this file and its reviewed template. A saved
host plan binds the exact pre-change bytes. Failed reconfiguration is retained
for inspection, never followed by credential, repository or worker operations.
"""

import argparse
import base64
import hashlib
import fcntl
import json
import os
from pathlib import Path
import re
import subprocess
import time
import urllib.error
import urllib.request
from urllib.parse import quote, urlencode, urlsplit

INCLUDE = "from_file '/etc/gitlab/adp-container-registry.rb'"
STORAGE = "/var/opt/gitlab/gitlab-rails/shared/registry"
IDENTITY_FILES = (
    "etc/gitlab/gitlab-secrets.json",
    "opt/gitlab/embedded/service/gitlab-rails/config/adp-sso.json",
    "opt/gitlab/embedded/service/gitlab-rails/config/initializers/adp_jwt_validation.rb",
    "opt/gitlab/embedded/service/gitlab-rails/config/initializers/adp_cli_oauth.rb",
)


def require(condition, message):
    if not condition:
        raise ValueError(message)


def digest(data):
    return hashlib.sha256(data).hexdigest()


def render(template, portal_url):
    url = urlsplit(portal_url)
    require(url.scheme == "https" and url.hostname and url.netloc == url.hostname
            and url.path in {"", "/"} and not url.query and not url.fragment
            and re.fullmatch(r"[a-z0-9]+\.cloudfront\.net", url.hostname),
            "Registry maintenance requires the original CloudFront HTTPS hostname")
    require(template.count("${registry_host}") == 1, "Registry template identity is invalid")
    return template.replace("${registry_host}", url.hostname).encode()


def configuration(main, fragment, desired, portal_url):
    source = main.decode()
    includes = [line.strip() for line in source.splitlines() if re.match(r"\s*from_file\b", line)]
    require(includes in ([], [INCLUDE]), "Unowned or duplicate GitLab config include; reconcile it first")
    require((fragment is not None) == bool(includes), "Registry fragment/include ownership differs")
    if fragment is not None:
        require(fragment == desired, "Installed registry fragment differs; review its existing configuration")
    # Existing non-registry settings, including health/SSO, remain byte-identical.
    require(not re.search(r"(?m)^\s*(registry_external_url\b|registry\s*\[|registry_nginx\s*\[|gitlab_rails\s*\[\s*['\"]registry_)", source),
            "Existing registry settings are externally owned; reconcile before enabling")
    active = "\n".join(line for line in source.splitlines() if not line.lstrip().startswith("#"))
    require(not re.search(r"\blocation\s+(?:(?:=|\^~|~\*?)\s+)?[\"']?/(?:gitlab/)?v2(?:[/\s\"'{]|$)", active),
            "Existing /v2 proxy configuration must be reconciled")
    urls = re.findall(r"(?m)^external_url\s+['\"]([^'\"]+)['\"]\s*$", source)
    require(urls == [portal_url.rstrip("/") + "/gitlab"], "Original GitLab external URL differs")
    return main if includes else main + (b"" if main.endswith(b"\n") else b"\n") + b"\n" + INCLUDE.encode() + b"\n"


def render_backup(template, bucket):
    require(re.fullmatch(r"[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]", bucket or ""), "Original backup bucket is invalid")
    require(template.count("${bucket_name}") == 1, "Backup template identity differs")
    return template.replace("${bucket_name}", bucket).replace("$${", "${").encode()


def backup_configuration(original, template, bucket):
    desired = render_backup(template, bucket)
    # The older canonical script differs only in this scheduler comment. Keep
    # it and the heredoc's extra final newline byte-for-byte while adding the
    # required config artifact backup. No arbitrary host script is accepted.
    comment = b"# Installed by Terraform; invoked by the configured SSM maintenance window."
    old_comment = b"# Installed by Terraform; runs daily via cron at 02:00 UTC."
    for version in (desired, desired.replace(comment, old_comment)):
        for suffix in (b"", b"\n"):
            after = version + suffix
            before = re.sub(rb"# ADP_REGISTRY_CONFIG_BACKUP_BEGIN\n.*?# ADP_REGISTRY_CONFIG_BACKUP_END\n\n", b"", after, flags=re.S)
            if original in (before, after):
                return after
    raise ValueError("Installed backup script differs from canonical source; reconcile it first")


def plan(root, template, portal_url, version, backup_template, backup_bucket, registry_url):
    actual = subprocess.check_output(["dpkg-query", "-W", "-f=${Version}", "gitlab-ce"], text=True).strip()
    require(actual == version, "Registry maintenance cannot change the installed GitLab version")
    main_path, fragment_path = root / "etc/gitlab/gitlab.rb", root / "etc/gitlab/adp-container-registry.rb"
    require(main_path.is_file() and not main_path.is_symlink() and not fragment_path.is_symlink(), "GitLab configuration paths are not regular files")
    main = main_path.read_bytes()
    fragment = fragment_path.read_bytes() if fragment_path.exists() else None
    render("${registry_host}", portal_url)
    desired = render(template, registry_url)
    after = configuration(main, fragment, desired, portal_url)
    backup_path = root / "opt/gitlab-backup/backup.sh"
    require(backup_path.is_file() and not backup_path.is_symlink(), "Original managed backup script is missing")
    original_backup = backup_path.read_bytes()
    desired_backup = backup_configuration(original_backup, backup_template, backup_bucket)
    return {"version": version, "portal_url": portal_url.rstrip("/"), "main_before_sha256": digest(main),
            "fragment_before_sha256": digest(fragment) if fragment is not None else None,
            "main_after_sha256": digest(after), "fragment_after_sha256": digest(desired),
            "template_sha256": digest(template.encode()), "registry_url": registry_url.rstrip("/"),
            "identity_files_sha256": {name: digest((root / name).read_bytes()) for name in IDENTITY_FILES},
            "backup_bucket": backup_bucket, "backup_before_sha256": digest(original_backup),
            "backup_after_sha256": digest(desired_backup), "backup_mode": backup_path.stat().st_mode & 0o777,
            "token_realm": portal_url.rstrip("/") + "/gitlab/jwt/auth", "storage_path": STORAGE,
            "change_required": main != after or fragment != desired or original_backup != desired_backup,
            "credential_operations": 0, "repository_operations": 0}


def retained(before, after):
    return all(key in after and (retained(value, after[key]) if isinstance(value, dict)
                                and isinstance(after[key], dict) else value == after[key]) for key, value in before.items())


def write_private(path, value):
    temporary = path.with_suffix(path.suffix + ".tmp")
    with temporary.open("wb") as handle:
        os.fchmod(handle.fileno(), 0o600)
        handle.write(value)
    temporary.replace(path)


def apply(root, template, selected, backup_template):
    # The host lock protects against a second work directory/operator. A failed
    # journal is intentionally not retried implicitly by a later fresh plan.
    with (root / "var/opt/gitlab/adp-container-registry.lock").open("a+") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        receipt_path = root / "var/opt/gitlab/adp-container-registry-receipt.json"
        if receipt_path.exists():
            previous = json.loads(receipt_path.read_text())
            require(previous.get("status") == "configured",
                    "Previous registry reconfiguration is incomplete; reconcile its retained receipt before continuing")
        return apply_locked(root, template, selected, backup_template)


def apply_locked(root, template, selected, backup_template):
    observed = plan(root, template, selected["portal_url"], selected["version"], backup_template, selected["backup_bucket"], selected["registry_url"])
    require(observed == selected, "Host changed since registry planning; regenerate and review the plan")
    if not observed["change_required"]:
        return {"status": "unchanged", "plan": observed}
    main_path = root / "etc/gitlab/gitlab.rb"
    fragment_path = root / "etc/gitlab/adp-container-registry.rb"
    secrets_path = root / "etc/gitlab/gitlab-secrets.json"
    original_secrets = json.loads(secrets_path.read_text())
    original_main = main_path.read_bytes()
    desired = render(template, selected["registry_url"])
    after = configuration(original_main, fragment_path.read_bytes() if fragment_path.exists() else None, desired, selected["portal_url"])
    backup_path = root / "opt/gitlab-backup/backup.sh"
    desired_backup = backup_configuration(backup_path.read_bytes(), backup_template, selected["backup_bucket"])
    receipt_path = root / "var/opt/gitlab/adp-container-registry-receipt.json"
    receipt = {"status": "reconfigure_started", "plan": selected}
    write_private(receipt_path, json.dumps(receipt).encode())
    write_private(main_path.with_name("gitlab.rb.adp-registry-before"), original_main)
    write_private(backup_path.with_name("backup.sh.adp-registry-before"), backup_path.read_bytes())
    write_private(backup_path, desired_backup)
    backup_path.chmod(selected["backup_mode"])
    write_private(fragment_path, desired)
    write_private(main_path, after)
    try:
        log_path = root / "var/log/adp-gitlab-container-registry.log"
        with log_path.open("wb") as log:
            os.fchmod(log.fileno(), 0o600)
            subprocess.run(["gitlab-ctl", "reconfigure"], stdout=log, stderr=subprocess.STDOUT, check=True)
        require(retained(original_secrets, json.loads(secrets_path.read_text())), "An existing GitLab secret changed during reconfiguration")
        require(main_path.read_bytes() == after and fragment_path.read_bytes() == desired, "Registry config changed during reconfiguration")
        require(backup_path.read_bytes() == desired_backup and backup_path.stat().st_mode & 0o777 == selected["backup_mode"], "Registry backup script changed during reconfiguration")
        require(all(digest((root / name).read_bytes()) == value for name, value in selected["identity_files_sha256"].items() if name != "etc/gitlab/gitlab-secrets.json"),
                "Existing SSO or CLI configuration changed during reconfiguration")
        receipt.update(status="configured", existing_secret_values_preserved=True, existing_configuration_preserved=True)
    except Exception:
        receipt["status"] = "reconfigure_incomplete"
        write_private(receipt_path, json.dumps(receipt).encode())
        raise
    write_private(receipt_path, json.dumps(receipt).encode())
    return receipt


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


def response(opener, request, *, timeout=30):
    try:
        return opener.open(request, timeout=timeout)
    except urllib.error.HTTPError as error:
        return error


def ready_read(opener, request, deadline):
    """Wait only for transient startup failures; never retry a write or auth failure."""
    require(request.get_method() in {"GET", "HEAD"}, "Registry readiness may only repeat reads")
    last_failure = "startup deadline"
    while True:
        remaining = deadline - time.monotonic()
        require(remaining > 0, f"Registry startup readiness timed out ({last_failure})")
        try:
            value = response(opener, request, timeout=min(30, remaining))
        except (urllib.error.URLError, ConnectionRefusedError, ConnectionResetError, TimeoutError) as error:
            reason = error.reason if isinstance(error, urllib.error.URLError) else error
            if not isinstance(reason, (ConnectionRefusedError, ConnectionResetError, TimeoutError)):
                raise
            last_failure = type(reason).__name__
        else:
            if value.status not in {502, 503, 504}:
                return value
            last_failure = f"HTTP {value.status}"
            value.close()
        remaining = deadline - time.monotonic()
        require(remaining > 0, f"Registry startup readiness timed out ({last_failure})")
        time.sleep(min(2, remaining))


def verify(portal_url, environment, region, repository, registry_url):
    """Challenge, read-scoped authentication, and denied nonexistent-target deletes."""
    import boto3

    render("${registry_host}", portal_url)
    render("${registry_host}", registry_url)
    require(re.fullmatch(r"[a-zA-Z0-9_.-]+(?:/[a-zA-Z0-9_.-]+)+", repository)
            and all(part not in {".", ".."} for part in repository.split("/")), "An exact existing GitLab repository path is required")
    opener = urllib.request.build_opener(NoRedirect)
    # Omnibus reconfigure can finish before restarted Puma accepts requests.
    # One shared bound covers all reads; ownership/auth assertions below stay
    # immediate, and the two denied DELETE probes are never retried.
    deadline = time.monotonic() + 180
    registry_base = registry_url.rstrip("/")
    registry_url = registry_base + "/v2/"
    with ready_read(opener, urllib.request.Request(registry_url), deadline) as value:
        require(value.status == 401, "Registry must challenge anonymous access; routing is not ready")
        challenge = value.headers.get("WWW-Authenticate", "")
        require(value.headers.get("Docker-Distribution-Api-Version") == "registry/2.0"
                and f'realm="{portal_url.rstrip("/")}/gitlab/jwt/auth"' in challenge
                and 'service="container_registry"' in challenge, "Registry token authentication differs")
    # Reuse the normal host reconciler credential only for GETs. No PAT create,
    # rotation, repository upload, scope changes or token storage occurs here.
    token = boto3.client("secretsmanager", region_name=region).get_secret_value(SecretId=f"adp/{environment}/gitlab-admin-token")["SecretString"]
    with ready_read(opener, urllib.request.Request(portal_url.rstrip("/") + "/gitlab/api/v4/user", headers={"PRIVATE-TOKEN": token}), deadline) as value:
        require(value.status == 200, "Existing reconciler credential read failed")
        user = json.load(value)
        require(user.get("username") == "adp-home-reconciler" and user.get("is_admin") is True,
                "Existing reconciler credential identity differs")
    with ready_read(opener, urllib.request.Request(portal_url.rstrip("/") + "/gitlab/api/v4/projects/" + quote(repository, safe=""), headers={"PRIVATE-TOKEN": token}), deadline) as value:
        require(value.status == 200, "Selected repository does not exist or is not readable")
        project = json.load(value)
        require(project.get("path_with_namespace") == repository
                and project.get("container_registry_image_prefix") == urlsplit(registry_base).hostname + "/" + repository,
                "Repository registry binding differs")
    auth = base64.b64encode(("adp-home-reconciler:" + token).encode()).decode()
    realm = portal_url.rstrip("/") + "/gitlab/jwt/auth?" + urlencode({"service": "container_registry", "scope": "repository:" + repository + ":pull"})
    with ready_read(opener, urllib.request.Request(realm, headers={"Authorization": "Basic " + auth}), deadline) as value:
        require(value.status == 200, "Registry token authentication is not ready")
        bearer = json.load(value).get("token")
        require(isinstance(bearer, str) and bearer, "Registry did not return a session token")
    with ready_read(opener, urllib.request.Request(registry_url, headers={"Authorization": "Bearer " + bearer}), deadline) as value:
        require(value.status == 200 and value.headers.get("Docker-Distribution-Api-Version") == "registry/2.0", "Authenticated registry read did not succeed")
    with ready_read(opener, urllib.request.Request(registry_base + "/v2/" + repository + "/tags/list", headers={"Authorization": "Bearer " + bearer}), deadline) as value:
        read_status = value.status
        data = json.load(value)
        require((read_status == 200 and data.get("name") == repository)
                or (read_status == 404 and [e.get("code") for e in data.get("errors", [])] == ["NAME_UNKNOWN"]),
                "Authenticated repository read failed")
    # A nonexistent all-zero digest cannot delete an existing image. Both
    # anonymous and pull-only requests must fail authorization before lookup.
    missing_manifest = registry_base + "/v2/" + repository + "/manifests/sha256:" + "0" * 64
    for headers in ({}, {"Authorization": "Bearer " + bearer}):
        with response(opener, urllib.request.Request(missing_manifest, headers=headers, method="DELETE")) as value:
            require(value.status == 401, "Registry failed to deny a write without push authority")
    return {"status": "verified", "anonymous_status": 401, "authenticated_status": 200,
            "scoped_repository_read_status": read_status, "anonymous_write_status": 401,
            "pull_token_write_status": 401, "credential_operations": 0, "image_writes": 0}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--action", choices=["plan", "apply", "verify"], required=True)
    parser.add_argument("--portal-url", required=True)
    parser.add_argument("--registry-url", required=True)
    parser.add_argument("--version", required=True)
    parser.add_argument("--template", type=Path, required=True)
    parser.add_argument("--backup-template", type=Path, required=True)
    parser.add_argument("--backup-bucket", required=True)
    parser.add_argument("--plan", type=Path)
    parser.add_argument("--environment", choices=["dev", "test", "prod"])
    parser.add_argument("--region")
    parser.add_argument("--repository")
    args = parser.parse_args()
    try:
        template = args.template.read_text()
        backup_template = args.backup_template.read_text()
        render(template, args.portal_url)
        if args.action == "plan":
            result = plan(Path("/"), template, args.portal_url, args.version, backup_template, args.backup_bucket, args.registry_url)
        elif args.action == "apply":
            require(args.plan is not None, "A fresh reviewed host plan is required")
            selected = json.loads(args.plan.read_text())
            require(selected["portal_url"] == args.portal_url and selected["version"] == args.version and selected["registry_url"] == args.registry_url, "Selected host plan target differs")
            require(selected["backup_bucket"] == args.backup_bucket, "Selected backup bucket differs")
            result = apply(Path("/"), template, selected, backup_template)
        else:
            require(args.environment and args.region and args.repository, "Verification needs the original environment, region and repository")
            result = verify(args.portal_url, args.environment, args.region, args.repository, args.registry_url)
        print(json.dumps(result))
    except Exception as error:
        # Provider failures may contain headers. Print only our safe validation
        # messages; retain reconfiguration details in the host's root-only log.
        print(json.dumps({"status": "failed", "reason": str(error) if isinstance(error, ValueError) else type(error).__name__}))
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()
