"""Continuum scans of one sealed Product revision, with reviewable patch evidence.

Native scan success and patch delivery never establish that source code was fixed.
The durable worker calls submit once; reconciliation performs reads only because
CreateCodeScan's client token is not atomic after partial provider failures.
"""

import asyncio
import json
import re
from datetime import UTC, datetime
from hashlib import sha256

from botocore.exceptions import BotoCoreError, ClientError
from botocore.config import Config

from l5_services.adapters.protocol import AdapterOutcome
from l5_services.adapters.security.code_review import _pages, _stage_archive, source_location_path
from l5_services.source_archive import verify_review_selection
from l5_services.source_manifest import SourceIntegrityError, verify_archive_file


CAPABILITY = "vulnerability_remediation"
DEFINITIVE_ERRORS = {"AccessDeniedException", "ValidationException", "ResourceNotFoundException",
                     "ServiceQuotaExceededException"}


def json_value(value):
    return json.loads(json.dumps(value, default=lambda item: item.isoformat() if isinstance(item, datetime) else None))


def source_prefix(run):
    # Scope and run identity prevent one Product/run from adding code to another.
    scope = sha256(f"{run.tenant_id}:{run.product_id}:{run.project_id}".encode()).hexdigest()
    if not re.fullmatch(r"[0-9a-f-]{36}", run.run_id):
        raise ValueError("invalid Continuum run identity")
    return f"continuum/source/{scope}/{run.run_id}/code/"


def environment_configuration(run):
    selected = run.admission["continuum"]
    return {"codeConfiguration": {
        "sourceConfiguration": {"s3Sources": [{"integrationId": selected["integration_ref"]["record_id"],
                                               "codePrefix": source_prefix(run)}]},
        # AWS defaults to P1D. Each ADP run authorizes only its explicit scan;
        # the native environment must never schedule later paid scans itself.
        "environmentConfiguration": {"patchCreationPolicy": "ENABLED", "scanFrequency": "PT0H"},
    }}


def verify_integration(client, selected, identity, scope):
    reference = selected["integration_ref"]
    if (reference["record_type"] != "continuum_integration"
            or reference["tenant_id"] != scope["tenant_id"] or reference["project_id"] != scope["project_id"]
            or not re.fullmatch(r"[a-z0-9]{1,64}", reference["record_id"])
            or identity["region"] not in {"us-east-1", "us-west-2"}):
        raise SourceIntegrityError("Continuum integration outside selected Product")
    native = client.get_integration(integrationId=reference["record_id"])
    s3 = (native.get("providerDetails") or {}).get("s3") or {}
    created = native.get("createdAt")
    if (native.get("integrationId") != reference["record_id"] or native.get("integrationType") != "S3"
            or native.get("integrationArn") != f"arn:aws:continuum:{identity['region']}:{identity['account_id']}:integrations/{reference['record_id']}"
            or not isinstance(created, datetime) or created.isoformat() != reference["record_revision"]
            or s3.get("bucket") != selected["source_bucket"]
            or not re.fullmatch(rf"arn:aws:iam::{identity['account_id']}:role/continuum/integrations/[A-Za-z0-9+=,.@_-]+", s3.get("roleArn", ""))):
        raise SourceIntegrityError("Continuum source integration changed")
    return native


