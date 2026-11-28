"""Run Insights CI with a report, then optionally publish its actual results."""

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
import unittest
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import urlsplit

import httpx

INSIGHTS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(INSIGHTS.parent))
from insights.adapters import (
    ci_evidence,
    deployment_evidence,
    native_lineage,
    report_evidence,
    requirements,
    usage_lineage,
)

REQUIRED_SOURCE_SCENARIOS = {
    "SCN-01": "test_source_refresh.SourceRefreshTest.test_slots_and_off",
    "SCN-02": "test_source_refresh.SourceRefreshTest.test_backfill_continuation",
    "SCN-03": "test_source_refresh.SourceRefreshTest.test_recovery",
    "SCN-04": "test_source_refresh.SourceRefreshTest.test_retry_and_freshness",
    "SCN-CONT-01": "test_source_refresh.SourceRefreshTest.test_ci_02_01",
    "SCN-CONT-02": "test_source_refresh.SourceRefreshTest.test_ci_02_02",
    "SCN-CONT-03": "test_source_refresh.SourceRefreshTest.test_ci_02_03",
}

REQUIRED_NATIVE_SCENARIOS = {
    "SCN-CONT-01": "test_native_refresh.NativeRefreshTest.test_ci_03_01",
    "SCN-CONT-02": "test_native_refresh.NativeRefreshTest.test_ci_03_02",
    "SCN-CONT-03": "test_native_refresh.NativeRefreshTest.test_ci_03_03",
}

REQUIRED_DEPLOYMENT_SCENARIOS = {
    "SCN-01": "test_deployment_evidence.DeploymentEvidenceTests.test_observed_attempts",
    "SCN-02": "test_deployment_evidence.DeploymentEvidenceTests.test_incomplete_evidence",
    "SCN-03": "test_deployment_evidence.DeploymentEvidenceTests.test_denied_evidence",
    "SCN-04": "test_deployment_evidence.DeploymentEvidenceTests.test_replay_correction",
}

REQUIRED_DEPLOYMENT_SCENARIOS = {
    "SCN-01": "test_deployment_evidence.DeploymentEvidenceTests.test_observed_attempts",
    "SCN-02": "test_deployment_evidence.DeploymentEvidenceTests.test_incomplete_evidence",
    "SCN-03": "test_deployment_evidence.DeploymentEvidenceTests.test_denied_evidence",
    "SCN-04": "test_deployment_evidence.DeploymentEvidenceTests.test_replay_correction",
}


def source_scenarios_pass(selection, observations):
    return all(test_id in selection and observations.get(test_id) == "passed"
               for test_id in REQUIRED_SOURCE_SCENARIOS.values())


def deployment_scenarios_pass(selection, observations):
    return all(test_id in selection and observations.get(test_id) == "passed"
               for test_id in REQUIRED_DEPLOYMENT_SCENARIOS.values())


def encoded(records):
    return b"".join(json.dumps(record, sort_keys=True, separators=(",", ":")).encode() + b"\n"
                    for record in records)


