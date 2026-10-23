"""Consistent, allowlisted Crew 0.8.0 home archives for an external checkpoint helper."""

from contextlib import closing, nullcontext
import hashlib
import io
import json
import os
from pathlib import Path, PurePosixPath
import shutil
import sqlite3
import stat
import tarfile
import tempfile


CREW_VERSION = "0.8.0"
# Owner-continuity inventory of a Kiro Crew 0.8.0 home (#7202, memory-backup-contract-6930.md).
#
# PARITY INVARIANT: the gateway verifies every archive it is asked to record against its own
# inventory rules (modules/gateway/src/crew/checkpoint_objects.py ``valid_path``: ALLOWED_FILES,
# ALLOWED_TREES, EXCLUDED_NAMES, EXCLUDED_SUFFIXES, ``.kiro`` limited to ``.kiro/sessions/cli``). A path
# this helper keeps that the gateway refuses makes the whole checkpoint "unsafe archive inventory",
# so FILES/TREES here are exactly the gateway's sets and the exclusions are a superset of its.
# Widening what the owner keeps (connections/, decisions/, consent files, .kiro/settings/ ...) is a
# gateway change first, then a matching change here — tests/test_crew_checkpoint.py checks parity.
#
# Decision table for the entries a real home carries (dev 2026-10-21, gen 25 listing). PRESERVE =
# owner data that follows the owner to a new box. EXCLUDE = machine-bound, derived, secret, or
# re-rendered by the box at configure time. UNKNOWN = anything else: skipped and reported in the
# manifest under ``excluded_reasons``, never fatal (#8223 cause 37).
#
#   memory.db, memory_index.db, lessons.jsonl, notifications.jsonl, telemetry_salt   PRESERVE (FILES)
#   workspace/ memory_stores/ sessions/ trust/ members/ artifacts/ uploads/           PRESERVE (TREES)
#   crew-teams/ plan_memory/ skills/ crew-log/ adp-crew-session-map/ .kiro/sessions/cli/ PRESERVE (TREES)
#   .kiro/agents/ (rendered by crew-kirocrew.ts each generation) .kiro/settings/      EXCLUDE (managed)
#   config.json crons.json snapshots/ backup/ backups/                                 EXCLUDE (managed / derived)
#   .adp-host/ .adp/ .kiro_cli_setup_complete .migrations/ .settings_seeds.lock       EXCLUDE (box-bound markers)
#   .claude/ .codex/ (Claude Code / Codex state: transcripts, settings, sessions)      PRESERVE (TREES; #8558)
#   .claude.json .claude/.credentials.json .codex/auth.json .local_secret token_signing.key EXCLUDE (re-rendered / secret)
#   admission_policy.json agent_model_state.json cloud.json cloud_launch_state.json    EXCLUDE (host / machine state)
#   live_target.json *-staging/ auth-store-staging/ aws-control-staging/               EXCLUDE (machine / staging)
#   logs/ gateway.log* diag/ cache/ .cache/ inbound-spool/                             EXCLUDE (logs, caches, spool)
#   kiro_pids* kiro_session_pids* dashboard-*.sock *.lock *.pid *.bak *.prev *.tmp     EXCLUDE (runtime)
#   crewmate_prune_v3_migrated.json file-delivery-consent-pending/                     EXCLUDE (migration marker, transient)
#   connections/ decisions/ cron-history/ crew-panels/ mcp/ appearance-library/ apps/  UNKNOWN (reported; gateway change first)
#   decisions_consent.json file_delivery_consent.json aws_service_consent.json         UNKNOWN (reported; gateway change first)
#   connections_ui_migrated.json autonudge.json computer_use.json                      UNKNOWN (reported; gateway change first)
#   credential_redaction.json config.local.json                                       UNKNOWN (reported; gateway change first)
FILES = frozenset({"memory.db", "memory_index.db", "lessons.jsonl", "notifications.jsonl", "telemetry_salt"})
TREES = frozenset({".kiro", "workspace", "memory_stores", "sessions", "trust", "members", "artifacts", "uploads",
                   "crew-teams", "plan_memory", "skills", "crew-log", "adp-crew-session-map", ".claude", ".codex"})
# The only .kiro sub-tree the gateway accepts; .kiro/agents is box-rendered, everything else is skipped.
KIRO_TREES = frozenset({("sessions", "cli")})
KIRO_MANAGED = frozenset({"agents"})
# .adp-host is the Dev Box host's root-only provisioning marker (restore_crew_host.py): box-bound, never portable.
EXCLUDED_ROOTS = frozenset({"config.json", "crons.json", "snapshots", "backup", "backups", ".adp-host", ".adp",  # .adp: adp mcp ledger (#8380)
                            ".kiro_cli_setup_complete", ".migrations", ".settings_seeds.lock", ".claude.json",
                            ".local_secret", "token_signing.key", "admission_policy.json", "agent_model_state.json",
                            "cloud.json", "cloud_launch_state.json", "live_target.json", "logs", "diag", "cache",
                            ".cache", "inbound-spool", "file-delivery-consent-pending", "crewmate_prune_v3_migrated.json"})
