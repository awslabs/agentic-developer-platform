"""Controlled ECR and ledger transports through the real OCI publication inspector."""

import datetime
import hashlib
import importlib.util
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[4]
SOURCE = ROOT / "modules/insights/poc/devlake"
BUILD = ROOT / "modules/connectors/devlake/scripts/build.py"


class ConnectedPublicationTests(unittest.TestCase):
    def setUp(self):
        sys.path.insert(0, str(SOURCE))
        self.addCleanup(lambda: sys.path.remove(str(SOURCE)))
        import infrastructure_source

        self.source = infrastructure_source
        spec = importlib.util.spec_from_file_location("connected_build", BUILD)
        self.build = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.build)
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.revision = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip()
        self.account, self.region, self.label = "123456789012", "us-east-1", "selected-observer"
        self.schema = hashlib.sha256(self.source.publish.SCHEMA.read_bytes()).hexdigest()
        self.blobs = {}
        self.manifests = {}
        self.config = {
            "account": self.account, "region": self.region, "label": self.label,
            "role": "observer-role", "publisher_role": "publisher-role", "finalizer_role": "finalizer-role",
            "ledger_table": "protected-ledger", "inspect_content": True,
            "receipts": {}, "publisher_artifacts": {},
        }
        now = datetime.datetime.now(datetime.timezone.utc)
        self.checked_at = now.isoformat()
        self.pilot = "devlake-" + self.revision
        lock = json.loads(self.build.ROOT.joinpath("source-lock.json").read_bytes())
        for index, component in enumerate(("api", "worker"), 23):
            destination = Path(self.temporary.name) / component
            destination.mkdir()
            (destination / "LICENSE").write_text("fixture license\n")
            (destination / "NOTICE").write_text("fixture notice\n")
            self.build.stage(lock, destination, self.revision, component)
            binary = destination / "fixture-binary"
            binary.write_bytes(component.encode())
            layer = destination / "component.tar"
            self.build.write_layer(binary, destination / "backend/adp", layer, component)
            base = b"fixture base layer"

            def descriptor(content, media_type):
                digest = hashlib.sha256(content).hexdigest()
                self.blobs[digest] = content
                return {"digest": "sha256:" + digest, "size": len(content), "mediaType": media_type}

            config = json.dumps({
                "os": "linux", "architecture": lock["platform"].split("/")[1],
                "config": {"Entrypoint": ["/usr/local/bin/" + (
                    "connector-api" if component == "api" else "collector-worker")],
                    "Labels": {"org.opencontainers.image.revision": self.revision}},
            }).encode()
            raw = json.dumps({
                "schemaVersion": 2, "mediaType": "application/vnd.oci.image.manifest.v1+json",
                "config": descriptor(config, "application/vnd.oci.image.config.v1+json"),
                "layers": [descriptor(content, "application/vnd.oci.image.layer.v1.tar+gzip")
                           for content in (base, layer.read_bytes())],
            })
            digest = "sha256:" + hashlib.sha256(raw.encode()).hexdigest()
            uri = f"{self.account}.dkr.ecr.{self.region}.amazonaws.com/devlake-poc/{component}"
            self.config["receipts"][component] = {
                "component": component, "revision": self.revision, "image_digest": digest,
                "repository_uri": uri, "schema_sha256": self.schema, "sbom_sha256": "a" * 64,
            }
            self.manifests[component] = raw
            self.config["publisher_artifacts"][component] = {"artifact_id": str(index), "sha256": "b" * 64}
        self.record = {
            "pilot_id": self.pilot, "account": self.account, "region": self.region,
            "operator": "example-operator", "finalizer_revision": self.revision,
            "expires_at": (now + datetime.timedelta(hours=24)).isoformat(),
            "poll_seconds": 3600, "deadline_seconds": 7200,
            "artifacts": {component: {
                "repository_uri": receipt["repository_uri"], "digest": receipt["image_digest"],
                "tag": self.revision + "-" + component, "state": "registered",
            } for component, receipt in self.config["receipts"].items()},
            "probes": {mode: {"at": (now - datetime.timedelta(minutes=1)).isoformat(),
                              "role": "finalizer-role", "revision": self.revision}
                       for mode in ("scheduled", "manual")},
        }
        self.ledger_hash = hashlib.sha256(json.dumps(self.record, sort_keys=True).encode()).hexdigest()
        self.operations = []

    def publisher_read(self, artifact_id, sha256, revision, component):
        self.assertEqual(revision, self.revision)
        return self.config["receipts"][component].copy(), {
            "artifact_id": artifact_id, "sha256": sha256, "run_id": 12,
            "run_attempt": 2, "post_readback": {
                "pilot_id": self.pilot, "ledger_table": self.config["ledger_table"],
                "ledger_sha256": self.ledger_hash,
                "checked_at": self.checked_at, "operator": "example-operator",
            }, "preflight": {
                "pilot_id": self.pilot, "ledger_table": self.config["ledger_table"],
                "ledger_sha256": self.ledger_hash,
                "checked_at": self.checked_at, "operator": "example-operator",
            },
        }

    def broker(self, label, *arguments):
        self.assertEqual(label, self.label)
        self.operations.append(arguments[:3])
        service, operation = arguments[1:3]
        if service == "sts":
            result = {"Account": self.account,
                      "Arn": f"arn:aws:sts::{self.account}:assumed-role/observer-role/fixture"}
        elif service == "dynamodb":
            if operation == "describe-table":
                result = {"Table": {
                    "TableArn": f"arn:aws:dynamodb:{self.region}:{self.account}:table/protected-ledger",
                    "TableStatus": "ACTIVE", "KeySchema": [{"AttributeName": "pilot_id", "KeyType": "HASH"}],
                    "SSEDescription": {"Status": "ENABLED"}}}
            elif operation == "describe-continuous-backups":
                result = {"ContinuousBackupsDescription": {"PointInTimeRecoveryDescription": {
                    "PointInTimeRecoveryStatus": "ENABLED"}}}
            else:
                result = {"Item": {"pilot_id": {"S": self.pilot},
                                   "record": {"S": json.dumps(self.record, sort_keys=True)}}}
        elif operation == "describe-repositories":
            component = arguments[arguments.index("--repository-names") + 1].split("/")[-1]
            result = {"repositories": [{"registryId": self.account, "imageTagMutability": "IMMUTABLE",
                                        "repositoryUri": self.config["receipts"][component]["repository_uri"]}]}
        elif operation == "batch-get-image":
            component = arguments[arguments.index("--repository-name") + 1].split("/")[-1]
            result = {"failures": [], "images": [{
                "registryId": self.account, "repositoryName": "devlake-poc/" + component,
                "imageId": {"imageTag": self.revision + "-" + component,
                            "imageDigest": self.config["receipts"][component]["image_digest"]},
                "imageManifest": self.manifests[component]}]}
        elif operation == "get-download-url-for-layer":
            digest = arguments[arguments.index("--layer-digest") + 1]
            result = {"layerDigest": digest,
                      "downloadUrl": f"https://fixture.s3.{self.region}.amazonaws.com/blob?signature=fixture"}
        else:
            self.fail("unexpected selected operation")
        return json.dumps(result)

    def observe(self):
        inspector = self.source.s09_registry_image.inspect

        def download(url, destination, size, region):
            self.assertEqual(region, self.region)
            content = self.blobs[destination.name]
            self.assertEqual(len(content), size)
            destination.write_bytes(content)

        def inspect(*args, **kwargs):
            return inspector(*args, **kwargs, download=download)

        with patch.object(self.source.s09_registry_image, "inspect", side_effect=inspect):
            return self.source.publication_registry(self.config, self.revision, self.broker, self.publisher_read)

    def test_selected_ledger_and_actual_pulled_oci_content_qualify_publication(self):
        result = self.observe()
        self.assertEqual(result["preflight"]["scope"], "independent-ledger-prepublication")
        self.assertEqual(set(result["images"]), {"api", "worker"})
        self.assertEqual(sum(operation[1] == "ecr" for operation in self.operations), 10)
        self.assertEqual(result["images"]["api"]["content"]["schema_sha256"], self.schema)
        import verify_campaign
        mapping = ROOT / "docs/engineering-insights/devlake-poc/delivery-flow/acceptance-mapping.json"
        plan = json.loads(mapping.read_bytes())
        row = verify_campaign.required_pilot_criteria(plan)["S09-AC-02"]
        manifest = {"source_revision": self.revision, "definition_revision": "a" * 40,
                    "run_id": "321", "run_attempt": "1",
                    "component_digests": {name: "b" * 64 for name in verify_campaign.COMPONENTS},
                    "acceptance_mapping_sha256": hashlib.sha256(mapping.read_bytes()).hexdigest()}
        measured = {"scope": "live-source-measurement", "source_revision": self.revision,
                    "phase": "publication", "observed_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
                    "observations": {"publication_registry": result}}
        observation = self.source.publication_criterion(manifest, measured)
        raw = json.dumps(observation, sort_keys=True).encode()
        manifest["criteria"] = {"S09-AC-02": {"ref": "controlled", "sha256": hashlib.sha256(raw).hexdigest()}}
        summary = verify_campaign._criterion_document(manifest, {"S09-AC-02": row}, lambda ref: raw, "pilot")
        self.assertEqual(summary["criteria"]["S09-AC-02"]["outcome"], "pass")

    def test_stale_probe_changed_ledger_or_wrong_digest_refuses_before_oci_read(self):
        for change in ("probe", "digest", "ledger"):
            self.operations.clear()
            with self.subTest(change=change):
                if change == "probe":
                    self.record["probes"]["scheduled"]["at"] = "2000-01-01T00:00:00Z"
                elif change == "digest":
                    self.record["artifacts"]["worker"]["digest"] = "sha256:" + "f" * 64
                else:
                    self.record["operator"] = "foreign-operator"
                if change != "ledger":
                    self.ledger_hash = hashlib.sha256(json.dumps(self.record, sort_keys=True).encode()).hexdigest()
                with self.assertRaises(ValueError):
                    self.observe()
                self.assertFalse(any(operation[1] == "ecr" for operation in self.operations))
                self.record["probes"]["scheduled"]["at"] = (
                    datetime.datetime.fromisoformat(self.checked_at) - datetime.timedelta(minutes=1)).isoformat()
                self.record["artifacts"]["worker"]["digest"] = self.config["receipts"]["worker"]["image_digest"]
                self.record["operator"] = "example-operator"
                self.ledger_hash = hashlib.sha256(json.dumps(self.record, sort_keys=True).encode()).hexdigest()


if __name__ == "__main__":
    unittest.main()