def publish(document, *, base_url, token, product_id, client=None, report_object=None):
    endpoint = urlsplit(base_url)
    if (endpoint.scheme != "https" or not endpoint.hostname or endpoint.username or endpoint.password
            or endpoint.path not in ("", "/") or endpoint.query or endpoint.fragment
            or (client is None and not token) or not product_id):
        raise ValueError("controlled admission requires HTTPS, an authorized transport and a Product")
    if re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", document["project_id"]) is None or ".." in document["project_id"]:
        raise ValueError("invalid Project path")
    kind = document["kind"]
    if kind not in ("requirements", "ci", "deployment", "native", "usage"):
        raise ValueError("unsupported evidence producer")
    normalize = {"requirements": requirements.normalize, "ci": ci_evidence.normalize,
                 "deployment": deployment_evidence.normalize, "native": native_lineage.normalize,
                 "usage": usage_lineage.normalize}[kind]
    records = normalize(document, **{field: document[field] for field in (
        "tenant_id", "project_id", "source_connection_id")})
    if kind == "native" and not records:
        return {"state": "no_story_facts"}
    content = encoded(records)
    if len(content) > 64 * 1024 * 1024 or len(records) > 10_000:
        raise ValueError("admission object too large")
    source_identity = [kind, document["source_connection_id"], document["source_revision"]]
    if kind == "native":
        source_identity.append(sorted({record["mapping_version"] for record in records}))
    if kind == "ci":
        source_identity.extend([document["subject_sha"], document["run_id"], document["run_attempt"]])
        if "source_scope" in document:
            source_identity.extend([document["source_system"], document["source_scope"]])
        if document.get("report_details"):
            source_identity.extend([document["report_details"]["job_id"],
                                    document["report"]["artifact_id"], document["report"]["version_id"]])
    key = (deployment_evidence.identity_key(document) if kind == "deployment" else
           hashlib.sha256(json.dumps(source_identity, separators=(",", ":")).encode()).hexdigest())
    sha256 = hashlib.sha256(content).hexdigest()
    declaration = {
        "product_id": product_id, "source_connection_id": document["source_connection_id"],
        "source_revision": document["source_revision"], "policy_revision": document["policy_revision"],
        "idempotency_key": key,
        "objects": [{"name": "source.jsonl", "sha256": sha256, "size": len(content),
                     "record_count": len(records), "media_type": "application/x-ndjson",
                     "schema_version": "admission-v2"}],
    }
    contents = [content]
    if report_object is not None:
        descriptor, raw = report_object
        report_evidence.DESCRIPTOR.validate(descriptor)
        if (not isinstance(raw, bytes) or len(raw) > report_evidence.MAX_BYTES
                or {key: descriptor[key] for key in ("artifact_id", "version_id", "sha256")} != document["report"]
                or hashlib.sha256(raw).hexdigest() != descriptor["sha256"]
                or len(content) + len(raw) > 64 * 1024 * 1024):
            raise ValueError("report bytes do not match the scoped source evidence")
        declaration["objects"].append({
            "name": "report.bin", "sha256": descriptor["sha256"], "size": len(raw),
            "record_count": 0, "media_type": report_evidence.MEDIA_TYPES[descriptor["format"]],
            "schema_version": "report-evidence-v1", "report": descriptor,
        })
        contents.append(raw)
    path = f'/engineering-insights/v2/projects/{document["project_id"]}'
    owner = client is None
    if owner:
        client = httpx.Client(base_url=base_url, headers={"Authorization": f"Bearer {token}"},
                              follow_redirects=False, timeout=20)
    try:
        response = client.post(path + "/upload-sessions", json=declaration)
        response.raise_for_status()
        session = response.json()
        session_id = session["session_id"]
        if not isinstance(session_id, str) or re.fullmatch(r"[A-Za-z0-9_-]{1,128}", session_id) is None:
            raise ValueError("invalid upload session identity")
        destinations = [f"{path}/upload-sessions/{session_id}/objects/{index}" for index in range(len(contents))]
        if session["destinations"] != destinations:
            raise ValueError("admission returned unscoped report destinations")
        if kind in ("native", "usage"):
            committed = client.get(path + f"/admissions/{session_id}")
            if committed.status_code != 404:
                committed.raise_for_status()
                receipt = committed.json()
                digest = hashlib.sha256(json.dumps([sha256], separators=(",", ":")).encode()).hexdigest()
                if receipt != {"admission_id": session_id, "digest": digest, "state": "admitted"}:
                    raise ValueError("committed admission receipt does not match source records")
                return receipt
        for destination, payload in zip(destinations, contents):
            response = client.put(destination, content=payload)
            if response.status_code != 409:
                response.raise_for_status()
        response = client.post(path + f'/upload-sessions/{session["session_id"]}/finalize')
        response.raise_for_status()
        receipt = response.json()
        manifest = client.get(path + f'/admissions/{receipt["admission_id"]}')
        manifest.raise_for_status()
        if manifest.json() != receipt:
            raise ValueError("admission receipt readback does not match source records")
        return receipt
    finally:
        if owner:
            client.close()


