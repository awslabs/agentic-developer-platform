"""Release operations through the existing Product-scoped GitLab Task client.

The selected project CI file receives the existing ADP transport inputs as
pipeline variables. A successful job publishes delivery.json using the shared
v2 delivery schema, with the pipeline ID as run_id and run_attempt set to one.
Native retries are observed through the current job IDs, never dispatched here.
"""

import base64
import hashlib
import re
from types import SimpleNamespace
from urllib.parse import quote

from src.agentauth.task_gitlab_connection import task_client
from src.agentauth.task_gitlab_source import branch, safe_path
from src.agentauth.task_gitlab_source import repository as read_repository
from src.agentauth.task_repository_scope import object_sha, require
from src.orchestration.delivery_contract import DeliveryContract, WorkflowDeliveryEvidence, verify_delivery_evidence


def transport_inputs(release, correlation, dispatch_revision):
    contract = DeliveryContract.model_validate(release["pipeline"]["release_contract"])
    require(isinstance(correlation, str) and re.fullmatch(r"[A-Za-z0-9_-]{1,64}", correlation))
    return {
        **contract.inputs,
        "adp_correlation": correlation,
        "adp_source_revision": contract.baseline_revision,
        "adp_definition_revision": dispatch_revision,
    }


async def definition(api, release, binding, journal):
    project = await read_repository(api, binding)
    path = project.get("ci_config_path") or ".gitlab-ci.yml"
    require(safe_path(path) and path == release["pipeline"]["workflow_id"], "GitLab release configuration differs from selection")
    require(project.get("default_branch") == binding["base_branch"] and release["pipeline"]["purpose"] == "deployment")
    contract = DeliveryContract.model_validate(release["pipeline"]["release_contract"])
    selected = [
        ref["record_revision"]
        for ref in release["configuration"]["sources"]
        if ref["record_type"] == "repository_commit" and ref["record_id"] == binding["repository_id"]
    ]
    require(selected == [contract.baseline_revision])
    require(contract.workflow_inputs == {"environment": release["pipeline"]["deployment_environment"]})
    revision = journal["binding"]["dispatch_revision"] if journal else await branch(api, binding["base_branch"])
    blobs = []
    for ref in (contract.definition_revision, revision):
        record = await api.get("/repository/files/" + quote(path, safe=""), params={"ref": ref})
        require(record.get("encoding") == "base64" and type(record.get("size")) is int and 0 < record["size"] <= 128 * 1024)
        content = base64.b64decode(record["content"], validate=True)
        require(len(content) == record["size"] and object_sha("blob", content) == record.get("blob_id"))
        require(record.get("commit_id") == ref and record.get("file_path") == path)
        blobs.append(record["blob_id"])
    require(blobs[0] == blobs[1], "GitLab release definition changed")
    result = {
        "provider": "gitlab",
        "repository_id": binding["repository_id"],
        "source_revision": contract.baseline_revision,
        "workflow_id": path,
        "workflow_path": path,
        "workflow_blob": blobs[0],
        "dispatch_ref": binding["base_branch"],
        "dispatch_revision": revision,
        "environment": release["pipeline"]["environment_id"],
        "deployment_environment": release["pipeline"]["deployment_environment"],
        "contract_digest": contract.digest,
        "target_resource_kind": contract.resource_kind,
        "target_resource_id": contract.resource_id,
    }
    if journal:
        require(
            all(
                journal["binding"].get(key) == result[key]
                for key in ("source_revision", "workflow_path", "workflow_blob", "dispatch_revision", "contract_digest")
            )
        )
    return result


async def artifact(api, job_id):
    await api.authorize()
    async with api.client.stream(
        "GET", api.root + f"/jobs/{job_id}/artifacts/delivery.json", headers=api.headers, follow_redirects=False
    ) as response:
        if response.status_code == 404:
            return None
        require(response.status_code == 200, "GitLab release report unavailable")
        raw = bytearray()
        async for chunk in response.aiter_bytes():
            raw.extend(chunk)
            require(len(raw) <= 65536, "GitLab release report exceeds limit")
    await api.authorize()
    return bytes(raw)


