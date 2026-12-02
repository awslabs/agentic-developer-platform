"""Read-only preflight for a pinned, Product-selected GitHub release workflow."""

import hashlib
import re
from dataclasses import replace
from types import SimpleNamespace
from urllib.parse import quote
from zipfile import BadZipFile

import httpx
from pydantic import ValidationError

from src.agentauth.actions_logs import fetch_log_tail
from src.agentauth.github_operation_service import installation_token
from src.agentauth.github_operations import OperationRefusedError
from src.agentauth.task_repository_source import authorize_source_connection
from src.orchestration.delivery_contract import DeliveryContract, verify_delivery_evidence
from src.orchestration.deployment_manifest import WorkflowRef
from src.orchestration.deployment_release_provider import ReleaseProvider
from src.orchestration.deployment_workflow_provider import TRANSPORT_INPUTS, WorkflowDefinition, WorkflowRun, decode_workflow_content
from src.orchestration.review_cycle import CycleBlockedError


def release_workflow_matches(observation, pipeline):
    path = observation.get("workflow_path")
    if observation.get("provider", "github") == "gitlab":
        from src.agentauth.task_gitlab_source import safe_path

        return safe_path(path) and path == pipeline["workflow_id"]
    return (
        observation.get("provider", "github") == "github"
        and isinstance(path, str)
        and re.fullmatch(r"\.github/workflows/[A-Za-z0-9][A-Za-z0-9_.-]*\.ya?ml", path) is not None
        and (pipeline["workflow_id"].isdecimal() or path == ".github/workflows/" + pipeline["workflow_id"])
    )


async def inspect_release(**kwargs):
    if kwargs["repository"]["binding"]["provider"] == "gitlab":
        from src.agentauth.task_release_gitlab import inspect_gitlab_release

        return await inspect_gitlab_release(**kwargs)
    return await inspect_github_release(**kwargs)


async def dispatch_release(**kwargs):
    if kwargs["repository"]["binding"]["provider"] == "gitlab":
        from src.agentauth.task_release_gitlab import dispatch_gitlab_release

        return await dispatch_gitlab_release(**kwargs)
    return await dispatch_github_release(**kwargs)


