"""Restore sealed campaign inputs across runners using a private, immutable S3 store."""

import argparse
import base64
import hashlib
import json
import os
import re
import stat
from pathlib import Path

import resume_campaign


MAX_SNAPSHOT = 4 * 1024 * 1024
SHA = re.compile(r"[0-9a-f]{40}\Z")
CAMPAIGN = re.compile(r"[A-Za-z0-9_-]{1,80}\Z")
PREFIX = re.compile(r"[A-Za-z0-9_/-]{1,180}\Z")


def _stage(stage, window=None):
    if stage == "initial" and window is None:
        return "initial"
    if stage in ("batch", "window") and type(window) is int and window in range(resume_campaign.WINDOWS):
        return f"{stage}-{window:02}"
    raise ValueError("invalid checkpoint stage or window")


def _names(stage, window=None):
    if stage == "initial":
        return ["launch.json", "frozen.json", "approved-limits.json", "manifest.json"]
    if stage == "batch":
        return [f"window-{window:02}.json"]
    return (_names("initial") + [f"window-{index:02}.json" for index in range(window + 1)] +
            ["checkpoint.json", "report.json"])


def _private_directory(root, campaign_id):
    root = Path(root)
    if (not root.is_absolute() or not CAMPAIGN.fullmatch(campaign_id) or root.is_symlink() or
            not root.is_dir() or root.stat().st_uid != os.getuid() or
            stat.S_IMODE(root.stat().st_mode) & 0o077):
        raise ValueError("private owned campaign root required")
    directory = root / campaign_id
    if directory.is_symlink():
        raise ValueError("campaign directory cannot be a symlink")
    directory.mkdir(mode=0o700, exist_ok=True)
    if directory.stat().st_uid != os.getuid() or stat.S_IMODE(directory.stat().st_mode) & 0o077:
        raise ValueError("private campaign directory required")
    return directory


class MissingSnapshot(ValueError):
    pass


