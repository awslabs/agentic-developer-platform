"""Protected S09 publisher receipt provenance and changed-artifact refusals."""

import copy
import hashlib
import io
import json
import sys
import unittest
import zipfile
from pathlib import Path

SOURCE = Path(__file__).resolve().parents[2] / "poc/devlake"


class PublisherReceiptReaderTests(unittest.TestCase):
    def setUp(self):
        sys.path.insert(0, str(SOURCE))
        self.addCleanup(lambda: sys.path.remove(str(SOURCE)))
        import s09_publisher_reader

        self.reader = s09_publisher_reader
        self.revision = "a" * 40
        self.api = "repos/aws-e/adp/actions"
        self.receipt = {
            "component": "api",
            "revision": self.revision,
            "image_digest": "sha256:" + "b" * 64,
            "repository_uri": "000000000000.dkr.ecr.us-east-1.amazonaws.com/devlake-poc/api",
            "schema_sha256": "c" * 64,
            "sbom_sha256": "d" * 64,
        }
        raw = json.dumps(self.receipt).encode()
        self.digest = hashlib.sha256(raw).hexdigest()
        self.archive = self.bundle(raw)
        self.documents = {
            f"{self.api}/artifacts/23": {
                "id": 23,
                "workflow_run": {"id": 12, "head_sha": self.revision},
                "name": "devlake-s09-publication-api-12-2",
                "expired": False,
                "size_in_bytes": len(self.archive),
            },
            f"{self.api}/runs/12": {
                "id": 12,
                "run_attempt": 2,
                "head_sha": self.revision,
                "event": "workflow_dispatch",
                "conclusion": "success",
                "path": ".github/workflows/devlake-poc.yml@refs/heads/main",
            },
            f"{self.api}/runs/12/attempts/2/jobs?per_page=100": {
                "total_count": 1,
                "jobs": [
                    {
                        "name": "publish",
                        "conclusion": "success",
                        "run_id": 12,
                        "runner_name": "protected-runner",
                    }
                ],
            },
            f"{self.api}/artifacts/23/zip": self.archive,
        }
        self.calls = []

    @staticmethod
    def bundle(raw, name="publication-receipt.json"):
        output = io.BytesIO()
        with zipfile.ZipFile(output, "w") as archive:
            archive.writestr(name, raw)
        return output.getvalue()

    def request(self, path):
        self.calls.append(path)
        result = self.documents[path]
        return result if isinstance(result, bytes) else json.dumps(result).encode()

    def read(self, digest=None):
        return self.reader.read(
            "23", digest or self.digest, self.revision, "api", self.request
        )

    def test_protected_publisher_run_returns_exact_receipt_and_source_identity(self):
        receipt, source = self.read()
        self.assertEqual(receipt, self.receipt)
        self.assertEqual(
            source,
            {
                "artifact_id": "23",
                "sha256": self.digest,
                "run_id": 12,
                "run_attempt": 2,
            },
        )
        self.assertEqual(len(self.calls), 4)

    def test_preflight_is_bound_to_actor_job_interval_and_artifact(self):
        attestation = {
            "pilot_id": "devlake-" + self.revision, "ledger_table": "protected-ledger",
            "ledger_sha256": "e" * 64, "checked_at": "2026-01-01T00:05:00Z",
            "operator": "example-operator",
        }
        self.receipt["preflight"] = attestation
        self.receipt["post_readback"] = {**attestation, "checked_at": "2026-01-01T00:05:15Z"}
        self.documents[f"{self.api}/runs/12"]["actor"] = {"login": "example-operator"}
        self.documents[f"{self.api}/runs/12/attempts/2/jobs?per_page=100"]["jobs"][0].update(
            started_at="2026-01-01T00:00:00Z", completed_at="2026-01-01T00:06:00Z"
        )
        self.documents[f"{self.api}/artifacts/23"]["created_at"] = "2026-01-01T00:05:30Z"

        def refresh():
            raw = json.dumps(self.receipt).encode()
            self.documents[f"{self.api}/artifacts/23/zip"] = self.bundle(raw)
            return hashlib.sha256(raw).hexdigest()

        receipt, source = self.read(refresh())
        self.assertNotIn("preflight", receipt)
        self.assertNotIn("post_readback", receipt)
        self.assertEqual(source["preflight"], attestation)
        self.assertEqual(source["post_readback"]["checked_at"], "2026-01-01T00:05:15Z")
        expected = attestation.copy()
        for field, value in (("checked_at", "2026-01-01T00:08:00Z"),
                             ("operator", "foreign-operator"),
                             ("ledger_sha256", "wrong")):
            with self.subTest(field=field):
                self.receipt["preflight"][field] = value
                with self.assertRaises(ValueError):
                    self.read(refresh())
                self.receipt["preflight"][field] = expected[field]
        self.documents[f"{self.api}/artifacts/23"]["created_at"] = "2026-01-01T00:05:10Z"
        with self.assertRaisesRegex(ValueError, "before publication artifact"):
            self.read(refresh())
        self.documents[f"{self.api}/artifacts/23"]["created_at"] = "2026-01-01T00:05:30Z"
        self.receipt["post_readback"]["checked_at"] = "2026-01-01T00:04:00Z"
        with self.assertRaisesRegex(ValueError, "before publication artifact"):
            self.read(refresh())
        self.receipt["post_readback"]["checked_at"] = "2026-01-01T00:05:15Z"
        self.receipt["post_readback"]["ledger_sha256"] = "f" * 64
        with self.assertRaisesRegex(ValueError, "post-readback finalizer check"):
            self.read(refresh())
        self.receipt.pop("post_readback")
        with self.assertRaisesRegex(ValueError, "protected actor and ledger"):
            self.read(refresh())

    def test_incomplete_pin_refuses_before_github_read(self):
        with self.assertRaisesRegex(ValueError, "pinned publisher artifact"):
            self.reader.read("0", self.digest, self.revision, "api", self.request)
        self.assertEqual(self.calls, [])

    def test_wrong_job_or_artifact_identity_refuses(self):
        original = copy.deepcopy(self.documents)
        for change in (
            lambda docs: docs[f"{self.api}/artifacts/23"].update(expired=True),
            lambda docs: docs[f"{self.api}/artifacts/23"].update(name="wrong"),
            lambda docs: docs[f"{self.api}/artifacts/23"]["workflow_run"].update(
                head_sha="b" * 40
            ),
            lambda docs: docs[f"{self.api}/runs/12"].update(
                path=".github/workflows/other.yml@refs/heads/main"
            ),
            lambda docs: docs[f"{self.api}/runs/12"].update(event="pull_request"),
            lambda docs: docs[f"{self.api}/runs/12"].update(run_attempt=3),
            lambda docs: docs[f"{self.api}/runs/12/attempts/2/jobs?per_page=100"][
                "jobs"
            ][0].update(conclusion="failure"),
        ):
            self.documents = copy.deepcopy(original)
            change(self.documents)
            with self.subTest(change=change), self.assertRaises(ValueError):
                self.read()

    def test_changed_receipt_and_archive_refuse(self):
        with self.assertRaisesRegex(ValueError, "approved digest"):
            self.read("0" * 64)
        self.documents[f"{self.api}/artifacts/23/zip"] = self.bundle(
            b"{}", "other.json"
        )
        with self.assertRaisesRegex(ValueError, "one bounded receipt"):
            self.read()

    def test_publisher_workflow_uploads_only_after_success(self):
        workflow = (SOURCE.parents[3] / ".github/workflows/devlake-poc.yml").read_text()
        publisher = workflow.split("\n  publish:\n", 1)[1].split(
            "\n  finalize-on-publish-failure:", 1
        )[0]
        self.assertLess(
            publisher.index("publish.py --publish"),
            publisher.index("actions/upload-artifact@v4"),
        )
        self.assertIn(
            "devlake-s09-publication-${{ inputs.component }}-${{ github.run_id }}-${{ github.run_attempt }}",
            publisher,
        )
        self.assertIn(
            "path: ${{ runner.temp }}/devlake/publication-receipt.json", publisher
        )
        self.assertIn("if-no-files-found: error", publisher)


if __name__ == "__main__":
    unittest.main()
