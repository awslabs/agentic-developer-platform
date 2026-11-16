"""Continuum scans of one sealed Product revision, with reviewable patch evidence.

Native scan success and patch delivery never establish that source code was fixed.
Creating an environment starts its initial scan, including with PT0H. The durable
worker creates once and reconciles using reads; it never requests a second scan.
"""

import asyncio
import json
import re
from datetime import UTC, datetime
from hashlib import sha256

from botocore.exceptions import BotoCoreError, ClientError
from botocore.config import Config

from l5_services.adapters.protocol import AdapterOutcome
from l5_services.adapters.security.code_review import _pages, _stage_archive, _verify_staged_archive
from l5_services.continuum_eligibility import (
    FIELD, FINDING_STATES, ISSUE_STATES, manifest_digest, merge_eligibility, require_result_eligibility,
)
from l5_services.source_archive import verify_review_selection
from l5_services.source_manifest import SourceIntegrityError, verify_archive_file
from l5_services.continuum_source_paths import ContinuumSourcePaths


CAPABILITY = "vulnerability_remediation"
DEFINITIVE_ERRORS = {"AccessDeniedException", "ValidationException", "ResourceNotFoundException",
                     "ServiceQuotaExceededException"}


def json_value(value):
    return json.loads(json.dumps(value, default=lambda item: item.isoformat() if isinstance(item, datetime) else None))