class Store:
    def __init__(self, config_path, client=None):
        path = Path(config_path)
        if (path.is_symlink() or not path.is_file() or path.stat().st_uid != os.getuid() or
                stat.S_IMODE(path.stat().st_mode) & 0o077):
            raise ValueError("private checkpoint store configuration required")
        try:
            config = json.loads(path.read_text())
        except (ValueError, OSError) as error:
            raise ValueError("invalid checkpoint store configuration") from error
        if (not isinstance(config, dict) or set(config) != {"bucket", "prefix", "bucket_owner", "kms_key_id"} or
                not isinstance(config["bucket"], str) or not re.fullmatch(r"[a-z0-9.-]{3,63}", config["bucket"]) or
                not isinstance(config["prefix"], str) or not PREFIX.fullmatch(config["prefix"]) or
                any(part in ("", ".", "..") for part in config["prefix"].split("/")) or
                not isinstance(config["bucket_owner"], str) or
                not re.fullmatch(r"[0-9]{12}", config["bucket_owner"]) or
                not isinstance(config["kms_key_id"], str) or
                not re.fullmatch(r"arn:aws:kms:[a-z0-9-]+:[0-9]{12}:key/[a-zA-Z0-9-]+", config["kms_key_id"]) or
                config["bucket_owner"] not in config["kms_key_id"]):
            raise ValueError("bounded private checkpoint store configuration required")
        self.config = config
        if client is None:
            import boto3
            client = boto3.client("s3")
        self.client = client

    def _key(self, campaign_id, revision, stage):
        if not CAMPAIGN.fullmatch(campaign_id) or not SHA.fullmatch(revision):
            raise ValueError("pinned campaign identity and source revision required")
        return f"{self.config['prefix']}/{campaign_id}/{revision}/{stage}.json"

    def _read(self, campaign_id, revision, stage):
        try:
            response = self.client.get_object(
                Bucket=self.config["bucket"], Key=self._key(campaign_id, revision, stage),
                ExpectedBucketOwner=self.config["bucket_owner"])
            if response.get("ServerSideEncryption") != "aws:kms" or response.get("SSEKMSKeyId") != self.config["kms_key_id"]:
                raise ValueError("checkpoint store encryption differs")
            raw = response["Body"].read(MAX_SNAPSHOT + 1)
        except Exception as error:
            code = getattr(error, "response", {}).get("Error", {}).get("Code")
            if code in ("NoSuchKey", "404"):
                raise MissingSnapshot("private checkpoint source is missing") from None
            raise ValueError("private checkpoint source is unavailable") from error
        if len(raw) > MAX_SNAPSHOT:
            raise ValueError("checkpoint snapshot exceeds approved bound")
        return raw

    def verify_chain(self, campaign_id, revision, last_window):
        if type(last_window) is not int or last_window not in range(-1, resume_campaign.WINDOWS):
            raise ValueError("bounded checkpoint chain window required")
        final_stage = "initial" if last_window == -1 else _stage("window", last_window)
        final_raw = self._read(campaign_id, revision, final_stage)

        def checked(raw, stage, parent_digest, names):
            try:
                snapshot = json.loads(raw)
            except (UnicodeError, ValueError) as error:
                raise ValueError("checkpoint chain contains an invalid snapshot") from error
            if json.dumps(snapshot, sort_keys=True, separators=(",", ":")).encode() != raw:
                raise ValueError("checkpoint chain snapshot bytes changed")
            if (not isinstance(snapshot, dict) or
                    (snapshot.get("campaign_id"), snapshot.get("revision"), snapshot.get("stage"),
                     snapshot.get("parent_sha256")) != (campaign_id, revision, stage, parent_digest) or
                    not isinstance(snapshot.get("files"), dict) or set(snapshot["files"]) != set(names)):
                raise ValueError("checkpoint chain identity or predecessor differs")
            return snapshot["files"]

        parent_digest = None
        if last_window >= 0:
            previous = "initial" if last_window == 0 else _stage("window", last_window - 1)
            parent_digest = hashlib.sha256(self._read(campaign_id, revision, previous)).hexdigest()
        final_files = checked(final_raw, final_stage, parent_digest,
                              _names("initial" if last_window == -1 else "window",
                                     None if last_window == -1 else last_window))
        predecessor = self._read(campaign_id, revision, "initial")
        initial_files = checked(predecessor, "initial", None, _names("initial"))
        if any(initial_files[name] != final_files[name] for name in _names("initial")):
            raise ValueError("initial checkpoint differs from final snapshot")
        for window in range(last_window + 1):
            digest = hashlib.sha256(predecessor).hexdigest()
            batch_name = _stage("batch", window)
            batch_files = checked(self._read(campaign_id, revision, batch_name), batch_name, digest,
                                  _names("batch", window))
            stage = _stage("window", window)
            predecessor = self._read(campaign_id, revision, stage)
            files = checked(predecessor, stage, digest, _names("window", window))
            names = _names("initial") + [f"window-{index:02}.json" for index in range(window + 1)]
            if (batch_files[f"window-{window:02}.json"] != files[f"window-{window:02}.json"] or
                    any(files[name] != final_files[name] for name in names)):
                raise ValueError("sealed batch or checkpoint differs from final snapshot")
        if predecessor != final_raw:
            raise ValueError("final checkpoint changed during chain verification")
        return hashlib.sha256(final_raw).hexdigest()

    def verify_final_chain(self, campaign_id, revision):
        return self.verify_chain(campaign_id, revision, resume_campaign.WINDOWS - 1)

    def fixture_journal(self, campaign_id, revision, fingerprint):
        """Read the immutable interruption intents before another runner touches fixtures."""
        previous = self.verify_chain(campaign_id, revision, -1)
        journal = None
        missing = False
        for index in range(1, 5):
            try:
                raw = self._read(campaign_id, revision, f"fixture-journal-{index:02}")
            except MissingSnapshot:
                missing = True
                continue
            if missing:
                raise ValueError("fixture journal chain has a missing predecessor")
            try:
                document = json.loads(raw)
            except (UnicodeError, ValueError) as error:
                raise ValueError("fixture journal is invalid") from error
            expected = {"fingerprint": fingerprint,
                        "cancel": ["worker", "workflow"][:min(index, 2)],
                        "rerun": ["worker", "workflow"][:max(0, index - 2)]}
            if (json.dumps(document, sort_keys=True, separators=(",", ":")).encode() != raw or
                    document != {"campaign_id": campaign_id, "revision": revision,
                                 "stage": f"fixture-journal-{index:02}", "parent_sha256": previous,
                                 "journal": expected}):
                raise ValueError("fixture journal differs from pinned recovery sequence")
            journal = expected
            previous = hashlib.sha256(raw).hexdigest()
        return journal

    def publish_fixture_journal(self, campaign_id, revision, journal):
        fingerprint = journal.get("fingerprint") if isinstance(journal, dict) else None
        if not isinstance(fingerprint, str) or not re.fullmatch(r"[0-9a-f]{64}", fingerprint):
            raise ValueError("fixture journal fingerprint is missing")
        previous = self.fixture_journal(campaign_id, revision, fingerprint)
        index = len(journal.get("cancel", [])) + len(journal.get("rerun", []))
        expected_previous = ({"fingerprint": fingerprint,
                              "cancel": ["worker", "workflow"][:min(index - 1, 2)],
                              "rerun": ["worker", "workflow"][:max(0, index - 3)]}
                             if index > 1 else None)
        if (index not in range(1, 5) or
                journal != {"fingerprint": fingerprint, "cancel": ["worker", "workflow"][:min(index, 2)],
                            "rerun": ["worker", "workflow"][:max(0, index - 2)]} or
                previous != expected_previous):
            raise ValueError("fixture journal skipped or rewound an interruption")
        parent_stage = "initial" if index == 1 else f"fixture-journal-{index - 1:02}"
        raw = json.dumps({"campaign_id": campaign_id, "revision": revision,
                          "stage": f"fixture-journal-{index:02}",
                          "parent_sha256": hashlib.sha256(self._read(campaign_id, revision, parent_stage)).hexdigest(),
                          "journal": journal}, sort_keys=True, separators=(",", ":")).encode()
        try:
            self.client.put_object(
                Bucket=self.config["bucket"], Key=self._key(campaign_id, revision, f"fixture-journal-{index:02}"),
                ExpectedBucketOwner=self.config["bucket_owner"], Body=raw, IfNoneMatch="*",
                ServerSideEncryption="aws:kms", SSEKMSKeyId=self.config["kms_key_id"])
        except Exception:
            if self._read(campaign_id, revision, f"fixture-journal-{index:02}") != raw:
                raise ValueError("fixture journal publication conflicts") from None
        if self._read(campaign_id, revision, f"fixture-journal-{index:02}") != raw:
            raise ValueError("fixture journal publication readback differs")

    def restore(self, root, campaign_id, revision, stage, window=None, parent_digest=None,
                allow_expired=False, clock=resume_campaign._clock):
        if allow_expired and (stage != "window" or window != resume_campaign.WINDOWS - 1):
            raise ValueError("expired authority only permits read-only final restore")
        name = _stage(stage, window)
        directory = _private_directory(root, campaign_id)
        if any(directory.iterdir()):
            raise ValueError("restore requires a fresh campaign directory")
        raw = self._read(campaign_id, revision, name)
        try:
            snapshot = json.loads(raw)
            if (set(snapshot) != {"campaign_id", "revision", "stage", "parent_sha256", "files"} or
                    (snapshot["campaign_id"], snapshot["revision"], snapshot["stage"]) !=
                    (campaign_id, revision, name) or snapshot["parent_sha256"] != parent_digest or
                    set(snapshot["files"]) != set(_names(stage, window))):
                raise ValueError("snapshot identity or predecessor differs")
            for filename in _names(stage, window):
                data = base64.b64decode(snapshot["files"][filename], validate=True)
                if not data or len(data) > MAX_SNAPSHOT:
                    raise ValueError("snapshot file is empty or unbounded")
                with (directory / filename).open("xb") as output:
                    os.fchmod(output.fileno(), 0o600)
                    output.write(data)
            if stage != "batch":
                resume_campaign.campaign_from_manifest(
                    root, directory / "manifest.json", revision, clock=clock, allow_expired=allow_expired)
                if stage == "window":
                    state = resume_campaign._read_private(directory / "checkpoint.json", "checkpoint")
                    report = resume_campaign._read_private(directory / "report.json", "report")
                    if (set(state["batches"]) != {f"window-{index:02}" for index in range(window + 1)} or
                            report["batch_count"] != window + 1):
                        raise ValueError("checkpoint does not contain the selected window")
        except Exception as error:
            for filename in _names(stage, window):
                (directory / filename).unlink(missing_ok=True)
            raise ValueError("private checkpoint snapshot is invalid") from error
        return hashlib.sha256(raw).hexdigest()

    def publish(self, root, campaign_id, revision, stage, window=None, parent_digest=None):
        name = _stage(stage, window)
        directory = _private_directory(root, campaign_id)
        if stage != "batch":
            resume_campaign.campaign_from_manifest(root, directory / "manifest.json", revision)
            if stage == "window":
                state = resume_campaign._read_private(directory / "checkpoint.json", "checkpoint")
                report = resume_campaign._read_private(directory / "report.json", "report")
                if (set(state["batches"]) != {f"window-{index:02}" for index in range(window + 1)} or
                        report["batch_count"] != window + 1):
                    raise ValueError("checkpoint does not contain the selected window")
        if stage == "initial":
            if parent_digest is not None:
                raise ValueError("initial snapshot cannot have a predecessor")
        else:
            if parent_digest != self.verify_chain(campaign_id, revision, window - 1):
                raise ValueError("checkpoint predecessor changed before publication")
        files = {}
        for filename in _names(stage, window):
            path = directory / filename
            if path.is_symlink() or not path.is_file() or stat.S_IMODE(path.stat().st_mode) & 0o077:
                raise ValueError("private checkpoint input is missing or not mode 0600")
            data = path.read_bytes()
            if not data or len(data) > MAX_SNAPSHOT:
                raise ValueError("checkpoint file is empty or unbounded")
            if stage == "batch":
                try:
                    batch = json.loads(data)
                    resume_campaign.campaign.campaign_schema.validate(batch, "batch")
                except (UnicodeError, ValueError) as error:
                    raise ValueError("observation batch is invalid") from error
                if batch["batch_id"] != f"window-{window:02}":
                    raise ValueError("observation batch differs from scheduled window")
            files[filename] = base64.b64encode(data).decode()
        raw = json.dumps({"campaign_id": campaign_id, "revision": revision, "stage": name,
                          "parent_sha256": parent_digest, "files": files},
                         sort_keys=True, separators=(",", ":")).encode()
        if len(raw) > MAX_SNAPSHOT:
            raise ValueError("checkpoint snapshot exceeds approved bound")
        try:
            self.client.put_object(
                Bucket=self.config["bucket"], Key=self._key(campaign_id, revision, name),
                ExpectedBucketOwner=self.config["bucket_owner"], Body=raw, IfNoneMatch="*",
                ServerSideEncryption="aws:kms", SSEKMSKeyId=self.config["kms_key_id"])
        except Exception:
            if self._read(campaign_id, revision, name) != raw:
                raise ValueError("conflicting or unavailable checkpoint publication") from None
        if self._read(campaign_id, revision, name) != raw:
            raise ValueError("checkpoint publication readback differs")
        return hashlib.sha256(raw).hexdigest()

    def _final_index(self, root, campaign_id, revision):
        parent_digest = self.verify_final_chain(campaign_id, revision)
        directory = _private_directory(root, campaign_id)
        sealed = json.loads(self._read(campaign_id, revision,
                                       _stage("window", resume_campaign.WINDOWS - 1)))
        for filename in _names("window", resume_campaign.WINDOWS - 1):
            path = directory / filename
            if (path.is_symlink() or not path.is_file() or
                    stat.S_IMODE(path.stat().st_mode) & 0o077 or
                    path.read_bytes() != base64.b64decode(sealed["files"][filename], validate=True)):
                raise ValueError("final index inputs differ from sealed checkpoint")
        import operating_report
        index = operating_report.build(root, campaign_id, revision)
        content = (directory / "operating-report.json").read_bytes()
        if (index.get("verdict") != "incomplete" or not content or
                len(content) > MAX_SNAPSHOT // 2 or
                self.verify_final_chain(campaign_id, revision) != parent_digest):
            raise ValueError("final index differs from verified checkpoint")
        return parent_digest, content

    def _index_envelope(self, campaign_id, revision, parent_digest, content):
        raw = json.dumps({"campaign_id": campaign_id, "revision": revision,
                          "stage": "final-index", "parent_sha256": parent_digest,
                          "index_sha256": hashlib.sha256(content).hexdigest(),
                          "files": {"operating-report.json": base64.b64encode(content).decode()}},
                         sort_keys=True, separators=(",", ":")).encode()
        if len(raw) > MAX_SNAPSHOT:
            raise ValueError("final index exceeds private store bound")
        return raw

    def publish_final_index(self, root, campaign_id, revision):
        parent_digest, content = self._final_index(root, campaign_id, revision)
        raw = self._index_envelope(campaign_id, revision, parent_digest, content)
        if self.verify_final_chain(campaign_id, revision) != parent_digest:
            raise ValueError("final index predecessor changed before publication")
        try:
            self.client.put_object(
                Bucket=self.config["bucket"], Key=self._key(campaign_id, revision, "final-index"),
                ExpectedBucketOwner=self.config["bucket_owner"], Body=raw, IfNoneMatch="*",
                ServerSideEncryption="aws:kms", SSEKMSKeyId=self.config["kms_key_id"])
        except Exception:
            if self._read(campaign_id, revision, "final-index") != raw:
                raise ValueError("conflicting or unavailable final index") from None
        if self._read(campaign_id, revision, "final-index") != raw:
            raise ValueError("final index readback differs")
        return hashlib.sha256(raw).hexdigest()

    def verify_final_index(self, root, campaign_id, revision):
        parent_digest, content = self._final_index(root, campaign_id, revision)
        if self._read(campaign_id, revision, "final-index") != self._index_envelope(
                campaign_id, revision, parent_digest, content):
            raise ValueError("stored final index differs from verified checkpoint")
        return hashlib.sha256(content).hexdigest()