# Claude Code and Codex state is owner continuity and is archived (#8558); only their credential files are not:
# .claude/.credentials.json (Claude Code OAuth), .codex/auth.json (Codex), plus shell credential stores.
EXCLUDED_NAMES = frozenset({"sel_hmac.key", ".env", ".aws", ".ssh", "credentials", "credentials.json", ".credentials.json",
                            "tokens", "agents", ".adp", ".git-credentials", "hosts.yml", "auth.json"})
EXCLUDED_SUFFIXES = ("-wal", "-shm", ".pid", ".lock", ".sock", ".tmp", ".bak", ".prev", "-staging")
EXCLUDED_PREFIXES = ("gateway.log", "kiro_pids", "kiro_session_pids", "dashboard-")
# Reasons recorded in the manifest's ``excluded_reasons`` so an operator can read why a path is absent.
REASON_MANAGED, REASON_SECRET, REASON_RUNTIME, REASON_UNCLASSIFIED = "managed", "secret", "runtime", "unclassified"


class InvalidCheckpoint(ValueError):
    pass


def digest(content):
    return hashlib.sha256(content).hexdigest()


def safe_name(name):
    parts = PurePosixPath(name).parts
    if not parts or any(part in (".", "..") for part in parts) or name.startswith("/") or "\\" in name:
        raise InvalidCheckpoint("unsafe archive path")
    if parts[0] not in FILES | TREES or parts[0] in FILES and len(parts) != 1:
        raise InvalidCheckpoint("unclassified archive path")
    if parts[0] == ".kiro" and not _kiro_owned(parts):
        raise InvalidCheckpoint("unclassified Kiro CLI path")
    if any(part in EXCLUDED_NAMES or part.endswith(EXCLUDED_SUFFIXES) or part.startswith(EXCLUDED_PREFIXES) for part in parts):
        raise InvalidCheckpoint("excluded archive path")
    return parts


def _kiro_owned(parts):
    """True for ``.kiro`` itself, the owner-owned ``.kiro`` sub-trees and their ancestors."""
    tail = tuple(parts[1:])
    return not tail or any(tail[: len(tree)] == tree[: len(tail)] for tree in KIRO_TREES)


def classify(relative):
    """``(keep, reason)`` for one relative path of the home; ``keep`` means it enters the archive."""
    parts = PurePosixPath(relative).parts
    name = parts[-1]
    root = parts[0]
    if root == ".kiro" and len(parts) > 1 and parts[1] in KIRO_MANAGED:
        return False, REASON_MANAGED
    if relative == "token_signing.key" or name in EXCLUDED_NAMES:
        return False, REASON_SECRET
    if root in EXCLUDED_ROOTS:
        return False, REASON_MANAGED
    if name.endswith(EXCLUDED_SUFFIXES) or name.startswith(EXCLUDED_PREFIXES):
        return False, REASON_RUNTIME
    if root not in FILES | TREES or (root in FILES and len(parts) != 1):
        return False, REASON_UNCLASSIFIED
    if root == ".kiro" and not _kiro_owned(parts):
        return False, REASON_UNCLASSIFIED
    return True, None


def read_file(path):
    if path.suffix != ".db":
        return path.read_bytes()
    with tempfile.TemporaryDirectory() as directory:
        destination = Path(directory) / "backup.db"
        with closing(sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True, timeout=5)) as source:
            with closing(sqlite3.connect(destination)) as backup:
                source.backup(backup)
                if backup.execute("PRAGMA quick_check").fetchone()[0] != "ok":
                    raise InvalidCheckpoint("SQLite backup failed integrity check")
        return destination.read_bytes()


def capture(home, archive_path, manifest_path, *, quiesced=False, quiescence=None):
    """Use a caller-held writer pause for handoff; background files are only individually consistent."""
    if quiesced and quiescence is None:
        raise InvalidCheckpoint("final capture requires writer quiescence")
    with quiescence if quiesced else nullcontext():
        return _capture(home, archive_path, manifest_path, quiesced=quiesced)


