"""Read back versioned private CI evidence before accepting a protected client run."""

import base64
import hashlib
import io
import json
import os
import re
import subprocess
import tarfile
import tempfile
from collections import Counter
from pathlib import Path

from tests.e2e.tools.runner import CLIENTS, OPERATIONS, select_scenarios
from tests.e2e.tools.release_authorization import authorization_cases
from tests.e2e.tools.release_observer import from_environment as observer_from_environment


DIGEST = re.compile(r"[0-9a-f]{64}\Z")
VERSION = re.compile(r"[A-Za-z0-9._+=/-]{1,255}\Z")
MAX_EVIDENCE = 32 * 1024 * 1024


def require(condition):
    if not condition:
        raise ValueError("protected client evidence or independent readback is incomplete")


def fetch_s3(bucket, key):
    role = os.environ.get("CI_EVIDENCE_RUNNER_ROLE_ARN")
    token_file = os.environ.get("CI_EVIDENCE_RUNNER_TOKEN_FILE")
    require(bool(role and token_file and Path(token_file).is_file()))
    environ = dict(os.environ)
    for key_name in ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN", "AWS_PROFILE",
                     "AWS_DEFAULT_PROFILE", "AWS_CONTAINER_CREDENTIALS_FULL_URI",
                     "AWS_CONTAINER_CREDENTIALS_RELATIVE_URI", "AWS_CONTAINER_AUTHORIZATION_TOKEN",
                     "AWS_CONTAINER_AUTHORIZATION_TOKEN_FILE", "AWS_SECURITY_TOKEN"):
        environ.pop(key_name, None)
    environ.update(AWS_ROLE_ARN=role, AWS_WEB_IDENTITY_TOKEN_FILE=token_file,
                   AWS_EC2_METADATA_DISABLED="true", AWS_CONFIG_FILE="/dev/null",
                   AWS_SHARED_CREDENTIALS_FILE="/dev/null", BOTO_CONFIG="/dev/null")
    try:
        with tempfile.TemporaryDirectory(dir=os.environ["RUNNER_TEMP"]) as directory:
            destination = Path(directory) / "readback"
            result = subprocess.run(["aws", "s3api", "get-object", "--bucket", bucket, "--key", key,
                                     "--checksum-mode", "ENABLED", str(destination), "--output", "json"],
                                    env=environ, capture_output=True, text=True, check=True, timeout=120)
            require(destination.stat().st_size <= MAX_EVIDENCE)
            return destination.read_bytes(), json.loads(result.stdout)
    except (KeyError, OSError, subprocess.SubprocessError, json.JSONDecodeError):
        raise ValueError("protected evidence S3 readback unavailable") from None


def checked_object(bucket, key, version, sha, size, fetch):
    require(isinstance(version, str) and version != "null" and VERSION.fullmatch(version) and
            isinstance(sha, str) and DIGEST.fullmatch(sha) and type(size) is int and 0 < size <= MAX_EVIDENCE)
    data, metadata = fetch(bucket, key)
    digest = hashlib.sha256(data).digest()
    require(isinstance(metadata, dict) and metadata.get("VersionId") == version and
            metadata.get("ChecksumSHA256") == base64.b64encode(digest).decode() and
            metadata.get("ContentLength") == size == len(data) and digest.hex() == sha)
    return data


def archived_files(data, records):
    require(isinstance(records, list) and 2 <= len(records) <= 50)
    expected = {}
    for record in records:
        require(isinstance(record, dict) and isinstance(record.get("path"), str) and
                re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._/-]{0,150}", record["path"]) and
                ".." not in record["path"].split("/") and record["path"] not in expected and
                type(record.get("size")) is int and 0 < record["size"] <= MAX_EVIDENCE and
                isinstance(record.get("sha256"), str) and DIGEST.fullmatch(record["sha256"]))
        expected[record["path"]] = record
    require({"evidence.json", "junit.xml"} <= expected.keys() and sum(item["size"] for item in records) <= MAX_EVIDENCE)
    actual = {}
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as archive:
        for member in archive:
            require(member.isfile() and member.name in expected and member.name not in actual and
                    member.size == expected[member.name]["size"])
            contents = archive.extractfile(member).read(member.size + 1)
            require(len(contents) == member.size and
                    hashlib.sha256(contents).hexdigest() == expected[member.name]["sha256"])
            actual[member.name] = contents
    require(set(actual) == set(expected))
    return actual