def run_window(store, root, campaign_id, revision, window, clock=resume_campaign._clock, sleeper=resume_campaign.time.sleep):
    if type(window) is not int or window not in range(resume_campaign.WINDOWS):
        raise ValueError("bounded window required")
    parent_digest = store.verify_chain(campaign_id, revision, window - 1)
    expected_parent = None
    if window:
        ancestor = _stage("initial" if window == 1 else "window", None if window == 1 else window - 2)
        expected_parent = hashlib.sha256(store._read(campaign_id, revision, ancestor)).hexdigest()
    try:
        sealed = store._read(campaign_id, revision, _stage("window", window))
    except MissingSnapshot:
        sealed = None
    if sealed is not None:
        store.verify_chain(campaign_id, revision, window)
        if store.restore(root, campaign_id, revision, "window", window, parent_digest) != hashlib.sha256(sealed).hexdigest():
            raise ValueError("sealed window changed during restore")
        directory = Path(root) / campaign_id
        batch = json.loads(store._read(campaign_id, revision, _stage("batch", window)))
        if ((batch.get("campaign_id"), batch.get("revision"), batch.get("stage"),
             batch.get("parent_sha256")) != (campaign_id, revision, _stage("batch", window), parent_digest) or
                set(batch.get("files", {})) != set(_names("batch", window)) or
                base64.b64decode(batch["files"][f"window-{window:02}.json"], validate=True) !=
                (directory / f"window-{window:02}.json").read_bytes()):
            raise ValueError("sealed window batch differs from pinned observation")
        resume_campaign.admitted(root, campaign_id, revision, clock())
        return resume_campaign._read_private(directory / "report.json", "report")
    if store.restore(root, campaign_id, revision, "initial" if window == 0 else "window",
                     None if window == 0 else window - 1, expected_parent) != parent_digest:
        raise ValueError("predecessor changed during restore")
    _, _, _, start = resume_campaign.admitted(root, campaign_id, revision, clock())
    end = start + resume_campaign.timedelta(hours=(window + 1) * resume_campaign.WINDOW_HOURS)
    while clock() < end:
        sleeper(min(60, (end - clock()).total_seconds()))
    deadline = end + resume_campaign.timedelta(minutes=resume_campaign.BATCH_GRACE_MINUTES)
    while True:
        try:
            batch = store._read(campaign_id, revision, _stage("batch", window))
            break
        except MissingSnapshot:
            if clock() >= deadline:
                raise ValueError("observation batch missed its checkpoint deadline") from None
            sleeper(min(60, (deadline - clock()).total_seconds()))
    directory = Path(root) / campaign_id
    data = json.loads(batch)
    if (data.get("campaign_id"), data.get("revision"), data.get("stage"), data.get("parent_sha256")) != (
            campaign_id, revision, _stage("batch", window), parent_digest):
        raise ValueError("observation batch is not bound to predecessor")
    if set(data.get("files", {})) != set(_names("batch", window)):
        raise ValueError("observation batch inventory differs")
    with (directory / f"window-{window:02}.json").open("xb") as output:
        os.fchmod(output.fileno(), 0o600)
        output.write(base64.b64decode(data["files"][f"window-{window:02}.json"], validate=True))
    result = resume_campaign.run_window(root, campaign_id, revision, window, clock=clock)
    store.publish(root, campaign_id, revision, "window", window, parent_digest=parent_digest)
    return result


