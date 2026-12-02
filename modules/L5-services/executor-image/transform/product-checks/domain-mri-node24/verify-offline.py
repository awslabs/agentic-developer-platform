"""Exercise the actual check-runner image offline; this is no native qualification."""

import argparse
import base64
from copy import deepcopy
from datetime import datetime, timezone
from hashlib import sha256
import json
from pathlib import Path
import re
import subprocess


def encoded(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":")).encode()


def run(image, source, directory):
    recipe = Path(__file__).resolve().parent
    policy = json.loads((recipe / "check-policy.json").read_text())
    contract = json.loads((recipe / "source-contract.json").read_text())
    observed = json.loads(
        subprocess.check_output(["docker", "image", "inspect", image])
    )
    if len(observed) != 1:
        raise ValueError("Select one locally built check image")
    installed = observed[0]
    if (
        installed.get("Os") != "linux"
        or installed.get("Architecture") != "amd64"
        or installed["Config"].get("User") != "10000:10000"
        or installed["Config"].get("Entrypoint")
        != ["python", "-m", "l5_services.adapters.transform.check_runner"]
    ):
        raise ValueError(
            "Local check image differs from the expected entry point or runtime"
        )
    files = {}
    for name, expected in contract["baseline_files"].items():
        data = (source / name).read_bytes()
        if sha256(data).hexdigest() != expected:
            raise ValueError(
                "The selected Product source differs from the immutable baseline: "
                + name
            )
        files[name] = base64.b64encode(data).decode()
    base = {
        key: policy[key] for key in ("bundle_sha256", "lock_sha256", "oracle_version")
    }
    base.update(
        command=policy["commands"][0],
        files=files,
        file_modes={name: "100644" for name in files},
    )
    root = contract["source_root"]
    target = deepcopy(base)
    package = json.loads(base64.b64decode(target["files"][root + "/package.json"]))
    package["engines"]["node"] = ">=24"
    target["files"][root + "/package.json"] = base64.b64encode(
        encoded(package) + b"\n"
    ).decode()
    modified_test = deepcopy(base)
    test_name = root + "/test/server.test.mjs"
    modified_test["files"][test_name] = base64.b64encode(
        base64.b64decode(files[test_name]) + b"\n// changed test\n"
    ).decode()
    regression = deepcopy(base)
    server_name = root + "/server.mjs"
    original_server = base64.b64decode(files[server_name])
    bad_server = original_server.replace(
        b"export function normalizeDomain(value) {",
        b"export function normalizeDomain(value) {\n  return 'example.com';",
        1,
    )
    if bad_server == original_server:
        raise ValueError("Regression probe no longer targets the pinned source")
    regression["files"][server_name] = base64.b64encode(bad_server).decode()
    wrong_policy = {**base, "bundle_sha256": "0" * 64}
    unrelated_package = deepcopy(base)
    package["dependencies"] = {"unselected": "1.0.0"}
    unrelated_package["files"][root + "/package.json"] = base64.b64encode(
        encoded(package)
    ).decode()
    cases = [
        ("original-baseline", base, True),
        ("local-engine-only-probe", target, True),
        ("changed-readonly-test", modified_test, False),
        ("source-behavior-regression", regression, False),
        ("mismatched-policy", wrong_policy, False),
        ("unrelated-package-change", unrelated_package, False),
    ]
    failure_markers = {
        "changed-readonly-test": b"Read-only Product source changed",
        "source-behavior-regression": b"Missing expected exception",
        "mismatched-policy": b"Transform check image does not contain the selected test policy",
        "unrelated-package-change": b"Unrelated Product package fields changed",
    }
    directory.mkdir(parents=True, mode=0o700)
    observations = []
    for name, payload, expected_pass in cases:
        case = directory / name
        inputs = case / "input"
        inputs.mkdir(parents=True, mode=0o755)
        inputs.chmod(0o755)
        raw = encoded(payload)
        (inputs / "part-0000").write_bytes(raw)
        (inputs / "part-0000").chmod(0o644)
        command = [
            "docker",
            "run",
            "--rm",
            "--network",
            "none",
            "--read-only",
            "--cap-drop",
            "ALL",
            "--security-opt",
            "no-new-privileges",
            "--pids-limit",
            "128",
            "--memory",
            "512m",
            "--cpus",
            "2",
            "--user",
            "10000:10000",
            "--tmpfs",
            "/work:rw,nosuid,nodev,noexec,mode=0700,uid=10000,gid=10000",
            "--mount",
            f"type=bind,src={inputs.resolve()},dst=/input,readonly",
            installed["Id"],
            "--input-sha256=" + sha256(raw).hexdigest(),
        ]
        result = subprocess.run(command, capture_output=True, timeout=150)
        logs = {}
        for stream in ("stdout", "stderr"):
            content = getattr(result, stream)
            (case / (stream + ".log")).write_bytes(content)
            logs[stream] = {
                "path": str(case / (stream + ".log")),
                "bytes": len(content),
                "sha256": sha256(content).hexdigest(),
            }
        counts = re.findall(rb"^# pass (\d+)\r?$", result.stdout, re.MULTILINE)
        passed = int(counts[0]) if len(counts) == 1 else None
        case_pass = result.returncode == 0 and passed == 2
        marker = failure_markers.get(name)
        failure_observed = (
            result.returncode != 0
            and marker is not None
            and marker in result.stdout + result.stderr
        )
        valid = case_pass if expected_pass else failure_observed
        observations.append(
            {
                "case": name,
                "expected_pass": expected_pass,
                "expectation_met": valid,
                "exit_code": result.returncode,
                "passed_tests": passed,
                "expected_failure": marker.decode() if marker else None,
                "input_sha256": sha256(raw).hexdigest(),
                "command": command,
                **logs,
            }
        )
    receipt = {
        "schema_version": 1,
        "kind": "operator-offline-check-image-verification",
        "observed_at": datetime.now(timezone.utc).isoformat(),
        "source_revision": contract["source_revision"],
        "source_root": root,
        "local_image_id": installed["Id"],
        "runtime": contract["runtime"],
        "bundle_sha256": policy["bundle_sha256"],
        "lock_sha256": policy["lock_sha256"],
        "harness_sha256": sha256(Path(__file__).read_bytes()).hexdigest(),
        "qualification": "not_performed",
        "native_execution": "not_performed",
        "limitations": [
            "Demo package only",
            "Original tests mock upstream ADP HTTP",
            "Engine-only probe was edited locally, not produced by a provider",
            "No registry publication or installed-platform isolation proof",
        ],
        "cases": observations,
        "result": "passed"
        if all(row["expectation_met"] for row in observations)
        else "failed",
    }
    (directory / "receipt.json").write_text(json.dumps(receipt, indent=2) + "\n")
    return receipt


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--image", required=True)
    parser.add_argument("--source", required=True, type=Path)
    parser.add_argument("--evidence-directory", required=True, type=Path)
    arguments = parser.parse_args()
    receipt = run(arguments.image, arguments.source, arguments.evidence_directory)
    print(
        json.dumps(
            {
                "result": receipt["result"],
                "cases": [
                    {
                        key: row[key]
                        for key in (
                            "case",
                            "expectation_met",
                            "exit_code",
                            "passed_tests",
                        )
                    }
                    for row in receipt["cases"]
                ],
                "receipt": str(arguments.evidence_directory / "receipt.json"),
            },
            indent=2,
        )
    )
    raise SystemExit(0 if receipt["result"] == "passed" else 1)
