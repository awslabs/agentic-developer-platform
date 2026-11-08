"""Record S12's controlled authority route proof at the accepted source revision."""

import argparse
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile

import policy_realm_oracle
import verify_campaign
from provider_profile_source import private_json

ROOT = Path(__file__).resolve().parents[4]
MAPPING = ROOT / "docs/engineering-insights/devlake-poc/delivery-flow/acceptance-mapping.json"


def collect(criterion_id="S12-AC-02"):
    """Run real mounted routes; missing observations never count as success."""
    with tempfile.TemporaryDirectory(prefix="devlake-policy-realms-") as temporary:
        output = Path(temporary) / "observations.json"
        environment = {**os.environ, "ADP_DEVLAKE_POLICY_OBSERVATIONS": str(output),
                       "PYTHONPATH": os.pathsep.join(str(path) for path in (ROOT / "modules/gateway", ROOT,
                           ROOT / "modules/L5-services/src", ROOT / "libs/python/adp-common/src"))}
        result = subprocess.run(
            [sys.executable, "-c",
             "import sys, tests; tests.__path__.append(sys.argv.pop(1)); import pytest; "
             "raise SystemExit(pytest.main(sys.argv[1:]))", str(ROOT / "tests"), "-p", "tests.ci_sharding", "--import-mode=importlib",
             "-c", str(ROOT / "modules/gateway/pyproject.toml"), "-q", "-o", "addopts=",
             str(ROOT / policy_realm_oracle.REFERENCES[criterion_id][1].split("::")[0]) + "::" +
             policy_realm_oracle.REFERENCES[criterion_id][1].split("::")[1]],
            cwd=ROOT / "modules/gateway", env=environment,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=180, check=False,
        )
        paths = ([Path(str(output) + "." + name) for name in policy_realm_oracle.REPLAY_TRANSITIONS]
                 if criterion_id == "S12-AC-03" else [output])
        if result.returncode or any(not path.is_file() or path.stat().st_size > 1024 * 1024 for path in paths):
            raise ValueError("controlled policy routes did not produce complete observations")
        observed = ({"schema_version": "controlled-revocation-replay/1", "transitions": {
            name: private_json(path) for name, path in zip(policy_realm_oracle.REPLAY_TRANSITIONS, paths, strict=True)}}
            if criterion_id == "S12-AC-03" else private_json(output))
        policy_realm_oracle.VALIDATORS[criterion_id](observed)
        return observed


def observe(manifest, mapping, read=None, criterion_id="S12-AC-02"):
    pins = verify_campaign._pilot_pins(manifest)
    row = verify_campaign.required_pilot_criteria(mapping)[criterion_id]
    scenario, reference = policy_realm_oracle.REFERENCES[criterion_id]
    receipt = {**pins, "criterion_id": criterion_id, "scenario_id": scenario,
               "observer": "independent-policy-realm-source", "evidence_ref": reference,
               "outcome": "pass", "observations": {"scope": policy_realm_oracle.SCOPE,
                                                      "route_observations": read() if read else collect(criterion_id)}}
    policy_realm_oracle.validate_receipt(receipt, row, manifest)
    return receipt


def main(argv=None):
    parser = argparse.ArgumentParser(description="Observe controlled S12 authority routes; no cloud deployment")
    parser.add_argument("--manifest", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--criterion-id", choices=tuple(policy_realm_oracle.REFERENCES), default="S12-AC-02")
    args = parser.parse_args(argv)
    if os.environ.get("GITHUB_ACTIONS") != "true" or os.environ.get("GITHUB_REPOSITORY") != "aws-e/adp":
        raise ValueError("protected policy-realm source workflow context is required")
    manifest = private_json(args.manifest)
    revision = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True, timeout=15).strip()
    if manifest.get("source_revision") != revision or os.environ.get("SOURCE_REVISION") != revision:
        raise ValueError("policy-realm checkout differs from accepted source revision")
    unchanged = subprocess.run(
        ["git", "diff", "--quiet", "HEAD", "--", "modules/gateway", "modules/L5-services",
         "libs/python/adp-common", "tests/e2e/product_onboarding"], cwd=ROOT, timeout=15, check=False,
    )
    if unchanged.returncode:
        raise ValueError("policy-realm implementation differs from pinned checkout")
    raw = MAPPING.read_bytes()
    if manifest.get("acceptance_mapping_sha256") != hashlib.sha256(raw).hexdigest():
        raise ValueError("policy-realm mapping differs from accepted inventory")
    for path in (MAPPING, Path(__file__), Path(policy_realm_oracle.__file__), ROOT / policy_realm_oracle.REFERENCE.split("::")[0]):
        pinned = subprocess.check_output(["git", "show", "HEAD:" + str(path.resolve().relative_to(ROOT))], cwd=ROOT, timeout=15)
        if pinned != path.read_bytes():
            raise ValueError("policy-realm source differs from pinned checkout")
    receipt = observe(manifest, json.loads(raw), criterion_id=args.criterion_id)
    descriptor = os.open(args.output, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
    with os.fdopen(descriptor, "w") as stream:
        json.dump(receipt, stream, sort_keys=True, allow_nan=False)


if __name__ == "__main__":
    main()