class ContinuumAdapter:
    def __init__(self, archive_store, *, clock=None):
        self.archive_store = archive_store
        self.clock = clock or (lambda: datetime.now(UTC))

    def _selection(self, run, provider):
        verify_review_selection(run)
        identity, scope, manifest = run.admission["provider_identity"], run.admission["scope"], run.manifest
        if (run.service_id != "security" or run.input.get("capability") != CAPABILITY
                or run.input.get("pr_base") is not None or len(run.input["sources"]) != 1
                or any(getattr(provider, field) != identity[field] for field in ("account_id", "role_arn", "region"))
                or manifest.get("scope") != scope or manifest.get("sources") != run.input["sources"]
                or manifest.get("run_id") != run.run_id or manifest.get("coverage_mode") != "full_snapshot"
                or manifest.get("configuration_revision") != run.configuration_revision
                or manifest.get("binding_generation") != run.binding_generation
                or run.admission["continuum"]["integration_ref"]["source_connection_id"]
                != run.admission["connection_ref"]["source_connection_id"]):
            raise SourceIntegrityError("Continuum scan does not match sealed Product source")
        # CreateCodeScan's token is not atomic. The durable worker owns retries;
        # SDK transport retries must never replay a native mutation underneath it.
        return provider.client("continuum", config=Config(retries={"total_max_attempts": 1}))

    @staticmethod
    def _attempt(run, attempt):
        digest = sha256(json.dumps(run.manifest, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
        token = sha256(f"{run.tenant_id}:{run.run_id}:{digest}".encode()).hexdigest()
        if attempt.run_id != run.run_id or attempt.input_hash != digest or attempt.idempotency_token != token:
            raise SourceIntegrityError("Continuum attempt does not match sealed source")
        return token

    @staticmethod
    def _reference(run, environment_id, scan_id):
        return {"tenant_id": run.tenant_id, "project_id": run.project_id,
                "source_connection_id": run.admission["connection_ref"]["source_connection_id"],
                "record_type": "continuum_scan", "record_id": scan_id, "record_revision": environment_id}

    def _environment(self, client, run, environment_id):
        native = client.get_environment(environmentId=environment_id)
        expected = environment_configuration(run)["codeConfiguration"]
        actual = (native.get("configuration") or {}).get("codeConfiguration") or {}
        if (native.get("environmentId") != environment_id or native.get("name") != f"adp-{run.run_id}"
                or native.get("environmentArn") != f"arn:aws:continuum:{run.admission['provider_identity']['region']}:{run.admission['provider_identity']['account_id']}:environments/{environment_id}"
                or native.get("status") != "ACTIVE" or actual.get("sourceConfiguration") != expected["sourceConfiguration"]
                or actual.get("environmentConfiguration") != expected["environmentConfiguration"]
                or actual.get("collectorDetails")):
            raise SourceIntegrityError("Continuum environment no longer matches sealed run")
        return native

    async def submit(self, run, manifest, attempt, provider):
        client = self._selection(run, provider)
        token = self._attempt(run, attempt)
        if manifest != run.manifest:
            raise SourceIntegrityError("Continuum archive differs from the sealed manifest")
        await asyncio.to_thread(verify_integration, client, run.admission["continuum"],
                                run.admission["provider_identity"], run.admission["scope"])
        bucket, key = run.admission["continuum"]["source_bucket"], source_prefix(run) + "source.zip"
        s3 = provider.client("s3")
        class OwnedBucket:
            def __getattr__(self, name):
                method = getattr(s3, name)
                return lambda **kwargs: method(**kwargs, ExpectedBucketOwner=run.admission["provider_identity"]["account_id"])
        async with self.archive_store.get_archive_file(run.run_id, manifest["archive"]) as path:
            await asyncio.to_thread(verify_archive_file, path, manifest["archive"], run.capture_limits["max_bytes"] + 64 * 1024 * 1024)
            await asyncio.to_thread(_stage_archive, OwnedBucket(), bucket, key, path, manifest["archive"])
        objects = await asyncio.to_thread(s3.list_objects_v2, Bucket=bucket, Prefix=source_prefix(run), MaxKeys=2,
                                          ExpectedBucketOwner=run.admission["provider_identity"]["account_id"])
        if objects.get("IsTruncated") or [item.get("Key") for item in objects.get("Contents", [])] != [key]:
            raise SourceIntegrityError("Continuum source prefix contains unselected code")
        # Refuse to repeat an already-visible environment create, including a
        # previous uncertain attempt; reconciliation will select exact readback.
        existing = await asyncio.to_thread(lambda: list(_pages(client.list_environments, "items", maxResults=100)))
        if any(item.get("name") == f"adp-{run.run_id}" for item in existing):
            return AdapterOutcome("unknown")
        try:
            created = await asyncio.to_thread(client.create_environment, name=f"adp-{run.run_id}",
                                              configuration=environment_configuration(run))
        except ClientError as error:
            return AdapterOutcome("definitive_failure" if error.response.get("Error", {}).get("Code") in DEFINITIVE_ERRORS else "unknown")
        except BotoCoreError:
            return AdapterOutcome("unknown")
        environment_id = created.get("environmentId")
        if not environment_id:
            return AdapterOutcome("unknown")
        # From here every failure is an uncertain multi-step submission. Never
        # claim no effect after environment creation or replay CreateCodeScan.
        try:
            await asyncio.to_thread(self._environment, client, run, environment_id)
            response = await asyncio.to_thread(client.create_code_scan, environmentId=environment_id, clientToken=token)
            scan_id = (response.get("scan") or {}).get("scanRunId")
            if not scan_id:
                return AdapterOutcome("unknown")
            native = self._reference(run, environment_id, scan_id)
            observed = await self.observe(run, native, attempt, provider)
            return AdapterOutcome("accepted", native_job_ref=native) if observed.classification != "unknown" else AdapterOutcome("unknown")
        except (BotoCoreError, ClientError, ConnectionError, TimeoutError, SourceIntegrityError):
            return AdapterOutcome("unknown")

    async def reconcile_submit(self, run, attempt, provider):
        client = self._selection(run, provider)
        self._attempt(run, attempt)
        environments = await asyncio.to_thread(lambda: list(_pages(client.list_environments, "items", maxResults=100)))
        matches = [item for item in environments if item.get("name") == f"adp-{run.run_id}"]
        if len(matches) != 1:
            return AdapterOutcome("unknown")
        environment_id = matches[0]["environmentId"]
        await asyncio.to_thread(self._environment, client, run, environment_id)
        scans = await asyncio.to_thread(lambda: list(_pages(client.list_code_scans, "scans", environmentId=environment_id, maxResults=100)))
        if len(scans) != 1 or scans[0].get("origin") != "MANUAL" or not scans[0].get("scanRunId"):
            return AdapterOutcome("unknown")
        return AdapterOutcome("accepted", native_job_ref=self._reference(run, environment_id, scans[0]["scanRunId"]))

    async def observe(self, run, native, attempt, provider):
        client = self._selection(run, provider)
        if native != self._reference(run, native["record_revision"], native["record_id"]):
            raise SourceIntegrityError("Continuum scan belongs to another Product")
        await asyncio.to_thread(self._environment, client, run, native["record_revision"])
        scan = (await asyncio.to_thread(client.get_code_scan, environmentId=native["record_revision"], scanRunId=native["record_id"])).get("scan") or {}
        if scan.get("scanRunId") != native["record_id"] or scan.get("origin") != "MANUAL":
            return AdapterOutcome("unknown")
        status = scan.get("status")
        classification = ("completed" if status == "SUCCEEDED" else "failed" if status == "FAILED" else "running"
                          if status in {"SUBMITTED", "WAITING_FOR_BUILD", "BUILDING", "WAITING_FOR_SCAN", "SCANNING"} else "unknown")
        return AdapterOutcome(classification, observation={"native_job_ref": native, "status": status,
                              "observed_at": self.clock().isoformat(), "outcome": classification,
                              "failure_stage": scan.get("failureStage"), "progress_coverage": "complete",
                              "progress_fingerprint": sha256(str(status).encode()).hexdigest()})

    async def collect(self, run, native, attempt, provider):
        observed = await self.observe(run, native, attempt, provider)
        if observed.classification != "completed":
            return observed
        client, environment_id = self._selection(run, provider), native["record_revision"]
        summaries = await asyncio.to_thread(lambda: list(_pages(client.list_code_findings, "items", environmentId=environment_id, maxResults=100)))
        if any(item.get("environmentId") != environment_id or item.get("scanRunId") != native["record_id"] for item in summaries):
            raise SourceIntegrityError("Continuum findings contain another scan")
        if len({item.get("findingId") for item in summaries}) != len(summaries):
            raise SourceIntegrityError("duplicate Continuum findings")
        if any(item.get("status") in {"SUBMITTED", "VALIDATING"} for item in summaries):
            return AdapterOutcome("running", observation={**observed.observation, "status": "VALIDATING", "outcome": "running"})
        if any(item.get("status") not in {"CONFIRMED", "DISCARDED"} for item in summaries):
            return AdapterOutcome("unknown")
        files = {entry["path"]: entry["source_ref"] for entry in run.manifest["files"]}
        findings, issues, artifacts = [], {}, []
        for summary in summaries:
            finding = await asyncio.to_thread(client.get_code_finding, environmentId=environment_id, findingId=summary["findingId"])
            if (finding.get("findingId") != summary["findingId"] or finding.get("environmentId") != environment_id
                    or finding.get("scanRunId") != native["record_id"]):
                raise SourceIntegrityError("Continuum finding identity changed")
            if finding.get("status") in {"SUBMITTED", "VALIDATING"}:
                return AdapterOutcome("running", observation={**observed.observation, "status": "VALIDATING", "outcome": "running"})
            if finding.get("status") not in {"CONFIRMED", "DISCARDED"}:
                return AdapterOutcome("unknown")
            path = source_location_path(finding["filePath"], files) if finding.get("filePath") is not None else None
            location = {"filePath": path} if path else {}
            for source, target in (("lineNumber", "lineStart"), ("endLine", "lineEnd")):
                if source in finding:
                    if type(finding[source]) is not int or finding[source] < 1:
                        raise SourceIntegrityError("invalid Continuum source line")
                    location[target] = finding[source]
            if location.get("lineEnd", location.get("lineStart", 1)) < location.get("lineStart", 1):
                raise SourceIntegrityError("invalid Continuum source range")
            validation = finding.get("validation") or {}
            verdict = validation.get("verdict")
            findings.append({"native_id": finding["findingId"], "kind": "static_finding",
                             "claim": finding.get("detailedDescription") or finding.get("title") or "Continuum vulnerability",
                             "provider_severity": finding.get("severity", "unknown"),
                             "validation": {"TRUE_POSITIVE": "supported", "FALSE_POSITIVE": "contradicted"}.get(verdict, "unverified"),
                             "source_refs": [files[path]] if path else run.input["sources"], "locations": [location] if path else [], "evidence": [],
                             "continuum": {"validation": json_value(validation), "status": finding.get("status"),
                                           "cve_id": finding.get("cveId"), "issue_id": finding.get("createdIssueId") or finding.get("duplicateOfIssueId"),
                                           "remediation_state": "unfixed"}})
            issue_id = finding.get("createdIssueId") or finding.get("duplicateOfIssueId")
            if issue_id and issue_id not in issues:
                issue = await asyncio.to_thread(client.get_code_issue, environmentId=environment_id, issueId=issue_id)
                expected_arn = f"arn:aws:continuum:{provider.region}:{provider.account_id}:environments/{environment_id}/code-issues/{issue_id}"
                if issue.get("issueId") != issue_id or issue.get("issueArn") != expected_arn or finding["findingId"] not in issue.get("findingIds", []):
                    raise SourceIntegrityError("Continuum issue outside selected scan")
                issues[issue_id] = json_value(issue)
                pages = await asyncio.to_thread(lambda: list(_pages(client.list_code_issue_artifacts, "items", environmentId=environment_id, issueId=issue_id, maxResults=100)))
                for item in pages:
                    if item.get("artifactType") not in {"PATCH", "VALIDATION_EVIDENCE", "REMEDIATION_PROPOSAL"}:
                        continue
                    artifact = await asyncio.to_thread(client.get_code_issue_artifact, environmentId=environment_id, issueId=issue_id, artifactId=item["artifactId"])
                    if artifact.get("artifactId") != item["artifactId"] or artifact.get("artifactType") != item["artifactType"]:
                        raise SourceIntegrityError("Continuum artifact identity changed")
                    body = artifact.get("body") or {}
                    patch = body.get("patch") or body.get("remediationProposal")
                    if patch is not None:
                        content = patch.get("patch", "").encode()
                        expected_hash = patch.get("patchSha256")
                        if (not content or len(content) > 5 * 1024 * 1024
                                or item["artifactType"] == "PATCH" and not expected_hash
                                or expected_hash is not None and sha256(content).hexdigest() != expected_hash):
                            raise SourceIntegrityError("Continuum patch digest or size unverified")
                        if "sizeBytes" in patch and patch["sizeBytes"] != len(content):
                            raise SourceIntegrityError("Continuum patch size changed")
                    artifacts.append({"issue_id": issue_id, **json_value(artifact)})
        # A SUCCEEDED scan may still have native validation/remediation work.
        if any(issue.get("status") in {"CREATED", "IN_PROGRESS"} for issue in issues.values()):
            return AdapterOutcome("running", observation={**observed.observation, "status": "REMEDIATING", "outcome": "running"})
        complete = not any(issue.get("status") != "COMPLETED" for issue in issues.values())
        result = {"native_job_ref": native, "findings": findings, "finding_count": len(findings),
                  "coverage": "complete" if complete else "partial", "coverage_mode": "full_snapshot",
                  "continuum": {"environment_id": environment_id, "scan_id": native["record_id"],
                                "issues": list(issues.values()), "artifacts": artifacts,
                                "remediation_state": "review_required" if any(item["artifactType"] in {"PATCH", "REMEDIATION_PROPOSAL"} for item in artifacts) else "unfixed",
                                "fixed": False}}
        if len(json.dumps(result).encode()) > 7 * 1024 * 1024:
            raise SourceIntegrityError("Continuum evidence exceeds retained result limit")
        return AdapterOutcome("completed", observation=observed.observation, result=result)

    async def cancel(self, run, native, attempt, provider):
        self._selection(run, provider)
        # Continuum has no documented Stop/CancelCodeScan operation. Do not
        # delete the environment (or its findings) to manufacture cancellation.
        return AdapterOutcome("unknown", observation={"code": "native_cancellation_unsupported"})
