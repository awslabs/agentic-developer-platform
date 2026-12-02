#!/usr/bin/env python3
"""Install ADP-provided skills without replacing user-owned directories."""

import argparse
import contextlib
import fcntl
import hashlib
import http.client
import io
import json
import os
import re
import shutil
import sys
import tarfile
import tempfile
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

SOURCE = "adp-cli"
# Older Crew installers only replace SOURCE. A refreshed skill must survive the
# next login, even before that box's pinned CLI has been upgraded.
REFRESH_SOURCE = "adp-skills"
MAX_ARCHIVE = 1024 * 1024
MAX_EXPANDED = 4 * MAX_ARCHIVE


# Byproducts a client creates by merely running the skill (Python bytecode caches
# from scripts/plan_writer.py and scripts/publish.py). They are not user edits, so
# they must neither change the fingerprint nor be copied into a client directory;
# otherwise one run of the skill would block every later update as "modified".
BYPRODUCT_DIRS = ("__pycache__",)
BYPRODUCT_SUFFIXES = (".pyc", ".pyo")
IGNORE_BYPRODUCTS = shutil.ignore_patterns(*BYPRODUCT_DIRS, *("*" + suffix for suffix in BYPRODUCT_SUFFIXES))


def byproduct(path, root):
    relative = path.relative_to(root)
    return any(part in BYPRODUCT_DIRS for part in relative.parts) or path.suffix in BYPRODUCT_SUFFIXES


def fingerprint(directory):
    digest = hashlib.sha256()
    for path in sorted(directory.rglob("*")):
        if path.is_file() and path.name != ".adp-provenance.json" and not byproduct(path, directory):
            digest.update(path.relative_to(directory).as_posix().encode() + b"\0")
            digest.update(path.read_bytes())
    return digest.hexdigest()


def unchanged(directory, sha256):
    if directory.is_symlink() or any(path.is_symlink() for path in directory.rglob("*")):
        return False
    return sha256 == fingerprint(directory)


def sync(client, source, home, *, refreshed=False):
    manifest = json.loads((source / "MANIFEST.json").read_text())
    if not isinstance(manifest.get("version"), str) or not manifest["version"]:
        raise ValueError("skills manifest is missing a version")
    if not isinstance(manifest.get("skills"), list):
        raise ValueError("skills manifest is missing its skills list")
    destination = home / (".claude" if client == "claude-code" else ".codex") / "skills"
    installed = 0
    for item in manifest["skills"]:
        name = item.get("name")
        if not isinstance(name, str) or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_-]*", name):
            raise ValueError("invalid skills manifest name")
        if client not in item.get("clients", []):
            continue
        skill = source / name
        if not (skill / "SKILL.md").is_file():
            raise ValueError(f"missing skill: {name}")
        target = destination / name
        if target.is_symlink() or target.exists():
            marker = target / ".adp-provenance.json" if target.is_dir() else None
            try:
                provenance = json.loads(marker.read_text()) if marker else {}
            except (OSError, ValueError):
                provenance = {}
            if provenance.get("source") not in (SOURCE, REFRESH_SOURCE) or not unchanged(target, provenance.get("sha256")):
                print(f"[WARN] Refusing unmarked or modified skill directory: {target}", file=sys.stderr)
                continue
            if provenance.get("source") == REFRESH_SOURCE and not refreshed:
                continue  # Bundled seeding must never downgrade an independent refresh.
            if (provenance.get("version") == manifest["version"] and fingerprint(skill) == provenance["sha256"]
                    and (not refreshed or provenance.get("bundle") == str(source.resolve()))):
                continue
        destination.mkdir(parents=True, exist_ok=True)
        staging = Path(tempfile.mkdtemp(prefix=f".adp-{name}-", dir=destination))
        backup = None
        try:
            shutil.copytree(skill, staging, dirs_exist_ok=True, ignore=IGNORE_BYPRODUCTS)
            (staging / ".adp-provenance.json").write_text(json.dumps({
                "source": REFRESH_SOURCE if refreshed else SOURCE,
                "version": manifest["version"], "sha256": fingerprint(staging),
                **({"bundle": str(source.resolve())} if refreshed else {}),
            }) + "\n")
            if target.exists():
                backup = Path(tempfile.mkdtemp(prefix=f".adp-{name}-old-", dir=destination))
                backup.rmdir()
                target.rename(backup)
            staging.rename(target)
            installed += 1
        finally:
            if backup and backup.exists():
                if not target.exists():
                    backup.rename(target)
                else:
                    shutil.rmtree(backup)
            if staging.exists():
                shutil.rmtree(staging)
    print(f"[OK] Installed {installed} ADP skills for {client}.", file=sys.stderr)


