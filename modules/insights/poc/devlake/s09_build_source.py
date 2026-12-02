"""Produce one pinned clean-build criterion from inspected OCI layouts."""

import argparse
import hashlib
import json
import os
import re
import stat
import subprocess
import tempfile
from pathlib import Path

import verify_campaign
from scripts import verify_poc


ROOT = Path(__file__).resolve().parents[4]
MAPPING = (
    ROOT / "docs/engineering-insights/devlake-poc/delivery-flow/acceptance-mapping.json"
)
SCHEMA = ROOT / "modules/insights/poc/devlake/schema-manifest.json"
LOCK = ROOT / "modules/connectors/devlake/source-lock.json"
DIGEST = re.compile(r"[0-9a-f]{64}\Z")
IMAGE_DIGEST = re.compile(r"sha256:[0-9a-f]{64}\Z")
REFERENCE = "modules/insights/tests/devlake_poc/test_s09.py::test_source_build"
RETRY_REFERENCE = "modules/insights/tests/devlake_poc/test_s09.py::test_failed_build_retry"


def _inspected_images(result, revision, schema_digest, patches_digest, upstream, platform):
    images = result.get("images") if isinstance(result, dict) else None
    if (
        not isinstance(result, dict)
        or result.get("revision") != revision
        or not isinstance(images, dict)
        or set(images) != {"api", "worker"}
    ):
        raise ValueError("independently inspected clean-build inventory differs")
    for component in ("api", "worker"):
        image = images[component]
        if (
            not isinstance(image, dict)
            or set(image)
            != {"digest", "schema_sha256", "patches_sha256", "upstream", "platform", "runtime"}
            or not isinstance(image["digest"], str)
            or not IMAGE_DIGEST.fullmatch(image["digest"])
            or image["schema_sha256"] != schema_digest
            or image["patches_sha256"] != patches_digest
            or image["upstream"] != upstream
            or image["platform"] != platform
        ):
            raise ValueError("independently inspected clean-build inventory differs")
    if images["api"]["runtime"] != {
        "no_dsn_health": True,
        "linked_provider_functions": 3,
        "linked_symbols": 3,
        "linked_function_names": [
            "plugins/github/api.RemoteScopes", "plugins/jira/api.RemoteScopes",
            "adp/providers.Discover",
        ],
    } or images["worker"]["runtime"] != {
        "verify_package": True,
        "linked_extractors": 2,
        "linked_symbols": 2,
    }:
        raise ValueError(
            "independently inspected clean-build runtime probes are missing"
        )
    if images["api"]["digest"] == images["worker"]["digest"]:
        raise ValueError("independently inspected component images are not distinct")
    return images


def rejected_build_inputs(lock, revision, execute=subprocess.run):
    """Observe real entry-point rejection, without claiming S09-AC-03 completion.

    The following clean builds are the corrected retry. Patch conflicts, failed
    required checks, interrupted publication and ledger cleanup remain separate
    evidence; these local input probes do not exercise those behaviors.
    """
    probes = []
    with tempfile.TemporaryDirectory(prefix="devlake-rejected-build-") as directory:
        workspace = Path(directory)
        for case, expected in (
            ("moving_upstream_ref", "upstream revision must be a full commit SHA"),
            ("changed_patch_digest", "patch digest mismatch"),
        ):
            changed = json.loads(json.dumps(lock))
            if case == "moving_upstream_ref":
                changed["upstream"]["revision"] = "main"
            else:
                digest = changed["patches"][0]["sha256"]
                changed["patches"][0]["sha256"] = ("0" if digest[0] != "0" else "1") + digest[1:]
            content = json.dumps(changed, sort_keys=True).encode()
            lock_path = workspace / (case + ".json")
            lock_path.write_bytes(content)
            for component in ("api", "worker"):
                output = workspace / (case + "-" + component + ".oci")
                staged = workspace / (case + "-" + component + "-source")
                result = execute(
                    [str(ROOT / "modules/connectors/devlake/scripts/build.sh"),
                     "--lock", str(lock_path), "--customization", revision,
                     "--component", component, "--output", str(output),
                     "--destination", str(staged)],
                    cwd=ROOT, capture_output=True, timeout=30, check=False,
                )
                # A nonzero exit alone could be a broken runner. Check the exact
                # expected rejection and independently inspect both destinations.
                if (result.returncode != 1 or result.stdout != b"" or
                        result.stderr != ("DevLake source rejected: " + expected + "\n").encode() or
                        output.exists() or output.is_symlink() or staged.exists() or staged.is_symlink()):
                    raise ValueError("invalid build input did not reject before source or OCI output")
                probes.append({"input": case, "component": component,
                               "lock_sha256": hashlib.sha256(content).hexdigest(),
                               "exit_code": result.returncode,
                               "source_present": False, "oci_present": False})
    return {"scope": "build-input-rejection-only", "probes": probes}