async def inspect_github_release(*, db, tenant, release, repository, reauthorize, correlation=None, provider_client=None, journal=None):
    binding = repository["binding"]
    pipeline = release["pipeline"]
    if binding["provider"] != "github" or pipeline["purpose"] != "deployment":
        raise OperationRefusedError("Release pipeline provider is unavailable")
    workflow_id = pipeline["workflow_id"]
    if not (re.fullmatch(r"[1-9][0-9]{0,19}", workflow_id) or re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*\.ya?ml", workflow_id)):
        raise OperationRefusedError("Release workflow identifier is invalid")
    selected = [
        ref["record_revision"]
        for ref in release["configuration"]["sources"]
        if ref["record_type"] == "repository_commit" and ref["record_id"] == binding["repository_id"]
    ]
    if len(selected) != 1 or not re.fullmatch(r"[a-f0-9]{40}", selected[0]):
        raise OperationRefusedError("Release source revision is unavailable")
    source = selected[0]
    contract = DeliveryContract.model_validate(pipeline["release_contract"]) if pipeline.get("release_contract") is not None else None

    async def authorize():
        await reauthorize()
        if await authorize_source_connection(db=db, tenant=tenant, binding=binding) != installation:
            raise OperationRefusedError("Release connection changed")

    await reauthorize()
    installation = await authorize_source_connection(db=db, tenant=tenant, binding=binding)
    token = await installation_token(
        org_id=tenant,
        installation_id=installation,
        repository=binding["repository"],
        permissions={"actions": "read", "contents": "read", "metadata": "read"},
    )

    class ScopedReader(ReleaseProvider):
        async def token(self, provider_binding, *, write=False):
            if write:
                raise OperationRefusedError("Release inspection is read-only")
            await authorize()
            return token

        async def request(self, provider_binding, method, path, **kwargs):
            if method != "GET":
                raise OperationRefusedError("Release preflight is read-only")
            await authorize()
            if kwargs.pop("token", token) != token:
                raise OperationRefusedError("Release inspection token changed")
            return await super().request(provider_binding, method, path, token=token, **kwargs)

    provider = ScopedReader(client=provider_client)
    provider_binding = SimpleNamespace(repo=binding["repository"], provider_repository_id=int(binding["repository_id"]))
    workflow = (
        await provider.request(provider_binding, "GET", f"/repos/{binding['repository']}/actions/workflows/{quote(workflow_id, safe='')}")
    ).json()
    if not isinstance(workflow, dict):
        raise OperationRefusedError("Release workflow response is invalid")
    path = workflow.get("path")
    if (
        workflow.get("state") != "active"
        or type(workflow.get("id")) is not int
        or not isinstance(path, str)
        or not re.fullmatch(r"\.github/workflows/[A-Za-z0-9][A-Za-z0-9_.-]*\.ya?ml", path)
        or (workflow_id.isdecimal() and workflow["id"] != int(workflow_id))
        or (not workflow_id.isdecimal() and path != ".github/workflows/" + workflow_id)
        or path == ".github/workflows/run-gateway-migrations.yml"
    ):
        raise OperationRefusedError("Release workflow differs from Product selection")
    definition = await provider.definition(
        provider_binding,
        SimpleNamespace(path=path, definition_revision=contract.definition_revision if contract else source),
        source,
        for_dispatch=journal is None,
        generic_delivery=contract is not None,
    )
    if journal is not None:
        retained = journal["binding"]
        if retained.get("workflow_path") != path or retained.get("source_revision") != source:
            raise OperationRefusedError("Release journal workflow changed")
        record = (
            await provider.request(
                provider_binding, "GET", f"/repos/{binding['repository']}/contents/{path}", params={"ref": retained["dispatch_revision"]}
            )
        ).json()
        content = decode_workflow_content(record)
        blob = hashlib.sha1(b"blob " + str(len(content)).encode() + b"\0" + content, usedforsecurity=False).hexdigest()
        if blob != record.get("sha") or blob != retained.get("workflow_blob") or blob != definition.blob_sha:
            raise OperationRefusedError("Release journal definition changed")
        definition = replace(definition, dispatch_ref=binding["base_branch"], dispatch_revision=retained["dispatch_revision"])
    if (
        not definition.dispatchable
        or definition.dispatch_ref != binding["base_branch"]
        or set(definition.defaults) != TRANSPORT_INPUTS | {"environment"} | ({"adp_contract_digest"} if contract else set())
        or definition.defaults.get("environment") != pipeline["deployment_environment"]
        or not pipeline["deployment_environment"]
        or "adp_approved_revision" in definition.defaults
        or (
            contract is not None
            and (set(contract.workflow_inputs) != {"environment"} or definition.defaults.get("adp_contract_digest") not in {"", contract.digest})
        )
    ):
        raise OperationRefusedError("Release workflow cannot safely dispatch to the selected target")
    await authorize()
    result = {
        "provider": "github",
        "repository_id": binding["repository_id"],
        "source_revision": source,
        "workflow_id": workflow["id"],
        "workflow_path": path,
        "workflow_blob": definition.blob_sha,
        "dispatch_ref": definition.dispatch_ref,
        "dispatch_revision": definition.dispatch_revision,
        "environment": pipeline["environment_id"],
        "deployment_environment": pipeline["deployment_environment"],
    }
    if contract is not None:
        result["contract_digest"] = contract.digest
        result["target_resource_kind"] = contract.resource_kind
        result["target_resource_id"] = contract.resource_id
    if correlation is not None:
        if not isinstance(correlation, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", correlation):
            raise OperationRefusedError("Release correlation is invalid")
        if journal is not None and journal.get("observed") is not None:
            runs = [
                (
                    await provider.request(provider_binding, "GET", f"/repos/{binding['repository']}/actions/runs/{journal['observed']['run_id']}")
                ).json()
            ]
        else:
            runs = await provider.runs(provider_binding, source, correlation)
        matching = [
            run
            for run in runs
            if isinstance(run, dict)
            and run.get("event") == "workflow_dispatch"
            and run.get("display_title") == "ADP deployment " + correlation
            and run.get("head_sha") == definition.dispatch_revision
            and isinstance(run.get("repository"), dict)
            and run["repository"].get("id") == int(binding["repository_id"])
            and str(run.get("path", "")).split("@", 1)[0] == path
        ]
        if journal is not None and journal.get("observed") is not None:
            observed = journal["observed"]
            matching = [run for run in matching if (run.get("id"), run.get("run_attempt")) == (observed["run_id"], observed["run_attempt"])]
            if len(matching) != 1:
                raise OperationRefusedError("Release provider run identity changed")
        if len(matching) > 1:
            raise OperationRefusedError("Release provider response is ambiguous")
        if matching:
            run = matching[0]
            if (
                type(run.get("id")) is not int
                or run["id"] <= 0
                or type(run.get("run_attempt")) is not int
                or run["run_attempt"] <= 0
                or run.get("status") not in {"queued", "in_progress", "completed", "waiting", "pending", "requested"}
                or run.get("conclusion")
                not in {
                    None,
                    "success",
                    "failure",
                    "cancelled",
                    "timed_out",
                    "action_required",
                    "neutral",
                    "skipped",
                    "startup_failure",
                    "stale",
                }
            ):
                raise OperationRefusedError("Release run response is invalid")
            result["observed_run"] = {
                "run_id": run["id"],
                "run_attempt": run["run_attempt"],
                "status": run["status"],
                "conclusion": run.get("conclusion") if run["status"] == "completed" else None,
                "url": f"https://github.com/{binding['repository']}/actions/runs/{run['id']}",
                "verification": "unverified",
            }
            try:
                observed_context = await provider.context(provider_binding, run, path)
            except (BadZipFile, ValidationError, ValueError):
                raise OperationRefusedError("Release context report is invalid") from None
            if observed_context is not None:
                context, artifact_id, digest = observed_context
                if (
                    context.workflow_revision != definition.dispatch_revision
                    or context.source_revision != source
                    or context.correlation != correlation
                    or context.inputs.get("environment") != pipeline["deployment_environment"]
                    or (
                        contract is not None
                        and (
                            context.resource_kind != contract.resource_kind
                            or context.resource_id != contract.resource_id
                            or context.inputs.get("adp_contract_digest") != contract.digest
                        )
                    )
                ):
                    raise OperationRefusedError("Release context differs from selected revision or target")
                result["observed_run"]["revision_evidence"] = {
                    "status": "verified",
                    "artifact_id": artifact_id,
                    "archive_sha256": digest,
                    "source_revision": context.source_revision,
                    "workflow_revision": context.workflow_revision,
                }
            else:
                result["observed_run"]["revision_evidence"] = {"status": "missing_report"}
            jobs = await provider.pages(provider_binding, f"/repos/{binding['repository']}/actions/runs/{run['id']}/jobs", "jobs", per_page=30)
            if len(jobs) > 64:
                raise OperationRefusedError("Release job history exceeds limit")
            result["observed_run"]["jobs"] = []
            for job in jobs:
                if (
                    not isinstance(job, dict)
                    or type(job.get("id")) is not int
                    or job["id"] <= 0
                    or not isinstance(job.get("name"), str)
                    or not 1 <= len(job["name"]) <= 200
                    or job.get("run_id") != run["id"]
                    or job.get("status") not in {"queued", "in_progress", "completed", "waiting", "pending"}
                    or job.get("conclusion") not in {None, "success", "failure", "cancelled", "timed_out", "neutral", "skipped", "action_required"}
                ):
                    raise OperationRefusedError("Release job response is invalid")
                result["observed_run"]["jobs"].append(
                    {
                        "job_id": job["id"],
                        "name": job["name"],
                        "status": job["status"],
                        "conclusion": job["conclusion"],
                        "url": f"https://github.com/{binding['repository']}/actions/runs/{run['id']}/job/{job['id']}",
                    }
                )
            if run["status"] == "completed" and run["conclusion"] in {"failure", "timed_out", "action_required", "startup_failure"}:
                diagnostics = {"status": "unavailable", "reason": "run_logs_unavailable"}
                try:
                    excerpt, truncated = await fetch_log_tail(
                        provider, provider_binding, run_id=run["id"], token=token, reauthorize=authorize, failure_focus=True
                    )
                    current = (await provider.request(provider_binding, "GET", f"/repos/{binding['repository']}/actions/runs/{run['id']}")).json()
                    if (
                        not isinstance(current, dict)
                        or not isinstance(current.get("repository"), dict)
                        or current["repository"].get("id") != int(binding["repository_id"])
                        or str(current.get("path", "")).split("@", 1)[0] != path
                        or any(
                            current.get(key) != run[key]
                            for key in ("id", "run_attempt", "head_sha", "status", "conclusion", "event", "display_title")
                        )
                    ):
                        diagnostics = {"status": "unavailable", "reason": "run_changed_during_inspection"}
                    else:
                        diagnostics = {"status": "observed", "excerpt": excerpt, "truncated": truncated}
                except (OperationRefusedError, CycleBlockedError, httpx.HTTPError, TimeoutError, ValueError):
                    await authorize()
                result["observed_run"]["diagnostics"] = diagnostics
                result["observed_run"]["repair_policy"] = {
                    "allowed": release["configuration"].get("allow_repair", False),
                    "max_attempts": release["configuration"].get("max_repair_attempts", 2),
                }
            result["observed_run"]["critical_suite_reports"] = [
                {"suite_id": ref["record_id"], "status": "missing_report"} for ref in release["configuration"]["critical_suites"]
            ]
            if (
                contract is not None
                and observed_context is not None
                and run["status"] == "completed"
                and run["conclusion"] == "success"
                and definition.delivery_evidence_transport == "github-artifact"
            ):
                evidence_name = f"{contract.evidence_artifact}-{run['run_attempt']}"
                artifacts = await provider.pages(provider_binding, f"/repos/{binding['repository']}/actions/runs/{run['id']}/artifacts", "artifacts")
                if any(row.get("name") == evidence_name for row in artifacts):
                    context, artifact_id, digest = observed_context
                    receipt = WorkflowRun(
                        run["id"],
                        run["run_attempt"],
                        run["status"],
                        run["conclusion"],
                        result["observed_run"]["url"],
                        context,
                        artifact_id,
                        digest,
                        "",
                        delivery_evidence_transport=definition.delivery_evidence_transport,
                    )
                    try:
                        evidence, evidence_digest, evidence_ref = await provider.release(
                            provider_binding, receipt, pipeline["component_id"], delivery_contract=contract
                        )
                    except (BadZipFile, ValidationError, ValueError):
                        raise OperationRefusedError("Release delivery report is invalid") from None
                    verification = "workflow_verified"
                    try:
                        verify_delivery_evidence(
                            evidence,
                            contract=contract,
                            context=context,
                            component=pipeline["component_id"],
                            digest=evidence_digest,
                            reference=evidence_ref,
                        )
                    except CycleBlockedError as error:
                        if error.reason not in {"delivery_checks_failed", "delivery_required_checks_missing"}:
                            raise
                        verification = "checks_failed" if error.reason == "delivery_checks_failed" else "missing_report"
                    checks = {item.id: item for item in evidence.checks}
                    reports = []
                    for ref in release["configuration"]["critical_suites"]:
                        check = checks.get(ref["record_id"])
                        report = {"suite_id": ref["record_id"], "status": "missing_report"}
                        if check is not None:
                            report.update(status="verified" if check.outcome == "passed" else check.outcome, evidence_ref=check.evidence_ref)
                        reports.append(report)
                    result["observed_run"]["critical_suite_reports"] = reports
                    if any(report["status"] in {"failed", "skipped"} for report in reports):
                        verification = "checks_failed"
                    elif any(report["status"] != "verified" for report in reports):
                        verification = "missing_report"
                    result["observed_run"]["delivery_evidence"] = {
                        "artifact_sha256": evidence_digest,
                        "evidence_ref": evidence_ref,
                        "actual_revision": evidence.actual_revision,
                        "account_id": evidence.account_id,
                        "region": evidence.region,
                        "produced_at": evidence.produced_at.isoformat(),
                        "target_resource_kind": evidence.resource_kind,
                        "target_resource_id": evidence.resource_id,
                        "status": verification,
                    }
    await authorize()
    return result


async def dispatch_github_release(*, db, tenant, release, repository, preflight, reauthorize, correlation, provider_client=None, on_effect=None):
    binding = repository["binding"]
    contract = DeliveryContract.model_validate(release["pipeline"]["release_contract"])
    source = contract.baseline_revision
    path = preflight.get("workflow_path")
    if (
        binding["provider"] != "github"
        or preflight.get("provider") != "github"
        or preflight.get("repository_id") != binding["repository_id"]
        or preflight.get("source_revision") != source
        or preflight.get("contract_digest") != contract.digest
        or preflight.get("dispatch_ref") != binding["base_branch"]
        or not isinstance(path, str)
        or not re.fullmatch(r"\.github/workflows/[A-Za-z0-9][A-Za-z0-9_.-]*\.ya?ml", path)
        or (not release["pipeline"]["workflow_id"].isdecimal() and path != ".github/workflows/" + release["pipeline"]["workflow_id"])
        or not isinstance(preflight.get("dispatch_revision"), str)
        or re.fullmatch(r"[a-f0-9]{40}", preflight["dispatch_revision"]) is None
        or not isinstance(preflight.get("workflow_blob"), str)
        or re.fullmatch(r"[a-f0-9]{40}", preflight["workflow_blob"]) is None
        or preflight.get("observed_run") is not None
    ):
        raise OperationRefusedError("Release dispatch differs from frozen preflight")
    await reauthorize()
    installation = await authorize_source_connection(db=db, tenant=tenant, binding=binding)
    token = await installation_token(
        org_id=tenant,
        installation_id=installation,
        repository=binding["repository"],
        permissions={"actions": "write", "contents": "read", "metadata": "read"},
    )
    dispatch_path = f"/repos/{binding['repository']}/actions/workflows/{quote(path.rsplit('/', 1)[1])}/dispatches"

    async def authorize():
        await reauthorize()
        if await authorize_source_connection(db=db, tenant=tenant, binding=binding) != installation:
            raise OperationRefusedError("Release connection changed")

    class ScopedDispatcher(ReleaseProvider):
        async def token(self, provider_binding, *, write=False):
            if not write:
                raise OperationRefusedError("Release dispatch cannot read outside preflight")
            await authorize()
            return token

        async def request(self, provider_binding, method, request_path, **kwargs):
            if method != "POST" or request_path != dispatch_path or kwargs.pop("token", None) != token:
                raise OperationRefusedError("Release dispatch is scoped to the selected workflow")
            await authorize()
            if on_effect is not None:
                on_effect()
            return await super().request(provider_binding, method, request_path, token=token, **kwargs)

    provider = ScopedDispatcher(client=provider_client)
    definition = WorkflowDefinition(
        contract.definition_revision,
        source,
        preflight["workflow_blob"],
        {**contract.inputs, **dict.fromkeys(TRANSPORT_INPUTS, "")},
        True,
        preflight["dispatch_ref"],
        preflight["dispatch_revision"],
    )
    inputs = contract.inputs
    workflow = WorkflowRef(path, contract.definition_revision, {key: frozenset({value}) for key, value in inputs.items()}, "adp_correlation")
    await provider.dispatch(
        SimpleNamespace(repo=binding["repository"], provider_repository_id=int(binding["repository_id"])),
        workflow=workflow,
        definition=definition,
        source_revision=source,
        inputs=inputs,
        correlation=correlation,
        reauthorize=authorize,
    )