def validate_rows(files, *, scenario, run_id, attempt, revision, gateway, gateway_image, facade_image,
                  authorization_binding, release_source_revision):
    require(isinstance(release_source_revision, str) and re.fullmatch(r"[0-9a-f]{40}", release_source_revision))
    report = json.loads(files["evidence.json"])
    expected_ids = [case.identifier for case in select_scenarios(scenario)]
    require(isinstance(report, dict) and report.get("evidence_schema") == "workflow-evaluation/v1" and
            report.get("schema_version") == 1 and report.get("live_attestation") is True and
            report.get("matrix_complete") is True and report.get("selected_scenario_ids") == expected_ids and
            report.get("harness_revision") == revision and report.get("github_run_id") == run_id and
            report.get("github_run_attempt") == attempt)
    target = {"gateway": gateway, "gateway_image": gateway_image, "facade_image": facade_image}
    require(report.get("deployed_revisions") == target)
    rows = report.get("scenarios")
    require(isinstance(rows, list) and rows and all(isinstance(row, dict) and row.get("status") == "pass" for row in rows))
    selected = [identifier for identifier in expected_ids if identifier.startswith("SCN-8067-")]
    require(bool(selected))
    expected = Counter((identifier, client, tool) for identifier in selected for client in CLIENTS
                       for tool in ({"SCN-8067-01": ("install",), "SCN-8067-02": OPERATIONS,
                                     "SCN-8067-03": ("faults",), "SCN-8067-04": ("evidence",)}[identifier]))
    client_rows = [row for row in rows if row.get("scenario_id") in selected]
    require(Counter((row.get("scenario_id"), row.get("client"), row.get("tool")) for row in client_rows) == expected)
    for row in client_rows:
        checksum = row.get("evidence_sha256")
        require(isinstance(checksum, str) and DIGEST.fullmatch(checksum) and
                hashlib.sha256(json.dumps({key: value for key, value in row.items() if key != "evidence_sha256"},
                                         sort_keys=True, separators=(",", ":"), allow_nan=False).encode()).hexdigest() == checksum)
        record = row.get("client_evidence", {})
        observations = row.get("observations", {})
        require(isinstance(record, dict) and isinstance(observations, dict) and
                record.get("schema") == "installed-client-evidence/v1" and
                record.get("scenario_id") == row["scenario_id"] and record.get("client") == row["client"] and
                record.get("cell_id") == row.get("cell_id") and record.get("status") == "pass" and
                record.get("acceptance_ids") == ["AC-" + row["scenario_id"][-2:]] and
                record.get("run") == {"id": run_id, "attempt": attempt} and
                record.get("target") == target and
                record.get("source") == {"harness_revision": revision, "gateway_revision": gateway,
                                         "invocation": observations.get("source")})
        require(isinstance(row.get("client_version"), str) and row["client_version"] and
                all(isinstance(observations.get(key), str) and DIGEST.fullmatch(observations[key])
                    for key in ("installed_cli_sha256", "installed_mcp_sha256", "discovery_sha256")))
        if row["scenario_id"] == "SCN-8067-01":
            require(observations.get("source") == "verified-installed-cli")
        elif row["scenario_id"] == "SCN-8067-02":
            require(observations.get("source") == ("installed-cli-mcp" if row["client"] == "cli"
                                                       else row["client"] + "-native-mcp"))
        if row["scenario_id"] != "SCN-8067-01":
            provider = observations.get("provider_observation", {})
            require(record.get("provider_source") == "provider-control-plane" and
                    isinstance(provider, dict) and provider.get("source") == "provider-control-plane" and
                    provider.get("assertion") == {"source": "provider-control-plane",
                                                   "operation": row["tool"], "passed": True} and
                    type(provider.get("provider_request_count")) is int and
                    provider["provider_request_count"] >= 0 and
                    row.get("cleanup", {}).get("status") == "confirmed" and
                    provider.get("cleanup") == row["cleanup"] and row["cleanup"].get("observed_at"))
        if row["scenario_id"] == "SCN-8067-01":
            window = observations.get("runtime_window", {})
            receipts = window.get("receipts", {})
            # Workflow definition/harness, gateway and released tools can have
            # different immutable revisions. Bind each to its trusted input;
            # the retained artifact cannot choose its own expected source.
            require(window.get("source_revision") == release_source_revision and isinstance(receipts, dict) and
                    {"gateway", "facade and reconciler"} <= set(window.get("components", [])) == set(receipts) and
                    all(isinstance(receipt, dict) and re.fullmatch(r"[0-9a-f]{40}", receipt.get("source_revision", "")) and
                        type(receipt.get("run_id")) is int and receipt["run_id"] > 0 and
                        type(receipt.get("run_attempt")) is int and receipt["run_attempt"] > 0
                        for receipt in receipts.values()) and
                    receipts["gateway"]["source_revision"] == gateway and
                    receipts["facade and reconciler"]["source_revision"] == release_source_revision)
    require("authorization.json" in files)
    authorization = json.loads(files["authorization.json"])
    require(isinstance(authorization_binding, dict) and
            set(authorization_binding) == {"account", "region", "cluster", "role", "group", "components"} and
            {"gateway", "facade and reconciler", "shared Lambda and Browser"} <=
            authorization_binding.get("components", {}).keys())
    expected_checks = [
        {"name": case.name, "expected": case.allowed, "observed": case.allowed, "pass": True}
        for case in authorization_cases(authorization_binding["components"])
    ]
    binding_sha = hashlib.sha256(json.dumps(authorization_binding, sort_keys=True,
                                             separators=(",", ":")).encode()).hexdigest()
    require(isinstance(authorization, dict) and authorization.get("version") == 1 and
            authorization.get("status") == "pass" and authorization.get("reason") == "verified" and
            authorization.get("definition_revision") == revision and
            authorization.get("workflow_run_id") == run_id and
            authorization.get("workflow_run_attempt") == attempt and
            authorization.get("binding_sha256") == binding_sha and
            authorization.get("identity") == {"aws_matches": True, "kubernetes_matches": True} and
            type(authorization.get("expected_checks")) is int and
            authorization["expected_checks"] == len(expected_checks) and
            authorization.get("checks") == expected_checks and
            all(type(check.get(field)) is bool for check in authorization["checks"]
                for field in ("expected", "observed", "pass")))
    if "SCN-8067-01" in selected:
        require({"runtime-before.json", "runtime-after.json"} <= files.keys())
        snapshots = [json.loads(files[f"runtime-{phase}.json"]) for phase in ("before", "after")]
        before, after = (snapshot.get("runtime") for snapshot in snapshots)
        require([snapshot.get("phase") for snapshot in snapshots] == ["before", "after"] and
                isinstance(before, dict) and before == after and
                before.get("gateway", {}).get("image") == gateway_image.rsplit("@", 1)[-1] and
                before.get("facade and reconciler", {}).get("image") == facade_image.rsplit("@", 1)[-1])
    return len(client_rows)