def observe(manifest, plan, verify=verify_poc.verify):
    pins = verify_campaign._pilot_pins(manifest)
    row = verify_campaign.required_pilot_criteria(plan).get("S09-AC-01")
    if (
        not isinstance(row, dict)
        or row.get("scenario_reference") != REFERENCE
        or row.get("scenario_id") != "SCN-01"
    ):
        raise ValueError("S09 clean-build criterion differs from frozen mapping")
    revision = subprocess.check_output(
        ["git", "rev-parse", "HEAD"], cwd=ROOT, text=True, timeout=15
    ).strip()
    if revision != pins["source_revision"]:
        raise ValueError(
            "S09 clean-build source revision differs from protected manifest"
        )
    lock = json.loads(LOCK.read_bytes())
    schema_digest = hashlib.sha256(SCHEMA.read_bytes()).hexdigest()
    if (
        not isinstance(lock, dict)
        or not isinstance(lock.get("upstream"), dict)
        or not isinstance(lock["upstream"].get("revision"), str)
        or not isinstance(lock.get("platform"), str)
        or not DIGEST.fullmatch(schema_digest)
    ):
        raise ValueError("S09 clean-build source lock is incomplete")
    patches_digest = verify_poc.patch_inventory(ROOT, lock)
    rejected = rejected_build_inputs(lock, revision)
    runs = []
    for _ in range(2):
        try:
            images = _inspected_images(
                verify(),
                revision,
                schema_digest,
                patches_digest,
                lock["upstream"]["revision"],
                lock["platform"],
            )
        except (
            OSError,
            ValueError,
            subprocess.CalledProcessError,
            subprocess.TimeoutExpired,
        ):
            return {
                **pins,
                "criterion_id": "S09-AC-01",
                "scenario_id": "SCN-01",
                "observer": "independent-clean-build-source",
                "evidence_ref": REFERENCE,
                "outcome": "fail",
                "observations": {
                    "build_input_recovery": rejected,
                    "clean_build": {
                        "scope": "two-independent-clean-workspace-builds",
                        "runs": runs,
                        "failed_build": len(runs) + 1,
                    }
                },
            }
        runs.append(images)
    return {
        **pins,
        "criterion_id": "S09-AC-01",
        "scenario_id": "SCN-01",
        "observer": "independent-clean-build-source",
        "evidence_ref": REFERENCE,
        "outcome": "pass",
        "observations": {
            "build_input_recovery": rejected,
            "clean_build": {
                "scope": "two-independent-clean-workspace-builds",
                "runs": runs,
            }
        },
    }