def inventory_signature(findings, issues):
    """Ephemeral identity/status comparison; never retain finding descriptions."""
    def rows(items, fields):
        return sorted(json.dumps({field: item.get(field) for field in fields}, sort_keys=True) for item in items)
    return (rows(findings, ("findingId", "findingArn", "environmentId", "scanRunId", "status", "createdIssueId", "duplicateOfIssueId")),
            rows(issues, ("issueId", "issueArn", "status")))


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
                                               "codePrefix": source_prefix(run),
                                               "contextPrefix": source_prefix(run) + ".adp-empty-context/"}]},
        # Creation starts one scan even with PT0H. Disable all later recurrence;
        # never follow creation with CreateCodeScan (a second billable scan).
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
        # CreateEnvironment has no idempotency token. Only the durable worker
        # may create; transport retries and reconciliation must remain read-only.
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
        sources = actual.get("sourceConfiguration") or {}
        selected = expected["sourceConfiguration"]["s3Sources"][0]
        actual_sources = sources.get("s3Sources")
        if (native.get("environmentId") != environment_id or native.get("name") != f"adp-{run.run_id}"
                or native.get("environmentArn") != f"arn:aws:continuum:{run.admission['provider_identity']['region']}:{run.admission['provider_identity']['account_id']}:environments/{environment_id}"
                or native.get("status") != "ACTIVE" or set(sources) != {"s3Sources"}
                or not isinstance(actual_sources, list) or len(actual_sources) != 1
                or set(actual_sources[0]) - {"integrationId", "codePrefix", "contextPrefix"}
                or any(actual_sources[0].get(field) != selected[field] for field in ("integrationId", "codePrefix"))
                or actual.get("environmentConfiguration") != expected["environmentConfiguration"]
                or actual.get("collectorDetails")):
            raise SourceIntegrityError("Continuum environment no longer matches sealed run")
        return native

    @staticmethod
    def _source(run, provider):
        """The exact code prefix contains only the sealed archive and no context."""
        s3 = provider.client("s3")
        bucket, key = run.admission["continuum"]["source_bucket"], source_prefix(run) + "source.zip"
        owner = run.admission["provider_identity"]["account_id"]

        class OwnedBucket:
            def __getattr__(self, name):
                method = getattr(s3, name)
                return lambda **kwargs: method(**kwargs, ExpectedBucketOwner=owner)

        def verify_prefix():
            objects = s3.list_objects_v2(Bucket=bucket, Prefix=source_prefix(run), MaxKeys=2, ExpectedBucketOwner=owner)
            if objects.get("IsTruncated") or [item.get("Key") for item in objects.get("Contents", [])] != [key]:
                raise SourceIntegrityError("Continuum source or context contains unselected objects")

        verify_prefix()
        _verify_staged_archive(OwnedBucket(), bucket, key, run.manifest["archive"])
        verify_prefix()

    async def _initial_scan(self, client, run, provider, environment_id, *, started_at=None):
        native = await asyncio.to_thread(self._environment, client, run, environment_id)
        created = native.get("createdAt")
        admitted = datetime.fromisoformat(run.admission["admitted_at"].replace("Z", "+00:00"))
        deadline = run.deadline_at.replace(tzinfo=run.deadline_at.tzinfo or UTC)
        observed_until = min(deadline, self.clock())
        if (not isinstance(created, datetime) or created.tzinfo is None
                or not admitted <= created <= observed_until
                or native.get("updatedAt") != created
                or started_at is not None and created < started_at):
            raise SourceIntegrityError("Continuum environment creation or mutation history unverified")
        scans = await asyncio.to_thread(lambda: list(_pages(client.list_code_scans, "scans", environmentId=environment_id, maxResults=100)))
        if len(scans) != 1:
            return None
        initial = scans[0]
        latest = (native.get("configuration", {}).get("codeConfiguration", {}).get("latestScan"))
        if latest is not None and any(latest.get(field) != initial.get(field)
                                      for field in ("scanRunId", "origin", "createdAt")):
            return None
        scan_time = initial.get("createdAt")
        if (initial.get("origin") != "SCHEDULED" or not initial.get("scanRunId")
                or not isinstance(scan_time, datetime) or scan_time.tzinfo is None
                or not created <= scan_time <= min(deadline, self.clock())):
            return None
        scan = (await asyncio.to_thread(client.get_code_scan, environmentId=environment_id,
                                       scanRunId=initial["scanRunId"])).get("scan") or {}
        if any(scan.get(field) != initial.get(field) for field in ("scanRunId", "origin", "createdAt")):
            return None
        return scan, native

    async def _work_quiescence(self, run, provider, native, scan, *, scoped=False):
        status = scan.get("status") if isinstance(scan.get("status"), str) else "UNKNOWN"
        work = {"native_job_ref": native, "manifest_sha256": manifest_digest(run),
                "scan_status": status, "inventory_complete": False, "finding_counts": None, "issue_counts": None,
                "state": "pending", "code": "continuum_work_pending"}
        if status in {"SUCCEEDED", "FAILED"}:
            work.update(state="unknown", code="continuum_work_scope_pending")
            # Submit/reconcile credentials can see wildcard environment metadata.
            # Read finding/issue summaries only on a later exact-env scoped claim.
            if scoped and run.native_job_ref == native:
                try:
                    client, environment_id = self._selection(run, provider), native["record_revision"]
                    findings = await asyncio.to_thread(lambda: list(_pages(client.list_code_findings, "items", environmentId=environment_id, maxResults=100)))
                    issues = await asyncio.to_thread(lambda: list(_pages(client.list_code_issues, "items", environmentId=environment_id, maxResults=100)))
                    prefix = f"arn:aws:continuum:{provider.region}:{provider.account_id}:environments/{environment_id}"
                    finding_ids, issue_ids, linked = set(), set(), set()
                    finding_counts, issue_counts = dict.fromkeys(FINDING_STATES, 0), dict.fromkeys(ISSUE_STATES, 0)
                    for item in findings:
                        finding_id = item.get("findingId") if isinstance(item, dict) else None
                        if (not isinstance(finding_id, str) or not re.fullmatch(r"[a-z0-9]{1,64}", finding_id)
                                or finding_id in finding_ids or item.get("environmentId") != environment_id
                                or item.get("scanRunId") != native["record_id"]
                                or item.get("findingArn") != f"{prefix}/code-findings/{finding_id}"
                                or item.get("status") not in FINDING_STATES):
                            raise ValueError("unverified finding inventory")
                        finding_ids.add(finding_id)
                        finding_counts[item["status"]] += 1
                        for field in ("createdIssueId", "duplicateOfIssueId"):
                            if item.get(field) is not None:
                                if not isinstance(item[field], str) or not re.fullmatch(r"[a-z0-9]{1,64}", item[field]):
                                    raise ValueError("unverified linked issue")
                                linked.add(item[field])
                    for item in issues:
                        issue_id = item.get("issueId") if isinstance(item, dict) else None
                        if (not isinstance(issue_id, str) or not re.fullmatch(r"[a-z0-9]{1,64}", issue_id)
                                or issue_id in issue_ids or item.get("issueArn") != f"{prefix}/code-issues/{issue_id}"
                                or item.get("status") not in ISSUE_STATES):
                            raise ValueError("unverified issue inventory")
                        issue_ids.add(issue_id)
                        issue_counts[item["status"]] += 1
                    if linked != issue_ids:
                        raise ValueError("finding and issue inventories differ")
                    pending = any(finding_counts[key] for key in {"SUBMITTED", "VALIDATING"}) or any(
                        issue_counts[key] for key in {"CREATED", "IN_PROGRESS"})
                    work.update(state="pending" if pending else "settled",
                                code="continuum_work_pending" if pending else "continuum_work_settled",
                                inventory_complete=True, finding_counts=finding_counts, issue_counts=issue_counts)
                except (BotoCoreError, ClientError, ConnectionError, TimeoutError):
                    work.update(state="unknown", code="continuum_work_readback_unavailable")
                except (ValueError, TypeError, KeyError):
                    work.update(state="unknown", code="continuum_work_inventory_unverified")
        elif status not in {"SUBMITTED", "WAITING_FOR_BUILD", "BUILDING", "WAITING_FOR_SCAN", "SCANNING"}:
            work.update(state="unknown", code="continuum_work_inventory_unverified")
        return {**work, "observed_at": self.clock().astimezone(UTC).isoformat().replace("+00:00", "Z")}

    async def _qualified_observation(self, run, provider, native, scan, environment, *, scoped=False):
        previous = (getattr(run, "monitoring", None) or {}).get(FIELD)
        state, code = "verified", "continuum_source_verified"
        if previous is not None and previous.get("state") == "rejected":
            verdict = merge_eligibility(run, native, previous, now=self.clock())
        else:
            source = environment["configuration"]["codeConfiguration"]["sourceConfiguration"]["s3Sources"][0]
            if source.get("contextPrefix") != source_prefix(run) + ".adp-empty-context/":
                state, code = "rejected", "continuum_context_unselected"
            else:
                try:
                    await asyncio.to_thread(self._source, run, provider)
                except SourceIntegrityError:
                    state, code = "rejected", "continuum_archive_unverified"
                except (BotoCoreError, ClientError, ConnectionError, TimeoutError):
                    state, code = "unknown", "continuum_source_readback_unavailable"
            verdict = merge_eligibility(run, native, {
                "state": state, "code": code, "observed_at": self.clock().astimezone(UTC).isoformat().replace("+00:00", "Z"),
                "native_job_ref": native, "manifest_sha256": manifest_digest(run),
            }, now=self.clock())
        status = scan.get("status") if isinstance(scan.get("status"), str) else "UNKNOWN"
        work = await self._work_quiescence(run, provider, native, scan, scoped=scoped)
        classification = ("completed" if status == "SUCCEEDED" else "failed") if work["state"] == "settled" else (
            "running" if work["state"] == "pending" else "unknown")
        return {"native_job_ref": native, "native_status": status,
                "observed_at": self.clock().astimezone(UTC).isoformat().replace("+00:00", "Z"), "outcome": classification,
                "progress_coverage": "complete" if work["state"] != "unknown" else "unavailable", "result_eligibility": verdict,
                "work_quiescence": work,
                "progress_fingerprint": sha256(json.dumps({k: v for k, v in work.items() if k != "observed_at"}, sort_keys=True).encode()).hexdigest()}

    def _unknown(self, code, native=None):
        observation = {"code": code}
        if native is not None:
            observation.update(native_job_ref=native, outcome="unknown", observed_at=self.clock().astimezone(UTC).isoformat().replace("+00:00", "Z"))
        return AdapterOutcome("unknown", observation=observation)

    async def submit(self, run, manifest, attempt, provider):
        client = self._selection(run, provider)
        self._attempt(run, attempt)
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
        # AWS starts the initial scan during creation, even with Manual only.
        # Read until that unique scan is visible; never request another scan.
        try:
            initial = await self._initial_scan(client, run, provider, environment_id, started_at=attempt.started_at)
            if initial is None:
                return self._unknown("continuum_initial_scan_unverified")
            scan, environment = initial
            native = self._reference(run, environment_id, scan["scanRunId"])
            return AdapterOutcome("accepted", native_job_ref=native,
                                  observation=await self._qualified_observation(run, provider, native, scan, environment))
        except SourceIntegrityError:
            return self._unknown("continuum_environment_source_unverified")
        except (BotoCoreError, ClientError, ConnectionError, TimeoutError):
            return self._unknown("continuum_initial_scan_readback_unavailable")

    async def reconcile_submit(self, run, attempt, provider):
        client = self._selection(run, provider)
        self._attempt(run, attempt)
        environments = await asyncio.to_thread(lambda: list(_pages(client.list_environments, "items", maxResults=100)))
        matches = [item for item in environments if item.get("name") == f"adp-{run.run_id}"]
        if len(matches) != 1:
            return AdapterOutcome("unknown")
        environment_id = matches[0]["environmentId"]
        try:
            initial = await self._initial_scan(client, run, provider, environment_id, started_at=attempt.started_at)
            if initial is None:
                return self._unknown("continuum_initial_scan_unverified")
            scan, environment = initial
            native = self._reference(run, environment_id, scan["scanRunId"])
            return AdapterOutcome("accepted", native_job_ref=native,
                                  observation=await self._qualified_observation(run, provider, native, scan, environment))
        except SourceIntegrityError:
            return self._unknown("continuum_environment_source_unverified")
        except (BotoCoreError, ClientError, ConnectionError, TimeoutError):
            return self._unknown("continuum_initial_scan_readback_unavailable")

    async def observe(self, run, native, attempt, provider):
        client = self._selection(run, provider)
        if native != self._reference(run, native["record_revision"], native["record_id"]):
            raise SourceIntegrityError("Continuum scan belongs to another Product")
        # Poll/collect receive a WorkClaim, not the original submit attempt.
        # The persisted native ref was qualified during submit/reconciliation.
        try:
            initial = await self._initial_scan(client, run, provider, native["record_revision"])
        except SourceIntegrityError:
            return self._unknown("continuum_environment_source_unverified", native)
        except (BotoCoreError, ClientError, ConnectionError, TimeoutError):
            return self._unknown("continuum_initial_scan_readback_unavailable", native)
        if not initial or initial[0]["scanRunId"] != native["record_id"]:
            return self._unknown("continuum_initial_scan_unverified", native)
        observation = await self._qualified_observation(run, provider, native, *initial, scoped=True)
        return AdapterOutcome(observation["outcome"], observation=observation)

    def _inventory_changed(self, observation):
        work = {**observation["work_quiescence"], "state": "unknown", "code": "continuum_work_inventory_unverified",
                "inventory_complete": False, "finding_counts": None, "issue_counts": None,
                "observed_at": self.clock().astimezone(UTC).isoformat().replace("+00:00", "Z")}
        return AdapterOutcome("unknown", observation={**observation, "outcome": "unknown",
                                                      "work_quiescence": work, "observed_at": self.clock().astimezone(UTC).isoformat().replace("+00:00", "Z")})

    async def collect(self, run, native, attempt, provider):
        observed = await self.observe(run, native, attempt, provider)
        if observed.classification != "completed":
            return observed
        eligibility = (observed.observation or {}).get("result_eligibility")
        try:
            require_result_eligibility(run, {"native_job_ref": native, "result_eligibility": eligibility,
                                            "work_quiescence": observed.observation["work_quiescence"]}, now=self.clock())
        except ValueError:
            return observed
        client, environment_id = self._selection(run, provider), native["record_revision"]
        try:
            summaries = await asyncio.to_thread(lambda: list(_pages(client.list_code_findings, "items", environmentId=environment_id, maxResults=100)))
        except (ValueError, BotoCoreError, ClientError, ConnectionError, TimeoutError):
            return self._inventory_changed(observed.observation)
        if any(item.get("environmentId") != environment_id or item.get("scanRunId") != native["record_id"] for item in summaries):
            raise SourceIntegrityError("Continuum findings contain another scan")
        if len({item.get("findingId") for item in summaries}) != len(summaries):
            raise SourceIntegrityError("duplicate Continuum findings")
        if any(item.get("status") in {"SUBMITTED", "VALIDATING"} for item in summaries):
            return self._inventory_changed(observed.observation)
        if any(item.get("status") not in {"CONFIRMED", "DISCARDED"} for item in summaries):
            return AdapterOutcome("unknown")
        files = {entry["path"]: entry["source_ref"] for entry in run.manifest["files"]}
        source_paths = ContinuumSourcePaths(run)
        findings, issues, artifacts = [], {}, []
        for summary in summaries:
            finding = await asyncio.to_thread(client.get_code_finding, environmentId=environment_id, findingId=summary["findingId"])
            if (finding.get("findingId") != summary["findingId"] or finding.get("environmentId") != environment_id
                    or finding.get("scanRunId") != native["record_id"]):
                raise SourceIntegrityError("Continuum finding identity changed")
            if finding.get("status") in {"SUBMITTED", "VALIDATING"}:
                return self._inventory_changed(observed.observation)
            if finding.get("status") not in {"CONFIRMED", "DISCARDED"}:
                return self._inventory_changed(observed.observation)
            if (finding.get("status") != summary.get("status")
                    or any(finding.get(field) != summary.get(field) for field in ("createdIssueId", "duplicateOfIssueId"))):
                return self._inventory_changed(observed.observation)
            path = source_paths.location(finding["filePath"]) if finding.get("filePath") is not None else None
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
                        source_paths.patch(patch)
                    artifacts.append({"issue_id": issue_id, **json_value(artifact)})
        # A SUCCEEDED scan may still have native validation/remediation work.
        if any(issue.get("status") in {"CREATED", "IN_PROGRESS"} for issue in issues.values()):
            return self._inventory_changed(observed.observation)
        if any(issue.get("status") not in {"COMPLETED", "FAILED"} for issue in issues.values()):
            return self._inventory_changed(observed.observation)
        complete = not any(issue.get("status") != "COMPLETED" for issue in issues.values())
        # Recheck source and full inventories after fetching mutable detail/artifacts.
        observed = await self.observe(run, native, attempt, provider)
        if observed.classification != "completed":
            return observed
        eligibility = observed.observation["result_eligibility"]
        try:
            require_result_eligibility(run, {"native_job_ref": native, "result_eligibility": eligibility,
                                            "work_quiescence": observed.observation["work_quiescence"]}, now=self.clock())
        except ValueError:
            return observed
        try:
            final_findings = await asyncio.to_thread(lambda: list(_pages(client.list_code_findings, "items", environmentId=environment_id, maxResults=100)))
            final_issues = await asyncio.to_thread(lambda: list(_pages(client.list_code_issues, "items", environmentId=environment_id, maxResults=100)))
            proof = observed.observation["work_quiescence"]
            if (inventory_signature(final_findings, final_issues) != inventory_signature(summaries, list(issues.values()))
                    or proof["finding_counts"] != {state: sum(item.get("status") == state for item in final_findings) for state in FINDING_STATES}
                    or proof["issue_counts"] != {state: sum(item.get("status") == state for item in final_issues) for state in ISSUE_STATES}):
                return self._inventory_changed(observed.observation)
        except (ValueError, TypeError, AttributeError, BotoCoreError, ClientError, ConnectionError, TimeoutError):
            return self._inventory_changed(observed.observation)
        result = {"native_job_ref": native, "result_eligibility": eligibility, "work_quiescence": observed.observation["work_quiescence"],
                  "findings": findings, "finding_count": len(findings),
                  "coverage": "complete" if complete else "partial", "coverage_mode": "full_snapshot",
                  "continuum": {"environment_id": environment_id, "scan_id": native["record_id"],
                                "source_path_mapping": source_paths.mapping(),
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