def _capture(home, archive_path, manifest_path, *, quiesced):
    home = Path(home)
    if home.is_symlink() or not home.is_dir():
        raise InvalidCheckpoint("Crew home unavailable")
    contents, excluded, reasons = {}, [], {}
    for root, directories, names in os.walk(home, followlinks=False):
        for name in sorted(directories + names):
            path = Path(root) / name
            relative = path.relative_to(home).as_posix()
            keep, reason = classify(relative)
            if relative == "token_signing.key":
                # Never lstat-follow or read the dashboard signing key link; skip it unseen.
                excluded.append(relative)
                reasons[relative] = reason
                if name in directories:
                    directories.remove(name)
                continue
            info = path.lstat()
            if not keep:
                # Sockets, fifos and symlinks inside an excluded or unknown entry are skipped with it:
                # a runtime socket (dashboard-5476.sock) must not fail the owner's backup (#8223 cause 37).
                excluded.append(relative)
                reasons[relative] = reason
                if name in directories:
                    directories.remove(name)
                continue
            if stat.S_ISLNK(info.st_mode) or not (stat.S_ISDIR(info.st_mode) or stat.S_ISREG(info.st_mode)):
                raise InvalidCheckpoint("unsafe Crew home entry")
            safe_name(relative)
            if stat.S_ISREG(info.st_mode):
                if info.st_nlink != 1:
                    raise InvalidCheckpoint("hard link in Crew home")
                contents[relative] = read_file(path)
    if not contents:
        raise InvalidCheckpoint("no approved Crew state")
    manifest = {"format": 1, "crew_version": CREW_VERSION, "quiesced": quiesced,
                "files": {name: {"sha256": digest(data), "size": len(data)} for name, data in sorted(contents.items())},
                "excluded": sorted(excluded),
                "excluded_reasons": {name: reasons[name] for name in sorted(reasons)}}
    archive_path, manifest_path = Path(archive_path), Path(manifest_path)
    with tarfile.open(archive_path, "w") as archive:
        for name, data in sorted(contents.items()):
            member = tarfile.TarInfo(name)
            member.mode = 0o600
            member.size = len(data)
            archive.addfile(member, io.BytesIO(data))
    manifest["archive_sha256"] = digest(archive_path.read_bytes())
    manifest_path.write_text(json.dumps(manifest, sort_keys=True), encoding="utf-8")
    return manifest


def restore(home, archive, manifest_bytes, *, archive_sha256, manifest_sha256, crew_version=CREW_VERSION):
    """Validate fetched exact-version contents before atomically exposing a new home."""
    home = Path(home)
    if home.exists() or home.is_symlink():
        raise InvalidCheckpoint("destination already exists")
    if digest(archive) != archive_sha256 or digest(manifest_bytes) != manifest_sha256:
        raise InvalidCheckpoint("object checksum mismatch")
    manifest = json.loads(manifest_bytes)
    if manifest.get("format") != 1 or manifest.get("crew_version") != crew_version:
        raise InvalidCheckpoint("incompatible Crew checkpoint")
    if manifest.get("archive_sha256") != archive_sha256:
        raise InvalidCheckpoint("archive manifest mismatch")
    expected = manifest.get("files")
    if not isinstance(expected, dict) or not expected:
        raise InvalidCheckpoint("empty checkpoint inventory")
    staged = Path(tempfile.mkdtemp(prefix=".crew-restore-", dir=home.parent))
    try:
        seen = set()
        with tarfile.open(fileobj=io.BytesIO(archive), mode="r:") as source:
            for member in source:
                parts = safe_name(member.name)
                if not member.isfile() or member.name in seen or member.name not in expected:
                    raise InvalidCheckpoint("invalid archive member")
                seen.add(member.name)
                data = source.extractfile(member).read()
                if {"sha256": digest(data), "size": len(data)} != expected[member.name]:
                    raise InvalidCheckpoint("file checksum mismatch")
                target = staged.joinpath(*parts)
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(data)
                target.chmod(0o600)
        if seen != set(expected):
            raise InvalidCheckpoint("missing archive member")
        os.rename(staged, home)
    finally:
        if staged.exists():
            shutil.rmtree(staged)


def restore_exact(home, receipt, fetch, *, crew_version=CREW_VERSION):
    """Fetch recorded S3 versions, never the mutable current object or its ETag."""
    objects = []
    for label in ("archive", "manifest"):
        obj = receipt[label]
        if not all(isinstance(obj.get(field), str) and obj[field] for field in ("bucket", "key", "version_id", "sha256")):
            raise InvalidCheckpoint("incomplete versioned object receipt")
        objects.append(fetch(obj["bucket"], obj["key"], obj["version_id"]))
    restore(home, objects[0], objects[1], archive_sha256=receipt["archive"]["sha256"],
            manifest_sha256=receipt["manifest"]["sha256"], crew_version=crew_version)


def restore_empty_mount(mount, receipt, fetch, *, crew_version=CREW_VERSION):
    """Verify a checkpoint on an empty mounted volume before exposing its files."""
    mount = Path(mount)
    if mount.is_symlink() or not mount.is_dir() or any(mount.iterdir()):
        raise InvalidCheckpoint("restore requires an empty mounted home")
    staged_home = mount / ".crew-verified-restore"
    try:
        restore_exact(staged_home, receipt, fetch, crew_version=crew_version)
        for entry in staged_home.iterdir():
            os.rename(entry, mount / entry.name)
        staged_home.rmdir()
        directory_fd = os.open(mount, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
    except Exception:
        if staged_home.is_dir() and not any(entry.name != staged_home.name for entry in mount.iterdir()):
            shutil.rmtree(staged_home)
        raise
