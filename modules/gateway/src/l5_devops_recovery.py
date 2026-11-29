"""Read deployment/recovery jobs for the merged commit and its selected alarm.

The configured recovery job must exercise the original failing workload. The
controller starts no pipeline, sends no traffic and never resets an alarm. A
green PR pipeline or missing telemetry cannot qualify recovery.
"""

import base64
import re
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from hashlib import sha256
from urllib.parse import quote

import httpx

from src.agentauth.github_operation_service import installation_token
from src.agentauth.task_gitlab_connection import merge_client
from src.agentauth.task_repository_source import authorize_source_connection
from src.l5_backend_devops import DevopsService
from src.l5_devops_alarms import read_alarms


@asynccontextmanager
async def github_reader(backend, binding, authorize):
    await authorize()
    installation = await authorize_source_connection(db=backend.db, tenant=backend.actor.org_id, binding=binding)
    token = await installation_token(
        org_id=backend.actor.org_id,
        installation_id=installation,
        repository=binding["repository"],
        permissions={"actions": "read", "contents": "read", "metadata": "read"},
    )
    async with httpx.AsyncClient(
        base_url="https://api.github.com",
        timeout=15,
        follow_redirects=False,
        trust_env=False,
        headers={"Authorization": "Bearer " + token, "Accept": "application/vnd.github+json"},
    ) as client:

        async def read(path, **params):
            await authorize()
            response = await client.get("/repos/" + binding["repository"] + path, params=params)
            response.raise_for_status()
            if len(response.content) > 1048576:
                raise ValueError("deployment evidence exceeds bound")
            return response.json()

        yield read


def protected_files(binding, selected):
    recovery = selected.get("recovery") or {}
    files = recovery.get("protected_files") or {}
    workflow = recovery.get("github_workflow")
    required = ".gitlab-ci.yml" if binding["provider"] == "gitlab" else ".github/workflows/" + str(workflow)
    if not 1 <= len(files) <= 32 or required not in files:
        raise ValueError("deployment workflow must be pinned with its recovery scripts")
    for path, digest in files.items():
        if (
            not re.fullmatch(r"[A-Za-z0-9_.\-/]{1,512}", path)
            or any(part in {"", ".", "..", ".git"} for part in path.split("/"))
            or not re.fullmatch(r"[a-f0-9]{64}", digest)
        ):
            raise ValueError("invalid protected deployment file")
    return files


def verify_file(value, path, digest, *, github):
    if (
        not isinstance(value, dict)
        or value.get("encoding") != "base64"
        or value.get("path" if github else "file_path") != path
        or (github and (value.get("type") != "file" or value.get("submodule_git_url") or value.get("target")))
    ):
        raise ValueError("deployment file identity changed")
    content = base64.b64decode("".join(value["content"].splitlines()), validate=True)
    if len(content) > 524288 or sha256(content).hexdigest() != digest:
        raise ValueError("protected deployment or recovery file changed")


async def verify_protected(backend, binding, selected, commit, authorize):
    """The repair cannot rewrite the workflow or owner-enrolled recovery test."""
    files = protected_files(binding, selected)
    if binding["provider"] == "gitlab":
        async with merge_client(db=backend.db, tenant=backend.actor.org_id, binding=binding, actor=backend.actor, reauthorize=authorize) as api:
            for path, digest in files.items():
                value = await api.get("/repository/files/" + quote(path, safe=""), params={"ref": commit})
                verify_file(value, path, digest, github=False)
    else:
        async with github_reader(backend, binding, authorize) as read:
            for path, digest in files.items():
                value = await read("/contents/" + quote(path, safe="/"), ref=commit)
                verify_file(value, path, digest, github=True)


def pipeline_identity(detail, binding, commit, *, github=False):
    if (
        detail.get("head_sha" if github else "sha") != commit
        or detail.get("head_branch" if github else "ref") != binding["base_branch"]
        or detail.get("event" if github else "source") != "push"
    ):
        raise ValueError("deployment pipeline identity changed")


def check_jobs(jobs, required, *, github=False):
    if not jobs or len(jobs) > 100:
        return "blocked"
    selected = []
    for name in required:
        matches = [job for job in jobs if job.get("name") == name]
        if len(matches) != 1:
            return "blocked"
        selected.append(matches[0])
    if github:
        if any(job.get("status") != "completed" for job in selected):
            return "pending"
        return "passed" if all(job.get("conclusion") == "success" for job in selected) else "blocked"
    if any(job.get("status") in {"created", "pending", "running", "waiting_for_resource", "preparing", "scheduled"} for job in selected):
        return "pending"
    return "passed" if all(job.get("status") == "success" and job.get("allow_failure") is False for job in selected) else "blocked"