def remove(home):
    removed = 0
    for client in (".claude", ".codex"):
        directory = home / client / "skills"
        if not directory.is_dir():
            continue
        for target in directory.iterdir():
            if target.is_symlink() or not target.is_dir():
                continue
            marker = target / ".adp-provenance.json"
            if not marker.is_file():
                continue
            try:
                provenance = json.loads(marker.read_text())
            except (OSError, ValueError):
                continue
            if provenance.get("source") not in (SOURCE, REFRESH_SOURCE):
                continue
            if not unchanged(target, provenance.get("sha256")):
                print(f"[WARN] Preserving modified ADP skill directory: {target}", file=sys.stderr)
                continue
            shutil.rmtree(target)
            removed += 1
    print(f"[OK] Removed {removed} ADP skills.", file=sys.stderr)


def gateway_url(value):
    """Public artifact origin; never accept credentials or downgrade TLS."""
    parsed = urllib.parse.urlsplit(value)
    local = parsed.hostname in ("localhost", "127.0.0.1", "::1")
    if (not parsed.hostname or (parsed.scheme != "https" and not (parsed.scheme == "http" and local))
            or parsed.username or parsed.password or parsed.query or parsed.fragment
            or any(character.isspace() for character in value)):
        raise ValueError("skills Gateway must be an HTTPS URL without credentials, query or fragment")
    base = value.rstrip("/")
    return base if parsed.path.rstrip("/").endswith("/api") else base + "/api"


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise ValueError("skills download redirected; check the configured Gateway")


def download(url, limit):
    # These routes are public. Do not reuse the authenticated API transport.
    with urllib.request.build_opener(NoRedirect()).open(url, timeout=8) as response:
        body = response.read(limit + 1)
    if len(body) > limit:
        raise ValueError("skills download exceeds size limit")
    return body


def unpack(archive, checksum, destination):
    """Verify the entire archive before it can become an installation source."""
    match = re.fullmatch(r"([0-9a-f]{64})(?:  adp-skills\.tar\.gz)?", checksum.strip())
    if not match or hashlib.sha256(archive).hexdigest() != match[1]:
        raise ValueError("skills archive checksum mismatch")
    if len(archive) > MAX_ARCHIVE:
        raise ValueError("skills archive exceeds 1 MiB")
    seen, size, count = set(), 0, 0
    with tarfile.open(fileobj=io.BytesIO(archive), mode="r:gz") as contents:
        for member in contents:
            parts = member.name.split("/")
            if member.isdir() and parts[-1] == "":
                parts.pop()
            if not parts or any(part in ("", ".", "..") for part in parts):
                raise ValueError("unsafe skills archive path")
            if parts[0] == "skills":
                parts = parts[1:]
            count += 1
            if count > 4096 or not (member.isdir() or member.isfile()):
                raise ValueError("unsafe skills archive entry")
            relative = Path(*parts)
            if relative in seen:
                raise ValueError("duplicate skills archive destination")
            seen.add(relative)
            if member.isdir():
                continue
            if not parts or ".adp-provenance.json" in parts:
                raise ValueError("unsafe skills archive entry")
            size += member.size
            if size > MAX_EXPANDED:
                raise ValueError("skills archive exceeds unpacked limit")
            target = destination / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            with contents.extractfile(member) as source, target.open("xb") as output:
                shutil.copyfileobj(source, output)
    manifest = json.loads((destination / "MANIFEST.json").read_text())
    if (not isinstance(manifest, dict) or not isinstance(manifest.get("version"), str)
            or not manifest["version"] or not isinstance(manifest.get("skills"), list)):
        raise ValueError("invalid skills archive manifest")
    names = set()
    for skill in manifest["skills"]:
        if not isinstance(skill, dict):
            raise ValueError("invalid skills archive manifest entry")
        name, clients = skill.get("name"), skill.get("clients")
        if (not isinstance(name, str) or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_-]*", name)
                or name in names or not isinstance(clients, list) or not clients
                or any(client not in ("codex", "claude-code") for client in clients)
                or not (destination / name / "SKILL.md").is_file()):
            raise ValueError("invalid skills archive manifest entry")
        names.add(name)
    return match[1]


def cached_bundle(cache, archive, digest):
    # Keep immutable versions: a locally edited skill may still need its original
    # _shared resources. Never repoint it at a different version during refresh.
    with tempfile.TemporaryDirectory(prefix=".stage-", dir=cache) as temporary:
        staging = Path(temporary)
        bundle = staging / "bundle"
        bundle.mkdir()
        unpack(archive, digest, bundle)
        (staging / "archive.tar.gz").write_bytes(archive)
        target = cache / digest
        if target.exists():
            if not unchanged(target / "bundle", fingerprint(bundle)):
                raise ValueError("cached skills bundle was modified; existing skills were preserved")
        else:
            # Rename a child: TemporaryDirectory still owns and cleans its root.
            ready = staging / "ready"
            ready.mkdir()
            bundle.rename(ready / "bundle")
            (staging / "archive.tar.gz").rename(ready / "archive.tar.gz")
            ready.rename(target)
        return target / "bundle"


