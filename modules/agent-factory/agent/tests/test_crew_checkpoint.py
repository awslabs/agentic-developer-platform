"""Mounted-home checkpoint contract using a pinned Crew 0.8.0-shaped fixture."""

from contextlib import closing, contextmanager
import hashlib
import io
from pathlib import Path
import sqlite3
import sys
import tarfile
import threading
import time
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from crew_checkpoint import InvalidCheckpoint, capture, restore, restore_empty_mount, restore_exact


class CrewCheckpointTest(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.home = self.root / "mounted-home"
        self.home.mkdir()
        self.archive = self.root / "scratch.tar"
        self.manifest = self.root / "scratch.json"
        self.fixture = {
            "workspace/memory/preferences.md": b"preferred: concise\n",
            "lessons.jsonl": b'{"provenance":"explicit-v1"}\n',
            "memory_stores/analyst/lessons.jsonl": b'{"provenance":"explicit"}\n',
            "members/analyst/briefing.md": b"approved briefing\n",
            "trust/member-rules/analyst.md": b"required approval\n",
            "sessions/conversation.jsonl": b'{"turn":"hello"}\n',
            "adp-crew-session-map/1234.json": b'{"sessionId":"adp-one","target":"crew-one"}\n',
            "artifacts/report.txt": b"approved output\n",
            ".kiro/sessions/cli/turn.jsonl": b"cli conversation\n",
        }
        for name, data in self.fixture.items():
            destination = self.home / name
            destination.parent.mkdir(parents=True, exist_ok=True)
            destination.write_bytes(data)
        for name in ("memory.db", "memory_stores/analyst/memory.db"):
            destination = self.home / name
            with closing(sqlite3.connect(destination)) as db:
                db.execute("CREATE TABLE memory (revision INTEGER, provenance TEXT)")
                db.execute("INSERT INTO memory VALUES (2, 'explicit')")
                db.commit()
        (self.home / "config.json").write_text('{"credential":"managed"}')
        (self.home / "trust" / "sel_hmac.key").write_bytes(b"managed-secret")
        # The Dev Box host's root-only provisioning marker (restore_crew_host.py) is box-bound
        # and unreadable by the agent: it must never enter (or fail) a capture.
        (self.home / ".adp-host").mkdir(mode=0o700)
        (self.home / ".adp-host" / "provision.json").write_text('{"box_id":"this-box"}')
        (self.home / ".adp").mkdir(mode=0o700)  # the adp mcp shim's operation ledger (#8380)
        (self.home / ".adp" / "operations.json").write_text('{"operations":[]}')

    def captured(self):
        manifest = capture(self.home, self.archive, self.manifest, quiesced=True,
                           quiescence=threading.Lock())
        archive = self.archive.read_bytes()
        manifest_bytes = self.manifest.read_bytes()
        receipt = {"archive_sha256": hashlib.sha256(archive).hexdigest(),
                   "manifest_sha256": hashlib.sha256(manifest_bytes).hexdigest()}
        return manifest, archive, manifest_bytes, receipt

    def test_restore_complete_home_after_volume_loss_without_managed_secrets(self):
        manifest, archive, manifest_bytes, receipt = self.captured()
        self.assertTrue(manifest["quiesced"])
        self.assertIn("config.json", manifest["excluded"])
        self.assertIn("trust/sel_hmac.key", manifest["excluded"])
        self.assertIn(".adp-host", manifest["excluded"])
        self.assertIn(".adp", manifest["excluded"])
        self.assertNotIn(b"this-box", archive)
        self.assertNotIn(b"managed-secret", archive)
        self.assertNotIn(b"managed", archive)
        new_home = self.root / "replacement-volume" / "crew"
        new_home.parent.mkdir()
        restore(new_home, archive, manifest_bytes, **receipt)
        for name, data in self.fixture.items():
            self.assertEqual((new_home / name).read_bytes(), data)
        self.assertFalse((new_home / "config.json").exists())
        self.assertFalse((new_home / "trust/sel_hmac.key").exists())
        for name in ("memory.db", "memory_stores/analyst/memory.db"):
            with closing(sqlite3.connect(new_home / name)) as db:
                self.assertEqual(db.execute("SELECT * FROM memory").fetchone(), (2, "explicit"))

    def test_reject_unknown_and_symlink_without_archive_publication(self):
        (self.home / "unknown.dat").write_text("not classified")
        with self.assertRaisesRegex(InvalidCheckpoint, "unclassified"):
            self.captured()
        (self.home / "unknown.dat").unlink()
        (self.home / "workspace" / "outside").symlink_to(self.root)
        with self.assertRaisesRegex(InvalidCheckpoint, "unsafe Crew home"):
            self.captured()

    def test_excludes_dashboard_signing_key_link_without_reading_its_target(self):
        key = self.root / "auth-scratch" / "token_signing.key"
        key.parent.mkdir()
        key.write_bytes(b"fictional-managed-signing-secret")
        managed_link = self.home / "token_signing.key"
        managed_link.symlink_to(key)
        original_read = Path.read_bytes

        def read_public_file(path):
            self.assertNotIn(path, (managed_link, key))
            return original_read(path)

        with patch.object(Path, "read_bytes", read_public_file):
            manifest, archive, _, _ = self.captured()
        self.assertIn("token_signing.key", manifest["excluded"])
        self.assertNotIn("token_signing.key", manifest["files"])
        self.assertNotIn(b"fictional-managed-signing-secret", archive)
        key.unlink()
        self.captured()
        (self.home / "workspace" / "token_signing.key").symlink_to(key)
        with self.assertRaisesRegex(InvalidCheckpoint, "unsafe Crew home"):
            self.captured()

    def test_fetches_exact_versions_and_rejects_wrong_or_incomplete_receipts(self):
        _, archive, manifest, hashes = self.captured()
        receipt = {label: {"bucket": "fixture", "key": label, "version_id": "first",
                           "sha256": hashes[label + "_sha256"]} for label in ("archive", "manifest")}
        objects = {("fixture", "archive", "first"): archive, ("fixture", "manifest", "first"): manifest,
                   ("fixture", "archive", "latest"): b"not our checkpoint"}
        requested = []

        def fetch(bucket, key, version):
            requested.append((bucket, key, version))
            return objects[(bucket, key, version)]

        restored = self.root / "recovered"
        restore_exact(restored, receipt, fetch)
        self.assertEqual(requested, [("fixture", "archive", "first"), ("fixture", "manifest", "first")])
        self.assertEqual((restored / "members/analyst/briefing.md").read_bytes(), self.fixture["members/analyst/briefing.md"])
        receipt["archive"]["version_id"] = "latest"
        with self.assertRaisesRegex(InvalidCheckpoint, "checksum"):
            restore_exact(self.root / "recovered-again", receipt, fetch)
        self.assertFalse((self.root / "recovered-again").exists())
        receipt["archive"]["version_id"] = ""
        with self.assertRaisesRegex(InvalidCheckpoint, "receipt"):
            restore_exact(self.root / "recovered-again", receipt, fetch)

    def test_excludes_managed_credential_directories(self):
        credential = self.home / "workspace" / ".aws" / "credentials"
        credential.parent.mkdir()
        credential.write_text("managed-secret")
        manifest, archive, _, _ = self.captured()
        self.assertIn("workspace/.aws", manifest["excluded"])
        self.assertNotIn(b"managed-secret", archive)

    def test_final_capture_requires_writer_pause_and_background_sqlite_stays_valid(self):
        with self.assertRaisesRegex(InvalidCheckpoint, "writer quiescence"):
            capture(self.home, self.archive, self.manifest, quiesced=True)
        self.assertFalse(self.archive.exists())
        lock = threading.Lock()
        ready = threading.Event()
        stop = threading.Event()
        writes = [0]

        def writer():
            with closing(sqlite3.connect(self.home / "memory.db")) as database:
                database.execute("PRAGMA journal_mode=WAL")
                while not stop.is_set():
                    with lock:
                        database.execute("INSERT INTO memory VALUES (?, 'while-active')", (writes[0] + 3,))
                        database.commit()
                        writes[0] += 1
                        ready.set()
                    time.sleep(0.001)

        thread = threading.Thread(target=writer)
        thread.start()
        try:
            self.assertTrue(ready.wait(3))
            background = capture(self.home, self.archive, self.manifest)
            self.assertFalse(background["quiesced"])
            self.assertNotIn("memory.db-wal", background["files"])
            with tarfile.open(self.archive) as archive:
                database_bytes = archive.extractfile("memory.db").read()
            background_db = self.root / "background.db"
            background_db.write_bytes(database_bytes)
            with closing(sqlite3.connect(background_db)) as database:
                self.assertEqual(database.execute("PRAGMA quick_check").fetchone()[0], "ok")
                self.assertGreaterEqual(database.execute("SELECT COUNT(*) FROM memory").fetchone()[0], 2)

            captured_writes = [None]

            @contextmanager
            def quiescence():
                with lock:
                    captured_writes[0] = writes[0]
                    yield
                    self.assertEqual(writes[0], captured_writes[0])

            final = capture(self.home, self.archive, self.manifest,
                            quiesced=True, quiescence=quiescence())
            self.assertTrue(final["quiesced"])
            with tarfile.open(self.archive) as archive:
                final_db_bytes = archive.extractfile("memory.db").read()
            final_db = self.root / "final.db"
            final_db.write_bytes(final_db_bytes)
            with closing(sqlite3.connect(final_db)) as database:
                self.assertEqual(database.execute("PRAGMA quick_check").fetchone()[0], "ok")
                self.assertEqual(database.execute("SELECT COUNT(*) FROM memory").fetchone()[0],
                                 captured_writes[0] + 1)
        finally:
            stop.set()
            thread.join(timeout=3)
        self.assertFalse(thread.is_alive())

    def test_online_sqlite_backup_contains_committed_wal_rows(self):
        database = self.home / "memory.db"
        with closing(sqlite3.connect(database)) as writer:
            writer.execute("PRAGMA journal_mode=WAL")
            writer.execute("INSERT INTO memory VALUES (3, 'later')")
            writer.commit()
            manifest, _, _, _ = self.captured()
            self.assertIn("memory.db", manifest["files"])
        restored = self.root / "new-home"
        _, archive, manifest_bytes, receipt = self.captured()
        restore(restored, archive, manifest_bytes, **receipt)
        with closing(sqlite3.connect(restored / "memory.db")) as reader:
            self.assertEqual(reader.execute("SELECT * FROM memory ORDER BY revision").fetchall(),
                             [(2, "explicit"), (3, "later")])

    def test_corrupt_archive_does_not_create_restored_home(self):
        _, archive, manifest_bytes, receipt = self.captured()
        destination = self.root / "restore"
        with self.assertRaisesRegex(InvalidCheckpoint, "checksum"):
            restore(destination, archive + b"corruption", manifest_bytes, **receipt)
        self.assertFalse(destination.exists())

    def test_incompatible_crew_version_rejects_without_creating_home(self):
        import json

        _, archive, manifest_bytes, _ = self.captured()
        manifest = json.loads(manifest_bytes)
        manifest["crew_version"] = "0.7.2"
        incompatible = json.dumps(manifest).encode()
        destination = self.root / "incompatible-restore"
        with self.assertRaisesRegex(InvalidCheckpoint, "incompatible"):
            restore(destination, archive, incompatible, archive_sha256=hashlib.sha256(archive).hexdigest(),
                    manifest_sha256=hashlib.sha256(incompatible).hexdigest())
        self.assertFalse(destination.exists())

    def test_restore_empty_mount_rejects_divergence_and_failed_verification(self):
        _, archive, manifest, hashes = self.captured()
        receipt = {label: {"bucket": "fixture", "key": label, "version_id": "v1",
                           "sha256": hashes[label + "_sha256"]} for label in ("archive", "manifest")}
        objects = {"archive": archive, "manifest": manifest}
        mount = self.root / "mounted-volume"
        mount.mkdir()
        (mount / "newer-local-work").write_text("not saved")
        with self.assertRaisesRegex(InvalidCheckpoint, "empty mounted home"):
            restore_empty_mount(mount, receipt, lambda _, key, version: objects[key])
        self.assertEqual((mount / "newer-local-work").read_text(), "not saved")
        (mount / "newer-local-work").unlink()
        with self.assertRaisesRegex(InvalidCheckpoint, "checksum"):
            restore_empty_mount(mount, receipt, lambda _, key, version: b"bad" if key == "archive" else objects[key])
        self.assertEqual(list(mount.iterdir()), [])
        restore_empty_mount(mount, receipt, lambda _, key, version: objects[key])
        self.assertEqual((mount / "workspace/memory/preferences.md").read_bytes(), self.fixture["workspace/memory/preferences.md"])
        self.assertFalse((mount / "config.json").exists())
        with self.assertRaisesRegex(InvalidCheckpoint, "empty mounted home"):
            restore_empty_mount(mount, receipt, lambda _, key, version: objects[key])

    def test_failed_activation_leaves_partial_volume_visible_for_manual_recovery(self):
        _, archive, manifest, hashes = self.captured()
        receipt = {label: {"bucket": "fixture", "key": label, "version_id": "v1",
                           "sha256": hashes[label + "_sha256"]} for label in ("archive", "manifest")}
        objects = {"archive": archive, "manifest": manifest}
        mount = self.root / "interrupted-volume"
        mount.mkdir()
        from crew_checkpoint import os as checkpoint_os
        original_rename = checkpoint_os.rename
        moves = [0]

        def interrupted_rename(source, destination):
            if Path(source).parent.name == ".crew-verified-restore":
                moves[0] += 1
                if moves[0] == 2:
                    raise OSError("volume write interrupted")
            return original_rename(source, destination)

        with patch.object(checkpoint_os, "rename", side_effect=interrupted_rename):
            with self.assertRaisesRegex(OSError, "volume write interrupted"):
                restore_empty_mount(mount, receipt, lambda _, key, version: objects[key])
        self.assertEqual(moves[0], 2)
        self.assertTrue((mount / ".crew-verified-restore").exists())
        with self.assertRaisesRegex(InvalidCheckpoint, "empty mounted home"):
            restore_empty_mount(mount, receipt, lambda _, key, version: objects[key])

    def test_reject_archive_path_even_with_matching_digests(self):
        _, _, manifest_bytes, _ = self.captured()
        archive_file = io.BytesIO()
        with tarfile.open(fileobj=archive_file, mode="w") as tar:
            member = tarfile.TarInfo("../escape")
            member.size = 1
            tar.addfile(member, io.BytesIO(b"x"))
        malicious = archive_file.getvalue()
        import json
        manifest = json.loads(manifest_bytes)
        manifest["archive_sha256"] = hashlib.sha256(malicious).hexdigest()
        manifest_bytes = json.dumps(manifest).encode()
        with self.assertRaises(InvalidCheckpoint):
            restore(self.root / "restore", malicious, manifest_bytes,
                    archive_sha256=hashlib.sha256(malicious).hexdigest(),
                    manifest_sha256=hashlib.sha256(manifest_bytes).hexdigest())
        self.assertFalse((self.root / "restore").exists())


if __name__ == "__main__":
    unittest.main()