def retry_receipt(clean_build, plan, invocation_sha256):
    """Bind the observed failed build entry points to their corrected builds."""
    row = verify_campaign.required_pilot_criteria(plan).get("S09-AC-03")
    if (not isinstance(row, dict) or row.get("scenario_reference") != RETRY_REFERENCE or
            row.get("scenario_id") != "SCN-03" or not isinstance(invocation_sha256, str) or
            not DIGEST.fullmatch(invocation_sha256)):
        raise ValueError("S09 failed-build retry differs from frozen mapping")
    verify_campaign._s09_clean_build_receipt(clean_build, {
        "scenario_reference": REFERENCE})
    observations = clean_build.get("observations", {})
    rejected = observations.get("build_input_recovery", {})
    probes = rejected.get("probes") if isinstance(rejected, dict) else None
    builds = observations.get("clean_build", {})
    runs = builds.get("runs") if isinstance(builds, dict) else None
    failed = (rejected.get("scope") == "build-input-rejection-only" and
              isinstance(probes, list) and len(probes) == 4 and
              [(probe.get("input"), probe.get("component")) for probe in probes if isinstance(probe, dict)] ==
              [(case, component) for case in ("moving_upstream_ref", "changed_patch_digest")
               for component in ("api", "worker")] and
              all(probe.get("exit_code") == 1 and probe.get("source_present") is False and
                  probe.get("oci_present") is False and isinstance(probe.get("lock_sha256"), str) and
                  DIGEST.fullmatch(probe["lock_sha256"]) for probe in probes if isinstance(probe, dict)))
    succeeded = (clean_build.get("outcome") == "pass" and isinstance(runs, list) and
                 len(runs) == 2 and all(isinstance(run, dict) for run in runs))
    return {
        **{name: clean_build[name] for name in ("source_revision", "definition_revision", "run_id",
                                                "run_attempt", "component_digests")},
        "criterion_id": "S09-AC-03", "scenario_id": "SCN-03",
        "observer": "independent-failed-build-retry-source", "evidence_ref": RETRY_REFERENCE,
        "outcome": "pass" if failed and succeeded else "fail",
        "observations": {"build_retry": {
            "scope": "same-pinned-source-operation", "failed_attempts": probes if failed else [],
            "successful_builds": runs if succeeded else [],
            "clean_build_sha256": hashlib.sha256(json.dumps(clean_build, sort_keys=True).encode()).hexdigest(),
            "native_invocation_sha256": invocation_sha256,
        }},
    }


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Inspect two independent S09 clean builds"
    )
    parser.add_argument("--manifest", type=Path, required=True)
    parser.add_argument("--plan", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--retry-output", type=Path)
    parser.add_argument("--native-config", type=Path)
    parser.add_argument("--fixture-config", type=Path)
    args = parser.parse_args(argv)
    if (
        os.environ.get("GITHUB_ACTIONS") != "true"
        or os.environ.get("GITHUB_REPOSITORY") != "aws-e/adp"
    ):
        raise ValueError("protected S09 source workflow context is required")
    if (
        args.manifest.is_symlink()
        or not args.manifest.is_file()
        or args.manifest.stat().st_uid != os.getuid()
        or stat.S_IMODE(args.manifest.stat().st_mode) & 0o077
    ):
        raise ValueError("private campaign manifest is required")
    if args.output.is_symlink() or not args.output.parent.is_dir():
        raise ValueError("private observation destination is required")
    if args.retry_output is not None and (
        args.retry_output == args.output or args.retry_output.is_symlink() or
        not args.retry_output.parent.is_dir()
    ):
        raise ValueError("private retry observation destination is required")
    if args.retry_output is not None and (args.native_config is None or args.fixture_config is None):
        raise ValueError("pinned native repair selection is required before build retry")
    manifest = verify_campaign._load_document(args.manifest, "manifest")
    if os.environ.get("SOURCE_REVISION") != manifest.get("source_revision"):
        raise ValueError("S09 checkout does not match protected source selection")
    mapping = args.plan.read_bytes()
    pinned = subprocess.check_output(
        ["git", "show", "HEAD:" + str(args.plan.resolve().relative_to(ROOT))],
        cwd=ROOT,
        timeout=15,
    )
    if (
        pinned != mapping
        or manifest.get("acceptance_mapping_sha256")
        != hashlib.sha256(mapping).hexdigest()
    ):
        raise ValueError("S09 clean-build mapping differs from accepted checkout")
    invocation_sha256 = None
    if args.retry_output is not None:
        import native_recovery
        from provider_profile_source import private_json
        operation = native_recovery.preflight(
            private_json(args.native_config), manifest, private_json(args.fixture_config))
        invocation_sha256 = hashlib.sha256(operation["invocation_id"].encode()).hexdigest()
    receipt = observe(
        manifest, verify_campaign._load_document(args.plan, "acceptance plan")
    )
    descriptor = os.open(
        args.output, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600
    )
    with os.fdopen(descriptor, "w") as output:
        json.dump(receipt, output, sort_keys=True)
    if args.retry_output is not None:
        descriptor = os.open(
            args.retry_output, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600
        )
        with os.fdopen(descriptor, "w") as output:
            json.dump(retry_receipt(receipt, verify_campaign._load_document(args.plan, "acceptance plan"),
                                    invocation_sha256),
                      output, sort_keys=True)


if __name__ == "__main__":
    main()
