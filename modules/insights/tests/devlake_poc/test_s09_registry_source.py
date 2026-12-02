"""Read-only S09 registry source: selected observer and manifest-level proof."""

import copy
import hashlib
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[4]
SOURCE = ROOT / "modules/insights/poc/devlake"


class PublicationRegistrySourceTests(unittest.TestCase):
    def setUp(self):
        sys.path.insert(0, str(SOURCE))
        self.addCleanup(lambda: sys.path.remove(str(SOURCE)))
        import infrastructure_source

        self.source = infrastructure_source
        self.revision = subprocess.check_output(
            ["git", "rev-parse", "HEAD"], cwd=ROOT, text=True
        ).strip()
        self.account = "000000000000"
        self.region = "us-east-1"
        self.raw = json.dumps(
            {
                "schemaVersion": 2,
                "mediaType": "application/vnd.oci.image.manifest.v1+json",
                "config": {
                    "mediaType": "application/vnd.oci.image.config.v1+json",
                    "size": 100,
                    "digest": "sha256:" + "d" * 64,
                },
                "layers": [
                    {
                        "mediaType": "application/vnd.oci.image.layer.v1.tar+gzip",
                        "size": 200,
                        "digest": "sha256:" + "e" * 64,
                    },
                    {
                        "mediaType": "application/vnd.oci.image.layer.v1.tar+gzip",
                        "size": 300,
                        "digest": "sha256:" + "f" * 64,
                    },
                ],
            },
            separators=(",", ":"),
        )
        digest = "sha256:" + hashlib.sha256(self.raw.encode()).hexdigest()
        schema = hashlib.sha256(self.source.publish.SCHEMA.read_bytes()).hexdigest()
        self.config = {
            "account": self.account,
            "region": self.region,
            "role": "observer-role",
            "publisher_role": "publisher-role",
            "label": "selected-observer",
            "receipts": {
                component: {
                    "component": component,
                    "revision": self.revision,
                    "image_digest": digest,
                    "repository_uri": (
                        f"{self.account}.dkr.ecr.{self.region}.amazonaws.com/devlake-poc/{component}"
                    ),
                    "schema_sha256": schema,
                    "sbom_sha256": "c" * 64,
                }
                for component in ("api", "worker")
            },
        }
        self.calls = []

    def broker(self, label, *args):
        self.assertEqual(label, "selected-observer")
        self.calls.append(args)
        if args[:3] == ("aws", "sts", "get-caller-identity"):
            return json.dumps(
                {
                    "Account": self.account,
                    "Arn": f"arn:aws:sts::{self.account}:assumed-role/observer-role/session",
                }
            )
        if args[:3] == ("aws", "ecr", "describe-repositories"):
            repository = args[args.index("--repository-names") + 1]
            return json.dumps(
                {
                    "repositories": [
                        {
                            "registryId": self.account,
                            "repositoryUri": f"{self.account}.dkr.ecr.{self.region}.amazonaws.com/{repository}",
                            "imageTagMutability": "IMMUTABLE",
                        }
                    ]
                }
            )
        if args[:3] == ("aws", "ecr", "batch-get-image"):
            repository = args[args.index("--repository-name") + 1]
            component = repository.rsplit("/", 1)[1]
            return json.dumps(
                {
                    "failures": [],
                    "images": [
                        {
                            "registryId": self.account,
                            "repositoryName": repository,
                            "imageId": {
                                "imageTag": self.revision + "-" + component,
                                "imageDigest": self.config["receipts"][component][
                                    "image_digest"
                                ],
                            },
                            "imageManifest": self.raw,
                        }
                    ],
                }
            )
        self.fail(f"unexpected broker operation: {args}")

    def test_separate_selected_role_reads_both_immutable_image_manifests(self):
        result = self.source.publication_registry(
            self.config, self.revision, self.broker
        )
        self.assertEqual(result["scope"], "independent-ecr-manifest-only")
        self.assertEqual(set(result["images"]), {"api", "worker"})
        self.assertNotIn("outcome", result)
        self.assertEqual(len(self.calls), 5)
        self.assertEqual(self.calls[0][:3], ("aws", "sts", "get-caller-identity"))
        self.assertEqual(
            result["images"]["api"]["manifest_sha256"],
            hashlib.sha256(self.raw.encode()).hexdigest(),
        )

    def test_publisher_artifacts_bind_receipts_before_independent_registry_readback(
        self,
    ):
        self.config["publisher_artifacts"] = {
            component: {"artifact_id": str(number), "sha256": "a" * 64}
            for component, number in (("api", 23), ("worker", 24))
        }
        calls = []

        def read(artifact_id, digest, revision, component):
            calls.append((component, artifact_id))
            return self.config["receipts"][component].copy(), {
                "artifact_id": artifact_id,
                "sha256": digest,
                "run_id": 12,
                "run_attempt": 2,
            }

        result = self.source.publication_registry(
            self.config, self.revision, self.broker, read
        )
        self.assertEqual(calls, [("api", "23"), ("worker", "24")])
        self.assertEqual(set(result["publisher_sources"]), {"api", "worker"})
        self.assertNotIn("outcome", result)
        self.calls.clear()

        def forged(artifact_id, digest, revision, component):
            return {
                **self.config["receipts"][component],
                "image_digest": "sha256:" + "f" * 64,
            }, {}

        with self.assertRaisesRegex(ValueError, "protected publisher receipt differs"):
            self.source.publication_registry(
                self.config, self.revision, self.broker, forged
            )
        self.assertEqual(self.calls, [])

    def test_selected_registry_blob_inspection_preserves_checked_image_identity(self):
        self.config["inspect_content"] = True
        content = {
            "scope": "independent-ecr-oci-content-inspection",
            "image_digest": self.config["receipts"]["api"]["image_digest"],
            "schema_sha256": self.config["receipts"]["api"]["schema_sha256"],
        }
        with patch.object(
            self.source.s09_registry_image, "inspect", return_value=content
        ) as inspected:
            result = self.source.publication_registry(
                self.config, self.revision, self.broker
            )
        self.assertEqual(result["scope"], "independent-ecr-oci-content-inspection")
        self.assertEqual(result["images"]["worker"]["content"], content)
        self.assertEqual(inspected.call_count, 2)
        self.assertNotIn("outcome", result)

    def test_wrong_pins_or_self_observation_refuse_before_credentials(self):
        for change in (
            lambda config: config.update(role="publisher-role"),
            lambda config: config["receipts"].pop("worker"),
            lambda config: config["receipts"]["worker"].update(revision="a" * 40),
            lambda config: config["receipts"]["api"].update(image_digest="invalid"),
            lambda config: config["receipts"]["api"].update(
                repository_uri="other/repository"
            ),
        ):
            config = copy.deepcopy(self.config)
            change(config)
            with self.subTest(change=change), self.assertRaises(ValueError):
                self.source.publication_registry(config, self.revision, self.broker)
            self.assertEqual(self.calls, [])

    def test_wrong_observer_identity_refuses_before_registry_access(self):
        def foreign(label, *args):
            self.calls.append(args)
            return json.dumps(
                {
                    "Account": self.account,
                    "Arn": f"arn:aws:sts::{self.account}:assumed-role/publisher-role/session",
                }
            )

        with self.assertRaisesRegex(ValueError, "exact role differs"):
            self.source.publication_registry(self.config, self.revision, foreign)
        self.assertEqual(len(self.calls), 1)

    def test_mutable_or_forged_registry_readback_refuses(self):
        for kind in ("mutable", "foreign", "tag", "digest", "manifest", "missing"):
            self.calls.clear()

            def corrupted(label, *args, kind=kind):
                raw = self.broker(label, *args)
                if args[:3] == ("aws", "ecr", "describe-repositories") and kind in (
                    "mutable",
                    "foreign",
                ):
                    response = json.loads(raw)
                    field = "imageTagMutability" if kind == "mutable" else "registryId"
                    response["repositories"][0][field] = "changed"
                    return json.dumps(response)
                if args[:3] == ("aws", "ecr", "batch-get-image") and kind not in (
                    "mutable",
                    "foreign",
                ):
                    response = json.loads(raw)
                    image = response["images"][0]
                    if kind == "tag":
                        image["imageId"]["imageTag"] = "other"
                    elif kind == "digest":
                        image["imageId"]["imageDigest"] = "sha256:" + "b" * 64
                    elif kind == "manifest":
                        image["imageManifest"] = "{}"
                    else:
                        response["images"] = []
                    return json.dumps(response)
                return raw

            with self.subTest(kind=kind), self.assertRaises(ValueError):
                self.source.publication_registry(self.config, self.revision, corrupted)

    def test_malformed_registry_responses_refuse_cleanly(self):
        for operation in ("describe-repositories", "batch-get-image"):
            for payload in ("null", "[]", '"unexpected"', "{}"):

                def corrupted(label, *args, operation=operation, payload=payload):
                    if args[:3] == ("aws", "ecr", operation):
                        return payload
                    return self.broker(label, *args)

                with (
                    self.subTest(operation=operation, payload=payload),
                    self.assertRaises(ValueError),
                ):
                    self.source.publication_registry(
                        self.config, self.revision, corrupted
                    )

    def test_consistently_hashed_but_invalid_oci_descriptor_refuses(self):
        manifest = json.loads(self.raw)
        manifest["layers"][0]["size"] = True
        malformed = json.dumps(manifest, separators=(",", ":"))
        digest = "sha256:" + hashlib.sha256(malformed.encode()).hexdigest()
        for receipt in self.config["receipts"].values():
            receipt["image_digest"] = digest

        def corrupted(label, *args):
            if args[:3] == ("aws", "ecr", "batch-get-image"):
                response = json.loads(self.broker(label, *args))
                response["images"][0]["imageManifest"] = malformed
                return json.dumps(response)
            return self.broker(label, *args)

        with self.assertRaisesRegex(ValueError, "OCI manifest is incomplete"):
            self.source.publication_registry(self.config, self.revision, corrupted)

    def test_protected_publisher_role_mismatch_refuses_before_checkout(self):
        with (
            patch.dict(os.environ, {"ADP_DEVLAKE_PUBLISH_ROLE": "other-publisher"}),
            patch.object(self.source.subprocess, "check_output") as checkout,
        ):
            with self.assertRaisesRegex(ValueError, "protected selection"):
                self.source.collect(
                    {"source_revision": self.revision, "publication": self.config},
                    self.revision,
                    "publication",
                )
            checkout.assert_not_called()

    def test_publication_phase_requires_pinned_checkout(self):
        with (
            patch.dict(os.environ, {"ADP_DEVLAKE_PUBLISH_ROLE": "publisher-role"}),
            patch.object(self.source.subprocess, "check_output", return_value="a" * 40),
            self.assertRaisesRegex(ValueError, "checkout differs"),
        ):
            self.source.collect(
                {
                    "source_revision": self.revision,
                    "publication": {
                        **self.config,
                        "publisher_artifacts": {},
                        "inspect_content": True,
                    },
                },
                self.revision,
                "publication",
            )
        with (
            patch.dict(os.environ, {"ADP_DEVLAKE_PUBLISH_ROLE": "publisher-role"}),
            patch.object(
                self.source.subprocess, "check_output", return_value=self.revision
            ),
            patch.object(
                self.source, "publication_registry", return_value={"scope": "checked"}
            ),
        ):
            result = self.source.collect(
                {
                    "source_revision": self.revision,
                    "publication": {
                        **self.config,
                        "publisher_artifacts": {},
                        "inspect_content": True,
                    },
                },
                self.revision,
                "publication",
            )
        self.assertEqual(
            result["observations"]["publication_registry"], {"scope": "checked"}
        )

    def test_protected_precheckout_gate_accepts_only_approved_default_branch_commit(
        self,
    ):
        workflow = (
            ROOT / ".github/workflows/devlake-poc-infrastructure-source.yml"
        ).read_text()
        script = workflow.split("      - name: Verify protected publication source", 1)[
            1
        ]
        script = script.split("        run: |\n", 1)[1].split(
            "      - uses: actions/checkout@v4", 1
        )[0]
        script = "\n".join(line[10:] for line in script.splitlines())
        with tempfile.TemporaryDirectory() as directory:
            subprocess.run(["git", "init", "-q", directory], check=True)
            subprocess.run(
                [
                    "git",
                    "-C",
                    directory,
                    "-c",
                    "user.name=Test",
                    "-c",
                    "user.email=test@example.invalid",
                    "commit",
                    "--allow-empty",
                    "-qm",
                    "approved",
                ],
                check=True,
            )
            approved = subprocess.check_output(
                ["git", "-C", directory, "rev-parse", "HEAD"], text=True
            ).strip()
            for requested, selected, expected in (
                (approved, approved, 0),
                ("b" * 40, approved, 1),
                ("b" * 40, "b" * 40, 1),
            ):
                environment = {
                    **os.environ,
                    "SOURCE_REVISION": requested,
                    "APPROVED_REVISION": selected,
                    "GITHUB_SHA": approved,
                }
                result = subprocess.run(
                    ["bash", "-e", "-c", script],
                    cwd=directory,
                    env=environment,
                    check=False,
                    capture_output=True,
                    text=True,
                )
                with self.subTest(requested=requested, selected=selected):
                    self.assertEqual(result.returncode == 0, expected == 0)

    def test_protected_phase_emits_separate_artifact_from_pinned_source(self):
        workflow = (
            ROOT / ".github/workflows/devlake-poc-infrastructure-source.yml"
        ).read_text()
        self.assertIn("options: [active, finalized, publication, s02-mode, s02-criterion]", workflow)
        self.assertIn("vars.ADP_DEVLAKE_PUBLICATION_SOURCE_REVISION", workflow)
        self.assertIn(
            'git merge-base --is-ancestor "$SOURCE_REVISION" "$GITHUB_SHA"', workflow
        )
        self.assertLess(
            workflow.index("name: Verify protected publication source"),
            workflow.index("ref: ${{ inputs.source_revision }}"),
        )
        self.assertIn(
            "devlake-infrastructure-publication-${{ github.run_id }}", workflow
        )


if __name__ == "__main__":
    unittest.main()
