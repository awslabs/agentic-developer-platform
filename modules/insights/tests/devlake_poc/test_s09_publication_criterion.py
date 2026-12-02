"""S09 publication source reaches the pinned criterion consumer without an unearned pass."""

import copy
import hashlib
import io
import json
import subprocess
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[4]
SOURCE = ROOT / "modules/insights/poc/devlake"
MAPPING = (
    ROOT / "docs/engineering-insights/devlake-poc/delivery-flow/acceptance-mapping.json"
)


class PublicationCriterionTests(unittest.TestCase):
    def setUp(self):
        sys.path.insert(0, str(SOURCE))
        self.addCleanup(lambda: sys.path.remove(str(SOURCE)))
        import infrastructure_source
        import source_reader
        import verify_campaign

        self.source = infrastructure_source
        self.reader = source_reader
        self.consumer = verify_campaign
        self.revision = subprocess.check_output(
            ["git", "rev-parse", "HEAD"], cwd=ROOT, text=True
        ).strip()
        self.plan = json.loads(MAPPING.read_bytes())
        self.row = next(
            row for row in self.plan["criteria"] if row["criterion_id"] == "S09-AC-02"
        )
        self.manifest = {
            "source_revision": self.revision,
            "definition_revision": "a" * 40,
            "run_id": "321",
            "run_attempt": "1",
            "component_digests": {name: "b" * 64 for name in self.consumer.COMPONENTS},
            "acceptance_mapping_sha256": hashlib.sha256(
                MAPPING.read_bytes()
            ).hexdigest(),
        }
        images = {}
        publishers = {}
        for component, digit in (("api", "c"), ("worker", "d")):
            image_digest = "sha256:" + digit * 64
            schema = "e" * 64
            images[component] = {
                "image_digest": image_digest,
                "manifest_sha256": digit * 64,
                "schema_sha256": schema,
                "content": {
                    "scope": "independent-ecr-oci-content-inspection",
                    "image_digest": image_digest,
                    "schema_sha256": schema,
                },
            }
            publishers[component] = {
                "artifact_id": "23" if component == "api" else "24",
                "sha256": "f" * 64,
                "run_id": 12,
                "run_attempt": 2,
            }
        self.measurement = {
            "scope": "live-source-measurement",
            "source_revision": self.revision,
            "phase": "publication",
            "observed_at": "2026-01-01T00:00:00+00:00",
            "observations": {
                "publication_registry": {
                    "scope": "independent-ecr-oci-content-inspection",
                    "images": images,
                    "publisher_sources": publishers,
                }
            },
        }
        self.receipt = self.source.publication_criterion(
            self.manifest, self.measurement
        )
        self.raw = json.dumps(self.receipt, sort_keys=True).encode()
        self.manifest["criteria"] = {
            "S09-AC-02": {
                "ref": "23",
                "sha256": hashlib.sha256(self.raw).hexdigest(),
            }
        }
        self.bindings = {
            "S09-AC-02": {
                "workflow": ".github/workflows/devlake-poc-infrastructure-source.yml",
                "job": "observe",
                "artifact": "devlake-infrastructure-publication-{run_id}-{run_attempt}",
                "dispatch_revision": "1" * 40,
            },
            "providers": {
                "workflow": ".github/workflows/devlake-poc-provider-profile.yml",
                "job": "observe",
                "artifact": "devlake-provider-profile-{run_id}-{run_attempt}",
                "dispatch_revision": "1" * 40,
            },
            "native": {
                "workflow": ".github/workflows/other-approved-source.yml",
                "job": "observe",
                "artifact": "native-{run_id}-{run_attempt}",
                "dispatch_revision": "1" * 40,
            },
        }

    def github(self, path):
        api = "repos/aws-e/adp/actions/"
        if path == api + "artifacts/23":
            return json.dumps(
                {
                    "workflow_run": {"id": 12, "head_sha": "1" * 40},
                    "name": "devlake-infrastructure-publication-12-2",
                    "expired": False,
                }
            ).encode()
        if path == api + "runs/12":
            return json.dumps(
                {
                    "id": 12,
                    "head_sha": "1" * 40,
                    "run_attempt": 2,
                    "conclusion": "success",
                    "event": "workflow_dispatch",
                    "path": ".github/workflows/devlake-poc-infrastructure-source.yml@refs/heads/main",
                }
            ).encode()
        if path == api + "runs/12/attempts/2/jobs?per_page=100":
            return json.dumps(
                {
                    "total_count": 1,
                    "jobs": [
                        {
                            "name": "observe",
                            "conclusion": "success",
                            "run_id": 12,
                            "runner_name": "protected-runner",
                        }
                    ],
                }
            ).encode()
        if path == api + "artifacts/23/zip":
            buffer = io.BytesIO()
            with zipfile.ZipFile(buffer, "w") as archive:
                archive.writestr("observation.json", self.raw)
            return buffer.getvalue()
        self.fail(f"unexpected source readback path: {path}")

    def consume(self):
        reader = self.reader.approved_reader(
            self.manifest, {"criteria": [self.row]}, self.bindings, request=self.github
        )
        return self.consumer._criterion_document(
            self.manifest, {"S09-AC-02": self.row}, reader, "pilot"
        )

    def test_pinned_source_job_reaches_consumer_but_cannot_earn_live_pass(self):
        summary = self.consume()
        self.assertEqual(self.receipt["observer"], "independent-publication-source")
        self.assertEqual(summary["criteria"]["S09-AC-02"]["outcome"], "not-run")
        self.assertEqual(
            (summary["required_passed"], summary["required_not_run"]), (0, 1)
        )

    def test_qualified_prepublication_proof_reaches_pinned_consumer(self):
        registry = self.measurement["observations"]["publication_registry"]
        registry["preflight"] = {
            "scope": "independent-ledger-prepublication",
            "pilot_id": "devlake-" + self.revision,
            "ledger_sha256": "a" * 64,
            "components": {},
        }
        for component in ("api", "worker"):
            checked_at = "2026-01-01T00:00:00+00:00"
            registry["publisher_sources"][component]["preflight"] = {
                "pilot_id": "devlake-" + self.revision,
                "ledger_table": "protected-ledger", "ledger_sha256": "a" * 64,
                "operator": "example-operator", "checked_at": checked_at,
            }
            registry["publisher_sources"][component]["post_readback"] = registry["publisher_sources"][component]["preflight"].copy()
            registry["preflight"]["components"][component] = {
                "checked_at": checked_at, "post_checked_at": checked_at,
                "image_digest": registry["images"][component]["image_digest"],
                "artifact_id": registry["publisher_sources"][component]["artifact_id"],
            }
        self.receipt = self.source.publication_criterion(self.manifest, self.measurement)
        self.assertEqual(self.receipt["outcome"], "pass")

        def consume():
            self.raw = json.dumps(self.receipt, sort_keys=True).encode()
            self.manifest["criteria"]["S09-AC-02"]["sha256"] = hashlib.sha256(self.raw).hexdigest()
            return self.consume()

        summary = consume()
        self.assertEqual(summary["criteria"]["S09-AC-02"]["outcome"], "pass")
        registry["preflight"]["components"]["api"]["image_digest"] = "sha256:" + "f" * 64
        self.receipt = self.source.publication_criterion(self.manifest, self.measurement)
        with self.assertRaisesRegex(ValueError, "differs from publisher preflight"):
            consume()
        registry.pop("preflight")
        self.receipt = self.source.publication_criterion(self.manifest, self.measurement)
        self.receipt["outcome"] = "pass"
        with self.assertRaisesRegex(ValueError, "pre-publication ledger proof"):
            consume()

    def test_changed_binding_or_forged_pass_refuses_after_artifact_readback(self):
        original = copy.deepcopy(self.bindings)
        del self.bindings["providers"]
        with self.assertRaisesRegex(ValueError, "workflow inventory is incomplete"):
            self.consume()
        self.bindings = copy.deepcopy(original)
        self.bindings["S09-AC-02"]["workflow"] = (
            ".github/workflows/other-approved-source.yml"
        )
        with self.assertRaisesRegex(
            ValueError, "independent source job or artifact differs"
        ):
            self.consume()
        self.bindings = original
        self.receipt["outcome"] = "pass"
        self.raw = json.dumps(self.receipt, sort_keys=True).encode()
        self.manifest["criteria"]["S09-AC-02"]["sha256"] = hashlib.sha256(
            self.raw
        ).hexdigest()
        with self.assertRaisesRegex(ValueError, "pre-publication ledger proof"):
            self.consume()

    def test_changed_content_or_missing_source_refuses_from_real_consumer(self):
        for field in ("images", "publisher_sources"):
            changed = copy.deepcopy(self.receipt)
            changed["observations"]["publication_measurement"]["observations"][
                "publication_registry"
            ][field].pop("worker")
            self.raw = json.dumps(changed, sort_keys=True).encode()
            self.manifest["criteria"]["S09-AC-02"]["sha256"] = hashlib.sha256(
                self.raw
            ).hexdigest()
            with self.subTest(field=field), self.assertRaises(ValueError):
                self.consume()

    def test_protected_cli_emits_private_not_run_criterion_observation(self):
        with tempfile.TemporaryDirectory() as temporary:
            config = Path(temporary) / "config.json"
            manifest = Path(temporary) / "manifest.json"
            output = Path(temporary) / "observation.json"
            config.write_text(json.dumps({"source_revision": self.revision}))
            manifest.write_text(json.dumps(self.manifest))
            config.chmod(0o600)
            manifest.chmod(0o600)
            with patch.object(self.source, "collect", return_value=self.measurement):
                result = self.source.main(
                    [
                        "--config",
                        str(config),
                        "--manifest",
                        str(manifest),
                        "--revision",
                        self.revision,
                        "--phase",
                        "publication",
                        "--output",
                        str(output),
                    ]
                )
            self.assertEqual(result, 0)
            self.assertEqual(output.stat().st_mode & 0o777, 0o600)
            self.assertEqual(json.loads(output.read_text())["outcome"], "not-run")


if __name__ == "__main__":
    unittest.main()
