"""Normalize sealed provider findings without changing native evidence."""

import asyncio
import json
from datetime import UTC, datetime
from hashlib import sha256
from uuid import uuid4

from fastapi import HTTPException
from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError

from l5_services.models.finding import Finding
from l5_services.models.publication import Publication
from l5_services.models.publication_retry import PublicationRetryReceipt
from l5_services.models.result import ResultDetail


def _source_identity(source):
    return tuple(source.get(field) for field in (
        "tenant_id", "project_id", "source_connection_id", "record_type", "record_id", "record_revision"
    ))


def _findings_bytes(findings):
    rows = sorted(({"finding_id": finding.finding_id, **finding.payload} for finding in findings),
                  key=lambda item: item["finding_id"])
    return json.dumps({"items": rows}, sort_keys=True, separators=(",", ":")).encode()


def normalize_result(run, result_id, version, collected, now):
    sources = (run.manifest.get("sources") or [] if run.service_id == "devops"
               and run.input.get("capability") == "release_readiness" else run.input.get("sources") or [])
    pinned = {_source_identity(source) for source in sources}
    normalized = []
    seen = {}
    native_job_ref = run.native_job_ref or collected.get("native_job_ref")
    if native_job_ref is None:
        raise ValueError("collected result has no native job identity")
    for raw in collected.get("findings") or []:
        native_id = raw.get("native_id")
        kind = raw.get("kind")
        if not isinstance(native_id, str) or not native_id or kind not in {"candidate_threat", "static_finding"}:
            raise ValueError("finding requires a native identity and supported kind")
        finding_sources = raw.get("source_refs", sources)
        if any(_source_identity(source) not in pinned for source in finding_sources):
            raise ValueError("finding cites a source outside the pinned run")
        validation = raw.get("validation", "candidate" if kind == "candidate_threat" else "unverified")
        if validation not in {"candidate", "supported", "contradicted", "unverified"}:
            raise ValueError("unsupported provider validation")
        payload = {
            "native_id": native_id, "native_job_ref": native_job_ref, "kind": kind,
            "claim": raw["claim"], "provider_severity": raw["provider_severity"],
            "validation": validation, "source_refs": finding_sources,
            "evidence": raw.get("evidence", []), "locations": raw.get("locations", []),
            "assumptions": raw.get("assumptions", []), "mitigations": raw.get("mitigations", []),
        }
        key = (kind, native_id)
        if key in seen:
            if seen[key] != payload:
                raise ValueError("conflicting observations for native finding")
            continue
        seen[key] = payload
        normalized.append(Finding(tenant_id=run.tenant_id, result_id=result_id, finding_id=str(uuid4()),
                                  kind=kind, native_id=native_id, payload=payload))
    coverage = collected.get("coverage", "unknown")
    if coverage not in {"complete", "partial", "unknown"}:
        raise ValueError("invalid provider coverage")
    if ("finding_count" in collected and
            (type(collected["finding_count"]) is not int or collected["finding_count"] != len(normalized))):
        raise ValueError("collected finding count does not match readback")
    if "findings" not in collected and collected.get("finding_count") != 0:
        coverage = "unknown"
    costs = collected.get("costs", [{"kind": "unknown", "currency": "USD"}])
    if any(cost.get("kind") == "unknown" and "amount" in cost for cost in costs):
        raise ValueError("unknown cost must not have an amount")
    scope = run.admission.get("scope") or {
        "tenant_id": run.tenant_id, "product_id": run.product_id, "project_id": run.project_id,
        "relationship_revision": "unknown", "owner_id": "unknown", "visibility": "only_me",
    }
    projection = {
        "result_id": result_id, "run_id": run.run_id, "scope": scope,
        "revision": version, "native_job_ref": native_job_ref,
        "observed_at": now.astimezone(UTC).isoformat().replace("+00:00", "Z"),
        "coverage": coverage, "coverage_mode": collected.get("coverage_mode", "native_observation"),
        "finding_count": len(normalized), "costs": costs,
    }
    exported = _findings_bytes(normalized)
    if len(exported) <= 8 * 1024 * 1024:
        projection["findings_artifact"] = {
            "artifact_id": f"findings-{result_id}", "version": str(version),
            "sha256": sha256(exported).hexdigest(), "media_type": "application/json", "bytes": len(exported),
        }
    if run.service_id == "devops" and run.input.get("capability") == "release_verification":
        projection["service_id"] = "devops"
        projection["admission"] = run.admission
        for key in ("scenarios", "deployment_ref", "source_ref", "independent_observations", "provider_outcome", "cleanup", "deployed_sha", "native_task_id"):
            projection[key] = collected[key]
    for key in ("manifest_ref", "evidence_ref"):
        if key in collected:
            projection[key] = collected[key]
    return ResultDetail(tenant_id=run.tenant_id, result_id=result_id, payload=projection), normalized