def publish_native_action(item, *, source_connection_id, policy_revision, base_url, token, product_id,
                          client=None):
    """Publish a selected retained Gateway export action through the same bounded admission path."""
    if item.get("product_id") != product_id:
        raise ValueError("native deployment product differs from selected Product")
    documents = deployment_evidence.native_documents(
        item, source_connection_id=source_connection_id, policy_revision=policy_revision)
    return [publish(document, base_url=base_url, token=token, product_id=product_id, client=client)
            for document in documents]


def publish_native_page(page, *, product_id, policy_revision, base_url, token, client=None):
    """Admit an unchanged native export page through the existing scoped upload boundary."""
    revision = hashlib.sha256(encoded([page])).hexdigest()
    document = {**page, "kind": "native", "product_id": product_id,
                "source_connection_id": "adp.delivery", "source_revision": revision,
                "policy_revision": policy_revision}
    return publish(document, base_url=base_url, token=token, product_id=product_id, client=client)


def publish_usage_page(page, *, product_id, observed_at, base_url, token, client=None):
    """Admit source-owned project usage lines only through the scoped upload boundary."""
    revision = hashlib.sha256(encoded([page])).hexdigest()
    document = {"kind": "usage", "tenant_id": page["tenant_id"], "project_id": page["project_id"],
                "product_id": product_id, "source_connection_id": "adp.usage",
                "source_revision": revision, "policy_revision": page["policy_revision"],
                "page": page, "observed_at": observed_at}
    return publish(document, base_url=base_url, token=token, product_id=product_id, client=client)


def publish_retained_argocd(record, *, tenant_id, project_id, product_id, source_connection_id,
                            policy_revision, observed_at, base_url, token, client=None):
    """Publish an authorized retained Argo record without fetching or guessing a deployment target."""
    documents = deployment_evidence.argocd_documents(
        record, tenant_id=tenant_id, project_id=project_id, product_id=product_id,
        source_connection_id=source_connection_id, policy_revision=policy_revision,
        observed_at=observed_at)
    return [publish(document, base_url=base_url, token=token, product_id=product_id, client=client)
            for document in documents]


class RecordedResult(unittest.TextTestResult):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.observations = {}
        self.fixture_results = []

    def startTest(self, test):
        super().startTest(test)
        self.observations[test.id()] = None

    def stopTest(self, test):
        self.observations[test.id()] = self.observations[test.id()] or "error"
        super().stopTest(test)

    def record(self, test, outcome):
        if test.id() not in self.observations:
            self.fixture_results.append({"fixture_id": test.id(), "outcome": outcome})
            return
        priority = (None, "passed", "skipped", "failed", "error")
        if priority.index(outcome) > priority.index(self.observations[test.id()]):
            self.observations[test.id()] = outcome

    def addSuccess(self, test):
        super().addSuccess(test)
        self.record(test, "passed")

    def addFailure(self, test, error):
        super().addFailure(test, error)
        self.record(test, "failed")

    def addError(self, test, error):
        super().addError(test, error)
        self.record(test, "error")

    def addExpectedFailure(self, test, error):
        super().addExpectedFailure(test, error)
        outcome = "failed" if issubclass(error[0], test.failureException) else "error"
        self.record(test, outcome)

    def addSkip(self, test, reason):
        super().addSkip(test, reason)
        self.record(getattr(test, "test_case", test), "skipped")

    def addSubTest(self, test, subtest, error):
        super().addSubTest(test, subtest, error)
        outcome = "passed" if error is None else (
            "failed" if issubclass(error[0], test.failureException) else "error")
        self.record(test, outcome)