def refresh(client, gateway, home):
    gateway = gateway_url(gateway)
    cache = home / ".adp/skills-cache" / hashlib.sha256(gateway.encode()).hexdigest()
    cache.mkdir(parents=True, exist_ok=True)
    try:
        checksum = download(gateway + "/cli/adp-skills.tar.gz.sha256", 256).decode("ascii")
        archive = download(gateway + "/cli/adp-skills.tar.gz", MAX_ARCHIVE)
    except (OSError, urllib.error.URLError, http.client.IncompleteRead):
        pointer = cache / "current.json"
        if not pointer.is_file():
            return False
        record = json.loads(pointer.read_text())
        if not isinstance(record, dict):
            raise ValueError("invalid cached skills reference")
        digest = record.get("sha256")
        if record.get("gateway") != gateway or not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest):
            raise ValueError("invalid cached skills reference")
        with (cache / digest / "archive.tar.gz").open("rb") as source:
            archive = source.read(MAX_ARCHIVE + 1)
        bundle = cached_bundle(cache, archive, digest)
        print("[WARN] Gateway unavailable; using verified cached skills.", file=sys.stderr)
    else:
        # A failed verification is an error, not an excuse to install a fallback.
        match = re.fullmatch(r"([0-9a-f]{64})(?:  adp-skills\.tar\.gz)?", checksum.strip())
        if not match:
            raise ValueError("invalid skills archive checksum file")
        digest = match[1]
        bundle = cached_bundle(cache, archive, digest)
        temporary = cache / ".current.json.tmp"
        temporary.write_text(json.dumps({"gateway": gateway, "sha256": digest}) + "\n")
        temporary.replace(cache / "current.json")
        print(f"[OK] Verified published skills ({digest[:12]}).", file=sys.stderr)
    sync(client, bundle, home, refreshed=True)
    return True


def cli_directory():
    adjacent = Path(__file__).resolve().parent
    executable = shutil.which("adp")
    return adjacent if (adjacent / "adp").is_file() or (adjacent / "adp_common.py").is_file() or not executable else Path(executable).resolve().parent


def configured_gateway():
    # The standalone helper also works beside an old pinned Crew CLI. Resolve its
    # owner-session Gateway through that CLI, never through a copied credential.
    sys.path.insert(0, str(cli_directory()))
    sys.dont_write_bytecode = True  # Reading a pinned runtime must not change it.
    try:
        from adp_common import Api, CliError
    except ImportError:
        return None
    try:
        return Api().identity()
    except CliError as error:
        if error.code in ("gateway_not_configured", "authentication_required", "gateway_unavailable"):
            return None
        raise ValueError(str(error)) from None


def bundled_source(home):
    directory = cli_directory()
    candidates = [directory / "skills", directory.parent / "skills" if directory.name == "bin" else directory / "skills",
                  Path(os.environ.get("ADP_HOME") or home / ".adp") / "skills"]
    return next((path for path in candidates if (path / "MANIFEST.json").is_file()), None)


@contextlib.contextmanager
def installation_lock(home):
    directory = home / ".adp/skills-cache"
    directory.mkdir(parents=True, exist_ok=True)
    with (directory / ".lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--client", choices=("claude-code", "codex"))
    parser.add_argument("--source", type=Path)
    parser.add_argument("--refresh", action="store_true", help="download published skills, with verified cache/bundle fallback")
    parser.add_argument("--gateway-url", help="Gateway URL for standalone refresh; otherwise use the installed ADP CLI binding")
    parser.add_argument("--remove", action="store_true")
    parser.add_argument("--home", type=Path, required=True)
    arguments = parser.parse_args()
    if not arguments.remove and (arguments.client is None or (arguments.source is None and not arguments.refresh)):
        parser.error("sync requires --client and either --source or --refresh")
    if arguments.gateway_url and not arguments.refresh:
        parser.error("--gateway-url requires --refresh")
    try:
        with installation_lock(arguments.home):
            if arguments.remove:
                remove(arguments.home)
            else:
                if arguments.refresh:
                    gateway = arguments.gateway_url or configured_gateway()
                    if gateway and refresh(arguments.client, gateway, arguments.home):
                        return
                    print("[WARN] Published skills unavailable; retaining refreshed skills and using bundled skills where needed.", file=sys.stderr)
                source = arguments.source or bundled_source(arguments.home)
                if source and (source / "MANIFEST.json").is_file():
                    sync(arguments.client, source, arguments.home)
                else:
                    print("[WARN] No skills bundle available. Retry setup when the Gateway is available.", file=sys.stderr)
    except (ValueError, OSError, EOFError, tarfile.TarError) as error:
        parser.exit(1, f"ADP skills: {error}\n")


if __name__ == "__main__":
    main()