async def observe_run(api, release, result, pipeline, correlation):
    contract = DeliveryContract.model_validate(release["pipeline"]["release_contract"])
    state = pipeline.get("status")
    terminal = {"success": "success", "failed": "failure", "canceled": "cancelled", "skipped": "skipped"}
    require(state in {*terminal, "created", "waiting_for_resource", "preparing", "pending", "running", "manual", "scheduled"})
    run = {
        "run_id": pipeline["id"],
        "run_attempt": 1,
        "status": "completed" if state in terminal else "in_progress",
        "conclusion": terminal.get(state),
        "url": api.binding.provider_instance + "/" + api.binding.repo + f"/-/pipelines/{pipeline['id']}",
        "verification": "unverified",
        "revision_evidence": {"status": "missing_report"},
        "critical_suite_reports": [{"suite_id": ref["record_id"], "status": "missing_report"} for ref in release["configuration"]["critical_suites"]],
    }
    jobs = await api.jobs(pipeline)
    require(len(jobs) <= 64, "GitLab release job history exceeds limit")
    run["jobs"] = [{"job_id": job["id"], "name": job["name"], "status": job["status"]} for job in jobs]
    if state == "failed":
        excerpts = []
        truncated = False
        for job in jobs:
            if job["status"] == "failed":
                trace, _ = await api.request("GET", f"/jobs/{job['id']}/trace", _trace=True)
                excerpts.append(trace["details"])
                truncated = truncated or trace["truncated"]
        text = "\n".join(excerpts)
        run["diagnostics"] = (
            {
                "status": "observed",
                "excerpt": text.encode()[:8192].decode("utf-8", errors="ignore"),
                "truncated": truncated or len(text.encode()) > 8192,
            }
            if text
            else {"status": "unavailable", "reason": "run_logs_unavailable"}
        )
        run["repair_policy"] = {
            "allowed": release["configuration"].get("allow_repair", False),
            "max_attempts": release["configuration"].get("max_repair_attempts", 2),
        }
    if state == "success":
        reports = []
        for job in jobs:
            if job["status"] == "success" and (job.get("artifacts_file") or {}).get("filename"):
                raw = await artifact(api, job["id"])
                if raw is not None:
                    reports.append((job["id"], raw))
        require(len(reports) <= 1, "GitLab release report is ambiguous")
        if reports:
            job_id, raw = reports[0]
            evidence = WorkflowDeliveryEvidence.model_validate_json(raw)
            context = SimpleNamespace(
                repository_id=int(result["repository_id"]),
                run_id=pipeline["id"],
                run_attempt=1,
                workflow_path=result["workflow_path"],
                workflow_revision=result["dispatch_revision"],
                source_revision=result["source_revision"],
                correlation=correlation,
                account_id=evidence.account_id,
                region=evidence.region,
                resource_kind=contract.resource_kind,
                resource_id=contract.resource_id,
            )
            digest = hashlib.sha256(raw).hexdigest()
            reference = api.root + f"/jobs/{job_id}/artifacts/delivery.json"
            verify_delivery_evidence(
                evidence, contract=contract, context=context, component=release["pipeline"]["component_id"], digest=digest, reference=reference
            )
            checks = {check.id: check for check in evidence.checks}
            run["critical_suite_reports"] = [
                {
                    "suite_id": ref["record_id"],
                    "status": "verified" if ref["record_id"] in checks and checks[ref["record_id"]].outcome == "passed" else "missing_report",
                }
                for ref in release["configuration"]["critical_suites"]
            ]
            run["revision_evidence"] = {
                "status": "verified",
                "artifact_id": job_id,
                "archive_sha256": digest,
                "source_revision": result["source_revision"],
                "workflow_revision": result["dispatch_revision"],
            }
            run["delivery_evidence"] = {
                "status": "workflow_verified",
                "artifact_sha256": digest,
                "evidence_ref": reference,
                "actual_revision": evidence.actual_revision,
                "account_id": evidence.account_id,
                "region": evidence.region,
                "produced_at": evidence.produced_at.isoformat(),
                "target_resource_kind": evidence.resource_kind,
                "target_resource_id": evidence.resource_id,
            }
    current = await api.pipeline(pipeline["id"], result["dispatch_revision"])
    require(current == pipeline and await api.jobs(current) == jobs, "GitLab release changed during inspection")
    return run


async def inspect_gitlab_release(*, db, tenant, release, repository, reauthorize, correlation=None, provider_client=None, journal=None):
    binding = repository["binding"]
    async with task_client(db=db, tenant=tenant, binding=binding, reauthorize=reauthorize, provider_client=provider_client) as api:
        result = await definition(api, release, binding, journal)
        if correlation is None:
            return result
        inputs = transport_inputs(release, correlation, result["dispatch_revision"])
        observed = journal.get("observed") if journal else None
        candidates = (
            [{"id": observed["run_id"]}] if observed else await api.pages("/pipelines", params={"sha": result["dispatch_revision"], "source": "api"})
        )
        require(len(candidates) <= 64, "GitLab release pipeline history exceeds limit")
        matches = []
        for candidate in candidates:
            pipeline = await api.pipeline(candidate["id"], result["dispatch_revision"])
            require(pipeline.get("source") == "api" and pipeline.get("ref") == result["dispatch_ref"])
            variables = await api.pages(f"/pipelines/{pipeline['id']}/variables")
            values = {item["key"]: item["value"] for item in variables}
            require(len(values) == len(variables), "GitLab release variables are ambiguous")
            if values.get("adp_correlation") == correlation:
                require(all(values.get(key) == value for key, value in inputs.items()), "GitLab release inputs changed")
                matches.append(pipeline)
        require(len(matches) <= 1 and (not observed or len(matches) == 1), "GitLab release dispatch cannot be reconciled")
        if matches:
            result["observed_run"] = await observe_run(api, release, result, matches[0], correlation)
        await api.authorize()
        return result