def verify_retained(uri, version, *, repository, account, run_id, attempt, revision, gateway,
                    gateway_image, facade_image, scenario, authorization_binding, release_source_revision, fetch=fetch_s3):
    require(re.fullmatch(r"[0-9]{12}", account) and re.fullmatch(r"[1-9][0-9]*", run_id) and
            re.fullmatch(r"[1-9][0-9]*", attempt) and re.fullmatch(r"[a-zA-Z0-9_.-]+/[a-zA-Z0-9_.-]+", repository) and
            re.fullmatch(r"[0-9a-f]{40}", revision) and re.fullmatch(r"[0-9a-f]{40}", gateway) and
            isinstance(release_source_revision, str) and re.fullmatch(r"[0-9a-f]{40}", release_source_revision) and
            isinstance(authorization_binding, dict) and authorization_binding.get("account") == account)
    bucket = f"adp-dev-ci-evidence-{account}"
    prefix = f"artifacts/14/{repository}/{run_id}/{attempt}/evaluate/tools-live-evaluation-{run_id}-{attempt}/"
    require(isinstance(uri, str) and re.fullmatch(re.escape(f"s3://{bucket}/{prefix}") +
                                                   r"[0-9a-f]{64}\.manifest\.json", uri))
    manifest_key = uri.removeprefix(f"s3://{bucket}/")
    manifest_sha = manifest_key.rsplit("/", 1)[-1].split(".", 1)[0]
    manifest_data, metadata = fetch(bucket, manifest_key)
    require(isinstance(version, str) and VERSION.fullmatch(version) and len(manifest_data) <= MAX_EVIDENCE and
            isinstance(metadata, dict) and metadata.get("VersionId") == version and
            metadata.get("ChecksumSHA256") == base64.b64encode(hashlib.sha256(manifest_data).digest()).decode() and
            metadata.get("ContentLength") == len(manifest_data) and hashlib.sha256(manifest_data).hexdigest() == manifest_sha)
    manifest = json.loads(manifest_data)
    require(isinstance(manifest, dict) and manifest.get("schema_version") == 1 and
            manifest.get("repository") == repository and manifest.get("run_id") == run_id and
            manifest.get("run_attempt") == attempt and manifest.get("job") == "evaluate" and
            manifest.get("name") == f"tools-live-evaluation-{run_id}-{attempt}" and
            manifest.get("retention_days") == 14 and manifest.get("checked_out_revision") == revision and
            manifest.get("workflow_revision") == revision and not manifest.get("missing_path_count"))
    artifact = manifest.get("artifact", {})
    require(isinstance(artifact, dict) and artifact.get("bucket") == bucket and
            isinstance(artifact.get("sha256"), str) and DIGEST.fullmatch(artifact["sha256"]) and
            artifact.get("key") == f'{prefix}{artifact["sha256"]}.tar.gz')
    payload = checked_object(bucket, artifact["key"], artifact.get("version_id"), artifact["sha256"],
                             artifact.get("size"), fetch)
    return validate_rows(archived_files(payload, manifest.get("files")), scenario=scenario, run_id=run_id,
                         attempt=attempt, revision=revision, gateway=gateway, gateway_image=gateway_image,
                         facade_image=facade_image, authorization_binding=authorization_binding,
                         release_source_revision=release_source_revision)