def run_tests(destination, *, require_report_scenario=False, require_deployment_scenarios=False,
              require_report_contracts=False, require_native_scenarios=False):
    subject, source_timestamp = subprocess.check_output(
        ["git", "show", "-s", "--format=%H%n%ct", "HEAD"], cwd=INSIGHTS, text=True).splitlines()
    test_source_time = datetime.fromtimestamp(int(source_timestamp), UTC).isoformat().replace("+00:00", "Z")
    suite = unittest.defaultTestLoader.discover(str(INSIGHTS / "tests"), pattern="test_*.py")

    def cases(group):
        for item in group:
            if isinstance(item, unittest.TestSuite):
                yield from cases(item)
            else:
                yield item.id()

    selection = list(cases(suite))
    if not selection:
        raise ValueError("no tests discovered")
    required = "test_admission_contract.AdmissionContractTests.test_trace_report_objects"
    if require_report_scenario and required not in selection:
        raise ValueError("required trace/report admission scenario not discovered")
    missing = set(REQUIRED_SOURCE_SCENARIOS.values()) - set(selection)
    if missing:
        raise ValueError("required source refresh scenarios not discovered: " + ", ".join(sorted(missing)))
    if require_native_scenarios:
        missing = set(REQUIRED_NATIVE_SCENARIOS.values()) - set(selection)
        if missing:
            raise ValueError("required native refresh scenarios not discovered: " + ", ".join(sorted(missing)))
    if require_deployment_scenarios:
        missing = set(REQUIRED_DEPLOYMENT_SCENARIOS.values()) - set(selection)
        if missing:
            raise ValueError("required deployment scenarios not discovered: " + ", ".join(sorted(missing)))

    result = unittest.TextTestRunner(verbosity=1, resultclass=RecordedResult).run(suite)
    report = {"produced_at": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
              "subject_sha": subject, "test_source_time": test_source_time,
              "selection": selection,
              "fixture_results": result.fixture_results,
              "results": [{"test_id": test_id, "attempt": 1, "outcome": outcome}
                          for test_id, outcome in sorted(result.observations.items())]}
    destination.write_text(json.dumps(report, sort_keys=True))
    required_reports = {
        "test_junit_retains_failed_then_passed_attempt_and_unrun_selection",
        "test_code_coverage_formats_preserve_counts_without_test_or_acceptance_claims",
        "test_sarif_and_gate_preserve_observations_without_creating_acceptance",
        "test_foreign_scope_and_wrong_native_run_are_rejected_before_parsing",
        "test_publisher_copies_exact_bytes_and_preserves_replay_identity",
    }
    actual_reports = {key.rsplit(".", 1)[-1]: value for key, value in result.observations.items()
                      if ".ReportEvidenceTests." in key}
    return (result.wasSuccessful() and source_scenarios_pass(selection, result.observations)
            and (not require_native_scenarios or
                 all(result.observations.get(case) == "passed" for case in REQUIRED_NATIVE_SCENARIOS.values()))
            and (not require_deployment_scenarios or deployment_scenarios_pass(selection, result.observations))
            and (not require_report_scenario or result.observations.get(required) == "passed")
            and (not require_report_contracts or
                 all(actual_reports.get(name) == "passed" for name in required_reports)))