async def dispatch_gitlab_release(*, db, tenant, release, repository, preflight, reauthorize, correlation, provider_client=None, on_effect=None):
    binding = repository["binding"]
    async with task_client(db=db, tenant=tenant, binding=binding, reauthorize=reauthorize, provider_client=provider_client) as api:
        current = await definition(api, release, binding, None)
        require(
            all(preflight.get(key) == value for key, value in current.items()) and preflight.get("observed_run") is None,
            "GitLab dispatch preflight changed",
        )
        authorize = api.authorize

        async def authorize_dispatch():
            await authorize()
            if on_effect is not None:
                on_effect()

        api.authorize = authorize_dispatch
        await api.request(
            "POST",
            "/pipeline",
            body={
                "ref": current["dispatch_ref"],
                "variables": [
                    {"key": key, "value": value, "variable_type": "env_var"}
                    for key, value in transport_inputs(release, correlation, current["dispatch_revision"]).items()
                ],
            },
        )


async def observe_gitlab_repair(*, db, tenant, release, repository, receipt, reauthorize, provider_client=None):
    binding = repository["binding"]
    async with task_client(db=db, tenant=tenant, binding=binding, reauthorize=reauthorize, provider_client=provider_client) as api:
        pull = await api.merge_request(receipt["number"])
        require(
            pull["sha"] == receipt["provider_head"]
            and pull["source_branch"] == receipt["branch"]
            and pull["target_branch"] == binding["base_branch"]
            and pull.get("draft") is False
        )
        require(pull["state"] in {"opened", "merged"}, "Release repair MR was closed without merge")
        approvals = await api.get(f"/merge_requests/{receipt['number']}/approvals")
        state = await api.get(f"/merge_requests/{receipt['number']}/approval_state")
        settings = await api.get("/approvals")
        reviewers = sorted({item["user"]["id"] for item in approvals.get("approved_by", []) if item["user"]["id"] != pull["author"]["id"]})
        rules = state.get("rules")
        require(
            isinstance(rules, list)
            and all(
                type(rule.get("approvals_required")) is int and rule["approvals_required"] >= 0 and type(rule.get("approved")) is bool
                for rule in rules
            )
        )
        approved = (
            bool(reviewers)
            and approvals.get("approvals_left") == 0
            and all(rule["approved"] for rule in rules)
            and settings.get("reset_approvals_on_push") is True
        )
        policy = {
            "head_revision": receipt["provider_head"],
            "review_ids": reviewers,
            "required_approvals": max([1, *[rule["approvals_required"] for rule in rules]]),
            "provider": "gitlab",
        }
        merged = pull.get("merge_commit_sha") or pull.get("squash_commit_sha") if pull["state"] == "merged" else None
        checks = None
        if pull["state"] == "merged":
            require(isinstance(merged, str) and re.fullmatch(r"[a-f0-9]{40}", merged))
            pipelines = await api.pages("/pipelines", params={"sha": merged, "ref": binding["base_branch"]})
            require(len(pipelines) <= 64)
            latest = max(pipelines, key=lambda item: item["id"], default=None)
            jobs = []
            if latest:
                pipeline = await api.pipeline(latest["id"], merged)
                require(pipeline.get("ref") == binding["base_branch"] and pipeline.get("source") == "push")
                jobs = await api.jobs(pipeline)
            required = set(release["pipeline"]["release_contract"]["required_checks"]) | {
                ref["record_id"] for ref in release["configuration"]["critical_suites"]
            }
            selected = {job["name"]: job for job in jobs if job["name"] in required}
            require(len(selected) == len([job for job in jobs if job["name"] in required]), "Merged GitLab checks are ambiguous")
            checks = {
                "revision": merged,
                "status": "passed"
                if required == selected.keys() and all(job["status"] == "success" for job in selected.values()) and pipeline["status"] == "success"
                else "failed_or_pending",
                "checks": [{"name": name, "check_id": job["id"], "conclusion": job["status"]} for name, job in selected.items()],
            }
        require(
            await api.merge_request(receipt["number"]) == pull
            and await api.get(f"/merge_requests/{receipt['number']}/approvals") == approvals
            and await api.get(f"/merge_requests/{receipt['number']}/approval_state") == state,
            "GitLab release approval changed during inspection",
        )
        await api.authorize()
        return {
            "status": "awaiting_review" if merged is None else "merged_unverified",
            "pr_number": receipt["number"],
            "pr_url": receipt["url"],
            "head_revision": receipt["provider_head"],
            "merge_revision": merged,
            "approval": "review_observed_on_head" if approved else "unverified",
            "approval_gate": "policy_observed" if approved and merged is None and pull.get("detailed_merge_status") == "mergeable" else "unverified",
            "critical_suites": "unverified",
            "merged_revision_checks": checks,
            **({"approved_review_ids": reviewers, "approval_policy": policy} if approved else {}),
        }