def main():
    parser = argparse.ArgumentParser(description="Restore and publish private campaign checkpoints")
    parser.add_argument("action", choices=("publish-initial", "restore-initial", "publish-batch", "run-window", "restore-final",
                                           "publish-final-index", "verify-final-index"))
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--campaign-id", required=True)
    parser.add_argument("--revision", required=True)
    parser.add_argument("--window", type=int)
    args = parser.parse_args()
    store = Store(args.config)
    if args.action == "publish-initial":
        store.publish(args.root, args.campaign_id, args.revision, "initial")
    elif args.action == "restore-initial":
        if args.window is not None:
            raise ValueError("initial restore has no window")
        digest = store.verify_chain(args.campaign_id, args.revision, -1)
        if store.restore(args.root, args.campaign_id, args.revision, "initial") != digest:
            raise ValueError("initial checkpoint changed during restore")
    elif args.action == "publish-batch":
        if args.window not in range(resume_campaign.WINDOWS):
            raise ValueError("bounded batch window required")
        prior = _stage("initial" if args.window == 0 else "window", None if args.window == 0 else args.window - 1)
        store.publish(args.root, args.campaign_id, args.revision, "batch", args.window,
                      parent_digest=hashlib.sha256(store._read(args.campaign_id, args.revision, prior)).hexdigest())
    elif args.action == "run-window":
        if args.window not in range(resume_campaign.WINDOWS):
            raise ValueError("bounded window required")
        run_window(store, args.root, args.campaign_id, args.revision, args.window)
    elif args.action in ("publish-final-index", "verify-final-index"):
        if args.window is not None:
            raise ValueError("final index has no window")
        if args.action == "publish-final-index":
            store.publish_final_index(args.root, args.campaign_id, args.revision)
        else:
            store.verify_final_index(args.root, args.campaign_id, args.revision)
    else:
        if args.window is not None:
            raise ValueError("final restore has no window")
        final_digest = store.verify_final_chain(args.campaign_id, args.revision)
        parent = store._read(args.campaign_id, args.revision, _stage("window", resume_campaign.WINDOWS - 2))
        restored = store.restore(args.root, args.campaign_id, args.revision, "window", resume_campaign.WINDOWS - 1,
                      parent_digest=hashlib.sha256(parent).hexdigest(), allow_expired=True)
        if restored != final_digest:
            raise ValueError("final checkpoint changed during restore")


if __name__ == "__main__":
    main()