def publish_ci(report_path, *, environment=os.environ):
    report_bytes = report_path.read_bytes()
    report = json.loads(report_bytes)
    run_id = environment["GITHUB_RUN_ID"]
    attempt = int(environment["GITHUB_RUN_ATTEMPT"])
    subject = environment["GITHUB_SHA"]
    if report["subject_sha"] != subject:
        raise ValueError("CI report subject does not match the workflow subject")
    document = {"schema_version": "source-evidence-v1", "kind": "ci",
                "tenant_id": environment["INSIGHTS_CI_TENANT_ID"],
                "project_id": environment["INSIGHTS_CI_PROJECT_ID"],
                "source_connection_id": environment["INSIGHTS_CI_SOURCE_CONNECTION_ID"],
                "source_revision": subject, "policy_revision": environment["INSIGHTS_CI_POLICY_REVISION"],
                "produced_at": report["produced_at"], "subject_sha": subject,
                "test_source_time": report["test_source_time"],
                "run_id": run_id, "run_attempt": attempt,
                "report": {"artifact_id": f"insights-ci/{run_id}", "version_id": str(attempt),
                           "sha256": hashlib.sha256(report_bytes).hexdigest()},
                "selection": report["selection"], "results": report["results"],
                "fixture_results": report.get("fixture_results", [])}
    if "GITHUB_REPOSITORY_ID" in environment:
        document.update(source_system="github", source_scope=environment["GITHUB_REPOSITORY_ID"])
    return publish(document, base_url=environment["INSIGHTS_CI_ADMISSION_URL"],
                   token=environment["INSIGHTS_CI_TOKEN"], product_id=environment["INSIGHTS_CI_PRODUCT_ID"])


def report_runner_identity(environment):
    provider = environment.get("INSIGHTS_CI_PROVIDER", "gitlab" if environment.get("GITLAB_CI") == "true" else "github")
    if provider == "github":
        identity = {"subject_sha": environment["GITHUB_SHA"], "run_id": environment["GITHUB_RUN_ID"],
                    "run_attempt": int(environment["GITHUB_RUN_ATTEMPT"]), "job_id": environment["GITHUB_JOB"]}
        scope = environment.get("GITHUB_REPOSITORY_ID")
    elif provider == "gitlab":
        identity = {"subject_sha": environment["CI_COMMIT_SHA"], "run_id": environment["CI_PIPELINE_ID"],
                    "run_attempt": 1, "job_id": environment["CI_JOB_ID"]}
        scope = environment["CI_PROJECT_ID"]
    else:
        raise ValueError("unsupported CI provider")
    if scope is not None:
        identity.update(source_system=provider, source_scope=scope)
    return identity


def publish_report(report_path, metadata_path, *, environment=os.environ, client=None):
    with metadata_path.open("rb") as handle:
        metadata = handle.read(report_evidence.MAX_BYTES + 1)
    if len(metadata) > report_evidence.MAX_BYTES:
        raise ValueError("report metadata is too large")
    context = json.loads(metadata)
    expected = {"tenant_id": environment["INSIGHTS_CI_TENANT_ID"],
                "project_id": environment["INSIGHTS_CI_PROJECT_ID"],
                "source_connection_id": environment["INSIGHTS_CI_SOURCE_CONNECTION_ID"],
                **report_runner_identity(environment)}
    if "source_scope" in expected:
        if any(key in context and context[key] != expected[key] for key in ("source_system", "source_scope")):
            raise ValueError("report repository identity mismatch")
        context.update(source_system=expected["source_system"], source_scope=expected["source_scope"])
    try:
        with report_path.open("rb") as handle:
            content = handle.read(report_evidence.MAX_BYTES + 1)
    except FileNotFoundError:
        content = None
    document, raw = report_evidence.capture(context, content, expected=expected)
    return publish(document, base_url=environment["INSIGHTS_CI_ADMISSION_URL"],
                   token=environment["INSIGHTS_CI_TOKEN"], product_id=environment["INSIGHTS_CI_PRODUCT_ID"],
                   client=client, report_object=raw)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("run-tests", "publish", "publish-report"))
    parser.add_argument("report", type=Path)
    parser.add_argument("--metadata", type=Path, help="Source-owned report/run metadata for publish-report")
    args = parser.parse_args()
    if args.command == "run-tests":
        return 0 if run_tests(args.report, require_report_scenario=True,
                              require_deployment_scenarios=True, require_report_contracts=True,
                              require_native_scenarios=True) else 1
    if args.command == "publish-report":
        if args.metadata is None:
            parser.error("publish-report requires --metadata")
        receipt = publish_report(args.report, args.metadata)
    else:
        receipt = publish_ci(args.report)
    print(json.dumps({"admission_id": receipt["admission_id"], "state": receipt["state"]}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