def main():
    env = os.environ
    try:
        observer = observer_from_environment(env)
        role = env["EXPECTED_ROLE"]
        role_match = re.fullmatch(rf"arn:aws:iam::{observer.account}:role/adp-([a-z0-9-]+)-tools-trusted-deployment", role)
        require(role_match is not None)
        binding = {"account": observer.account, "region": observer.region, "cluster": observer.cluster,
                   "role": role, "group": "adp:tools-release-" + role_match[1], "components": observer.components}
        count = verify_retained(env.get("CI_EVIDENCE_MANIFEST_URI"), env.get("CI_EVIDENCE_MANIFEST_VERSION"),
                                repository=env["GITHUB_REPOSITORY"], account=env["EXPECTED_ACCOUNT"],
                                run_id=env["GITHUB_RUN_ID"], attempt=env["GITHUB_RUN_ATTEMPT"],
                                revision=env["GITHUB_SHA"], gateway=env["GATEWAY_REVISION"],
                                gateway_image=env["GATEWAY_IMAGE"], facade_image=env["FACADE_IMAGE"],
                                scenario=env["SCENARIO_FILTER"], authorization_binding=binding,
                                release_source_revision=env["SOURCE_REVISION"])
    except (KeyError, OSError, ValueError, TypeError, tarfile.TarError):
        raise SystemExit("Protected client evidence could not be independently validated") from None
    print(f"Validated {count} protected installed-client evidence rows")


if __name__ == "__main__":
    main()