class ResultStore:
    def __init__(self, session, runs, *, actor_id=None, clock=None,
                 transform_artifact_store=None, artifact_authority=None, service_id=None):
        self.session = session
        self.runs = {run.run_id: run for run in runs}
        self.actor_id = actor_id
        self.clock = clock or (lambda: datetime.now(UTC))
        self.transform_artifact_store = transform_artifact_store
        self.artifact_authority = artifact_authority
        self.service_id = service_id

    @property
    def transform_reader_ready(self):
        return (self.actor_id is not None and self.transform_artifact_store is not None
                and self.artifact_authority is not None)

    async def publication(self, publication_id):
        if not self.runs:
            raise HTTPException(404, detail={"code": "not_found"})
        tenant_id = next(iter(self.runs.values())).tenant_id
        publication = await self.session.get(Publication, (tenant_id, publication_id))
        if publication is None:
            raise HTTPException(404, detail={"code": "not_found"})
        await self.get(publication.result_id)
        receipt = publication.receipt or {}
        result = {"publication_id": publication.publication_id, "result_id": publication.result_id,
                  "state": publication.state, "contribution_hash": publication.contribution_hash,
                  "invalidation_watermark": publication.invalidation_watermark}
        if publication.state == "published":
            result["receipt_id"] = receipt["receipt_id"]
            result["consumer_revision"] = receipt["consumer_revision"]
        return publication, result

    async def retry_publication(self, publication_id, request, idempotency_key):
        publication, _ = await self.publication(publication_id)
        if self.actor_id is None:
            raise HTTPException(404, detail={"code": "not_found"})
        run = next(iter(self.runs.values()))
        receipt_key = (publication.tenant_id, run.product_id, run.project_id, run.service_id,
                       self.actor_id, idempotency_key)
        request_hash = sha256(json.dumps({"publication_id": publication_id, "body": request},
                                         sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()).hexdigest()
        original = await self.session.get(PublicationRetryReceipt, receipt_key)
        if original is not None:
            if original.request_hash != request_hash:
                raise HTTPException(409, detail={"code": "idempotency_conflict"})
            return original.response
        if publication.state not in {"retry_wait", "pending", "published"}:
            raise HTTPException(409, detail={"code": "publication_not_retryable"})
        if publication.state == "retry_wait":
            changed = await self.session.execute(update(Publication).where(
                Publication.tenant_id == publication.tenant_id,
                Publication.publication_id == publication_id,
                Publication.state == "retry_wait",
                Publication.revision == publication.revision,
            ).values(state="pending", next_due_at=self.clock(), revision=Publication.revision + 1),
                execution_options={"synchronize_session": False})
            if changed.rowcount != 1:
                await self.session.rollback()
                publication, _ = await self.publication(publication_id)
                if publication.state not in {"pending", "published"}:
                    raise HTTPException(409, detail={"code": "publication_not_retryable"})
            await self.session.refresh(publication)
        result = (await self.publication(publication_id))[1]
        self.session.add(PublicationRetryReceipt(
            tenant_id=receipt_key[0], product_id=receipt_key[1], project_id=receipt_key[2],
            service_id=receipt_key[3], actor_id=receipt_key[4], idempotency_key=idempotency_key,
            publication_id=publication_id, request_hash=request_hash, response=result,
        ))
        try:
            await self.session.commit()
        except IntegrityError:
            await self.session.rollback()
            await self.publication(publication_id)
            original = await self.session.get(PublicationRetryReceipt, receipt_key)
            if original is None:
                raise
            if original.request_hash != request_hash:
                raise HTTPException(409, detail={"code": "idempotency_conflict"}) from None
            return original.response
        return result

    async def list(self, cursor=None):
        if not self.runs:
            return []
        from l5_services.models.evidence import AssessmentResult

        records = (await self.session.execute(
            select(ResultDetail, AssessmentResult.run_id).join(
                AssessmentResult,
                (ResultDetail.tenant_id == AssessmentResult.tenant_id)
                & (ResultDetail.result_id == AssessmentResult.result_id),
            ).where(AssessmentResult.run_id.in_(self.runs),
                    AssessmentResult.tenant_id == next(iter(self.runs.values())).tenant_id)
            .order_by(ResultDetail.result_id)
        )).all()
        return [detail.payload for detail, run_id in records if cursor is None or detail.result_id > cursor]

    async def get(self, result_id):
        from l5_services.models.evidence import AssessmentResult

        if not self.runs:
            raise HTTPException(404, detail={"code": "not_found"})
        record = (await self.session.execute(
            select(ResultDetail, AssessmentResult.run_id).join(
                AssessmentResult,
                (ResultDetail.tenant_id == AssessmentResult.tenant_id)
                & (ResultDetail.result_id == AssessmentResult.result_id),
            ).where(ResultDetail.result_id == result_id, AssessmentResult.run_id.in_(self.runs),
                    AssessmentResult.tenant_id == next(iter(self.runs.values())).tenant_id)
        )).first()
        if record is None:
            raise HTTPException(404, detail={"code": "not_found"})
        return record[0].payload

    async def finops_publication_status(self, result_id):
        detail = await self.get(result_id)
        if detail.get("kind") != "finops_cost_inquiry":
            raise HTTPException(404, detail={"code": "not_found"})
        destinations = ("product-context", "engineering-insights")
        publications = (await self.session.scalars(select(Publication).where(
            Publication.tenant_id == next(iter(self.runs.values())).tenant_id,
            Publication.result_id == result_id, Publication.result_version == detail["revision"],
            Publication.destination.in_(destinations),
            Publication.payload["kind"].as_string() == "finops_cost_result",
        ))).all()
        by_destination = {publication.destination: publication for publication in publications}
        consumers = []
        for destination in destinations:
            publication = by_destination.get(destination)
            status = {"destination": destination, "state": publication.state if publication else "missing",
                      "projection_verified_on_ack": False}
            if publication is not None:
                status["publication_id"] = publication.publication_id
                if publication.last_error:
                    status["last_error"] = publication.last_error
                if (publication.state == "published" and publication.receipt is not None
                        and publication.invalidation_watermark == 0):
                    status["receipt_id"] = publication.receipt["receipt_id"]
                    status["consumer_revision"] = publication.receipt["consumer_revision"]
                    status["projection_verified_on_ack"] = True
            consumers.append(status)
        return {"result_id": result_id, "revision": detail["revision"], "consumers": consumers}

    async def cost_contribution(self, result_id, destination):
        from l5_services.models.publication import Publication

        detail = await self.get(result_id)
        if detail.get("kind") != "finops_cost_inquiry" or destination not in {
                "product-context", "engineering-insights"}:
            raise HTTPException(404, detail={"code": "not_found"})
        publication = await self.session.scalar(select(Publication).where(
            Publication.tenant_id == next(iter(self.runs.values())).tenant_id,
            Publication.result_id == result_id, Publication.result_version == detail["revision"],
            Publication.destination == destination, Publication.state == "published",
            Publication.invalidation_watermark == 0,
        ))
        if publication is None or publication.receipt is None:
            raise HTTPException(404, detail={"code": "not_found"})
        payload = publication.payload
        if (payload.get("kind") != "finops_cost_result"
                or payload.get("scope") != detail["scope"]
                or payload.get("result_ref", {}).get("record_id") != result_id
                or payload["result_ref"].get("record_revision") != str(detail["revision"])
                or payload.get("cost") != {field: value for field, value in detail.items()
                                           if field not in {"result_id", "revision", "scope"}}
                or sha256(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
                != publication.contribution_hash):
            raise HTTPException(404, detail={"code": "not_found"})
        return {**payload, "contribution_hash": publication.contribution_hash,
                "citation": {"result_ref": payload["result_ref"],
                             "evidence_refs": payload["evidence_refs"]}}

    @property
    def transform_contribution_reader_ready(self):
        return self.actor_id is not None

    async def transform_contribution(self, result_id, destination):
        if not self.transform_contribution_reader_ready or destination not in {
                "product-context", "engineering-insights"}:
            raise HTTPException(404, detail={"code": "not_found"})
        detail = await self.get(result_id)
        run = self.runs.get(detail.get("run_id"))
        if run is None or run.service_id != "transform" or detail.get("service_id") != "transform":
            raise HTTPException(404, detail={"code": "not_found"})
        publication = await self.session.scalar(select(Publication).where(
            Publication.tenant_id == run.tenant_id,
            Publication.result_id == result_id, Publication.result_version == detail["revision"],
            Publication.destination == destination, Publication.state == "published",
            Publication.invalidation_watermark == 0,
            Publication.payload["kind"].as_string() == "transform_result",
        ))
        if publication is None or publication.receipt is None:
            raise HTTPException(404, detail={"code": "not_found"})
        from l5_services.publication.contributions import validate_receipt

        payload = publication.payload
        retained = detail.get("retained_artifacts") or {}
        evidence_refs = [{"kind": name, "artifact": reference}
                         for name, reference in sorted(retained.items())]
        try:
            expiration = datetime.fromisoformat(detail["retention_expires_at"].replace("Z", "+00:00"))
            valid_receipt = validate_receipt(publication, publication.receipt)
        except (KeyError, AttributeError, ValueError):
            raise HTTPException(404, detail={"code": "not_found"}) from None
        if (expiration.tzinfo is None or expiration <= self.clock()
                or not retained or "original_patch" not in retained
                or any(reference.get("revoked_at") or reference.get("tenant_id") != run.tenant_id
                       or reference.get("project_id") != run.project_id
                       for reference in retained.values())
                or payload.get("scope") != detail["scope"]
                or detail["scope"] != (run.scope or (run.admission or {}).get("scope"))
                or payload.get("result") != detail
                or payload.get("source_refs") != run.input.get("sources")
                or payload.get("goal") != run.input.get("transform_input", {}).get("goal")
                or payload.get("evidence_refs") != evidence_refs
                or payload.get("result_ref") != {
                    "tenant_id": run.tenant_id, "project_id": run.project_id,
                    "source_connection_id": "l5-transform", "record_type": "transform_result",
                    "record_id": result_id, "record_revision": str(detail["revision"])}
                or valid_receipt["contribution_id"] != publication.publication_id
                or sha256(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
                != publication.contribution_hash):
            raise HTTPException(404, detail={"code": "not_found"})
        return {**payload, "contribution_hash": publication.contribution_hash,
                "citation": {"result_ref": payload["result_ref"],
                             "evidence_refs": payload["evidence_refs"]}}

    async def findings(self, result_id, cursor=None):
        await self.get(result_id)
        query = select(Finding).where(Finding.result_id == result_id,
                                      Finding.tenant_id == next(iter(self.runs.values())).tenant_id)
        if cursor is not None:
            query = query.where(Finding.finding_id > cursor)
        findings = (await self.session.scalars(query.order_by(Finding.finding_id))).all()
        return [{"finding_id": finding.finding_id, **finding.payload} for finding in findings]

    async def _transform_artifact(self, artifact_id):
        if not self.transform_reader_ready:
            raise HTTPException(503, detail={"code": "artifact_unavailable"})
        matches = []
        for result in await self.list():
            if result.get("service_id") != "transform":
                continue
            run = self.runs[result["run_id"]]
            for reference in result.get("retained_artifacts", {}).values():
                if reference.get("artifact_id") == artifact_id:
                    matches.append((run, reference))
        if not matches:
            raise HTTPException(404, detail={"code": "not_found"})
        if len(matches) != 1:
            raise HTTPException(503, detail={"code": "artifact_unavailable"})
        run, reference = matches[0]
        if (reference.get("tenant_id") != run.tenant_id
                or reference.get("project_id") != run.project_id
                or reference.get("media_type") not in {"text/x-diff", "text/plain"}
                or not isinstance(reference.get("version"), str)
                or not reference["version"] or type(reference.get("bytes")) is not int
                or reference["bytes"] < 0 or not isinstance(reference.get("sha256"), str)
                or len(reference["sha256"]) != 64):
            raise HTTPException(503, detail={"code": "artifact_unavailable"})
        try:
            expiration = datetime.fromisoformat(reference["expires_at"].replace("Z", "+00:00"))
        except (KeyError, AttributeError, ValueError):
            raise HTTPException(503, detail={"code": "artifact_unavailable"}) from None
        if expiration.tzinfo is None:
            raise HTTPException(503, detail={"code": "artifact_unavailable"})
        if reference.get("revoked_at") or expiration <= self.clock():
            raise HTTPException(404, detail={"code": "not_found"})
        try:
            contents = await asyncio.wait_for(self.transform_artifact_store.read(
                reference=reference, authority=self.artifact_authority), timeout=5)
        except PermissionError:
            raise HTTPException(404, detail={"code": "not_found"}) from None
        except (FileNotFoundError, TimeoutError):
            raise HTTPException(503, detail={"code": "artifact_unavailable"}) from None
        if (not isinstance(contents, bytes) or len(contents) != reference["bytes"]
                or sha256(contents).hexdigest() != reference["sha256"]):
            raise HTTPException(503, detail={"code": "artifact_unavailable"})
        return reference, contents

    async def artifact(self, artifact_id):
        if self.service_id == "transform" or (self.runs and all(run.service_id == "transform" for run in self.runs.values())):
            return await self._transform_artifact(artifact_id)
        if artifact_id.startswith("readback-"):
            from l5_services.models.evidence import AssessmentResult

            result_id = artifact_id.removeprefix("readback-")
            result = await self.get(result_id)
            reference = result.get("evidence_ref") if result.get("origin") == "native" else None
            if reference is None or reference["artifact_id"] != artifact_id:
                raise HTTPException(404, detail={"code": "not_found"})
            raw = await self.session.get(AssessmentResult, (result["scope"]["tenant_id"], result_id))
            if raw is None:
                raise HTTPException(404, detail={"code": "not_found"})
            from l5_services.devops.results import evidence_bytes

            contents = evidence_bytes(raw.payload)
            if len(contents) != reference["bytes"] or sha256(contents).hexdigest() != reference["sha256"]:
                raise HTTPException(503, detail={"code": "artifact_unavailable"})
            return reference, contents
        if not artifact_id.startswith("findings-"):
            raise HTTPException(404, detail={"code": "not_found"})
        result_id = artifact_id.removeprefix("findings-")
        result = await self.get(result_id)
        reference = result.get("findings_artifact")
        if reference is None or reference["artifact_id"] != artifact_id:
            raise HTTPException(404, detail={"code": "not_found"})
        contents = json.dumps({"items": await self.findings(result_id)},
                              sort_keys=True, separators=(",", ":")).encode()
        if len(contents) != reference["bytes"] or sha256(contents).hexdigest() != reference["sha256"]:
            raise HTTPException(503, detail={"code": "artifact_unavailable"})
        return reference, contents

    async def compare(self, baseline_result_id, candidate_result_id):
        from l5_services.models.evidence import AssessmentResult

        baseline = await self.get(baseline_result_id)
        candidate = await self.get(candidate_result_id)
        base_run = self.runs[baseline["run_id"]]
        next_run = self.runs[candidate["run_id"]]
        base_raw = (await self.session.get(AssessmentResult, (base_run.tenant_id, baseline_result_id))).payload
        next_raw = (await self.session.get(AssessmentResult, (next_run.tenant_id, candidate_result_id))).payload
        outcome = {"comparability": "incomparable", "reasons": [],
                   "baseline_revision": baseline["revision"], "candidate_revision": candidate["revision"],
                   "new_findings": [], "unchanged_findings": [], "resolved_findings": []}
        if (base_run.tenant_id, base_run.product_id, base_run.project_id) != (
                next_run.tenant_id, next_run.product_id, next_run.project_id):
            outcome["reasons"].append("assessment_scope_changed")
        if base_run.input.get("capability") != next_run.input.get("capability"):
            outcome["reasons"].append("capability_changed")
        source_fields = ("tenant_id", "project_id", "source_connection_id", "record_type", "record_id")

        def selected_sources(run):
            return sorted(tuple(source.get(field) for field in source_fields)
                          for source in run.input.get("sources", []))

        if not selected_sources(base_run) or selected_sources(base_run) != selected_sources(next_run):
            outcome["reasons"].append("source_selection_changed")
        base_adapter = (base_run.admission or {}).get("adapter_revision")
        next_adapter = (next_run.admission or {}).get("adapter_revision")
        if base_adapter is None or base_adapter != next_adapter:
            outcome["reasons"].append("adapter_version_changed_or_unknown")
        for version in ("provider_version", "rule_version"):
            if not base_raw.get(version) or not next_raw.get(version):
                outcome["reasons"].append(f"{version}_unknown")
            elif base_raw[version] != next_raw[version]:
                outcome["reasons"].append(f"{version}_changed")
        if baseline["coverage_mode"] != candidate["coverage_mode"]:
            outcome["reasons"].append("coverage_mode_changed")
        if outcome["reasons"]:
            return outcome

        def covered_files(run):
            files = (run.manifest or {}).get("files") or []
            return {(tuple(entry["source_ref"].get(field) for field in source_fields), entry["path"]):
                    entry["sha256"] for entry in files}

        base_files, next_files = covered_files(base_run), covered_files(next_run)
        if not base_files or not next_files:
            outcome["reasons"].append("sealed_file_coverage_unavailable")
            return outcome
        comparable_files = {file for file in base_files.keys() & next_files.keys()
                            if base_files[file] == next_files[file]}
        if base_files != next_files:
            outcome["reasons"].append("source_files_changed_or_unscanned")
        if baseline["coverage"] != "complete" or candidate["coverage"] != "complete":
            outcome["reasons"].append("coverage_incomplete")
        outcome["comparability"] = "partial" if outcome["reasons"] else "comparable"
        if "coverage_incomplete" in outcome["reasons"]:
            return outcome

        def covered(finding):
            sources = {tuple(source.get(field) for field in source_fields) for source in finding["source_refs"]}
            if not sources or not sources <= {identity for identity, _ in comparable_files}:
                return False
            if base_run.input["capability"] != "code_review":
                return True
            locations = finding["locations"]
            return bool(locations) and all(
                any(identity in sources and path == location.split(":", 1)[0]
                    for identity, path in comparable_files)
                for location in locations
            )

        base_findings = {((item["kind"], item["native_id"])): item
                         for item in await self.findings(baseline_result_id)}
        next_findings = {((item["kind"], item["native_id"])): item
                         for item in await self.findings(candidate_result_id)}
        for identity, finding in next_findings.items():
            if not covered(finding):
                if "finding_location_not_covered" not in outcome["reasons"]:
                    outcome["reasons"].append("finding_location_not_covered")
                continue
            previous = base_findings.get(identity)
            if previous is None:
                outcome["new_findings"].append(finding["finding_id"])
            elif covered(previous) and previous["claim"] == finding["claim"]:
                outcome["unchanged_findings"].append(finding["finding_id"])
            elif "finding_claim_changed_or_uncovered" not in outcome["reasons"]:
                outcome["reasons"].append("finding_claim_changed_or_uncovered")
        if not outcome["reasons"]:
            outcome["resolved_findings"] = [finding["finding_id"] for identity, finding in base_findings.items()
                                            if identity not in next_findings and covered(finding)]
            if len(outcome["resolved_findings"]) != len(base_findings.keys() - next_findings.keys()):
                outcome["reasons"].append("baseline_location_not_covered")
                outcome["resolved_findings"] = []
        if outcome["reasons"]:
            outcome["comparability"] = "partial"
        for key in ("new_findings", "unchanged_findings", "resolved_findings"):
            outcome[key].sort()
        return outcome