async def pipeline(backend, binding, selected, commit, authorize):
    required = selected["recovery"]["pipeline_jobs"]
    if binding["provider"] == "gitlab":
        async with merge_client(db=backend.db, tenant=backend.actor.org_id, binding=binding, actor=backend.actor, reauthorize=authorize) as api:
            rows = await api.get("/pipelines", params={"sha": commit, "ref": binding["base_branch"], "source": "push", "per_page": 20})
            matching = [row for row in rows if row.get("sha") == commit and row.get("ref") == binding["base_branch"] and row.get("source") == "push"]
            if not matching:
                return {"state": "pending", "commit": commit, "reason_code": "deployment_pipeline_pending"}
            current = max(matching, key=lambda row: row["id"])
            detail = await api.get(f"/pipelines/{current['id']}")
            pipeline_identity(detail, binding, commit)
            if detail.get("id") != current["id"]:
                raise ValueError("deployment pipeline identity changed")
            jobs = await api.pages(f"/pipelines/{current['id']}/jobs", params={"include_retried": "false"})
            if any(job.get("pipeline", {}).get("id") != current["id"] or job.get("commit", {}).get("id") != commit for job in jobs):
                raise ValueError("deployment jobs belong to another pipeline or commit")
            final = await api.get(f"/pipelines/{current['id']}")
            pipeline_identity(final, binding, commit)
            if any(final.get(key) != detail.get(key) for key in ("id", "status", "updated_at", "finished_at")):
                return {"state": "pending", "commit": commit, "reason_code": "deployment_pipeline_changed"}
            final_jobs = await api.pages(f"/pipelines/{current['id']}/jobs", params={"include_retried": "false"})
            if final_jobs != jobs:
                return {"state": "pending", "commit": commit, "reason_code": "deployment_pipeline_changed"}
            state = check_jobs(jobs, required)
            if state == "passed" and detail.get("status") != "success":
                state = "pending" if detail.get("status") in {"running", "pending", "created"} else "blocked"
            return {
                "state": state,
                "commit": commit,
                "pipeline_id": str(current["id"]),
                "url": detail.get("web_url"),
                "jobs": [{"id": str(job["id"]), "name": job["name"], "status": job["status"]} for job in jobs if job.get("name") in required],
            }
    async with github_reader(backend, binding, authorize) as read:
        workflow = selected["recovery"].get("github_workflow")
        if not workflow:
            return {"state": "blocked", "reason_code": "deployment_workflow_not_selected"}
        rows = await read(
            "/actions/workflows/" + quote(workflow, safe="") + "/runs", head_sha=commit, branch=binding["base_branch"], event="push", per_page=20
        )
        matching = [
            row
            for row in rows["workflow_runs"]
            if row.get("head_sha") == commit and row.get("head_branch") == binding["base_branch"] and row.get("event") == "push"
        ]
        if not matching:
            return {"state": "pending", "commit": commit, "reason_code": "deployment_pipeline_pending"}
        current = max(matching, key=lambda row: row["id"])
        current = await read(f"/actions/runs/{current['id']}")
        pipeline_identity(current, binding, commit, github=True)
        attempt = current["run_attempt"]
        jobs = await read(f"/actions/runs/{current['id']}/attempts/{attempt}/jobs", per_page=100)
        if jobs.get("total_count") != len(jobs["jobs"]):
            raise ValueError("deployment job evidence incomplete")
        if any(job.get("run_id") != current["id"] or job.get("run_attempt") != attempt or job.get("head_sha") != commit for job in jobs["jobs"]):
            raise ValueError("deployment jobs belong to another run attempt or commit")
        final = await read(f"/actions/runs/{current['id']}")
        pipeline_identity(final, binding, commit, github=True)
        if any(final.get(key) != current.get(key) for key in ("id", "run_attempt", "status", "conclusion", "updated_at", "workflow_id")):
            return {"state": "pending", "commit": commit, "reason_code": "deployment_pipeline_changed"}
        state = check_jobs(jobs["jobs"], required, github=True)
        if state == "passed" and (current.get("status") != "completed" or current.get("conclusion") != "success"):
            state = "pending" if current.get("status") != "completed" else "blocked"
        return {
            "state": state,
            "commit": commit,
            "pipeline_id": str(current["id"]),
            "url": current["html_url"],
            "jobs": [
                {"id": str(job["id"]), "name": job["name"], "status": job.get("conclusion")} for job in jobs["jobs"] if job.get("name") in required
            ],
        }


async def observe_recovery(backend, run, selected, saved, authorize):
    await authorize()
    if not selected.get("recovery"):
        return {"state": "blocked", "reason_code": "deployment_recovery_not_configured"}
    await verify_protected(backend, saved["repository"]["binding"], selected, saved["merge"]["merge_commit"], authorize)
    deployment = await pipeline(backend, saved["repository"]["binding"], selected, saved["merge"]["merge_commit"], authorize)
    if deployment["state"] != "passed":
        return {"state": "blocked" if deployment["state"] == "blocked" else "pending", "deployment": deployment}
    service = DevopsService(backend)
    configuration, version = await service.current(run.product_id, run.project_id)
    binding = await service.binding(configuration, version, run.binding_id)
    recovery = selected["recovery"]
    target = recovery["resource_ref"]
    if target not in run.input["devops_input"]["resource_refs"]:
        raise ValueError("recovery workload differs from incident")
    sources = [
        source
        for source in version.settings["devops"].get("incident_sources", [])
        if source.get("kind") == "cloudwatch_alarm" and source.get("alarm_arn") == recovery["alarm_arn"]
    ]
    if len(sources) != 1 or sources[0].get("source_ref") != run.admission.get("event_source_ref"):
        raise ValueError("recovery alarm differs from admitted incident")
    alarms = await read_alarms(service, binding, target["record_id"], names=[recovery["alarm_arn"].split(":alarm:", 1)[1]])
    if len(alarms) != 1 or alarms[0]["alarm_arn"] != recovery["alarm_arn"] or alarms[0]["alarm_revision"] != sources[0]["alarm_revision"]:
        raise ValueError("recovery alarm definition changed")
    await authorize()
    return {
        "state": "verified" if alarms[0]["state"] == "OK" else "pending",
        "deployment": deployment,
        "alarm": {key: alarms[0][key] for key in ("alarm_arn", "alarm_revision", "state")},
        "observed_at": datetime.now(UTC).isoformat(),
    }
