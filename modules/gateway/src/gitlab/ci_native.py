"""Recheck the signed job against GitLab before delivering Product authority."""

import asyncio
from urllib.parse import quote

import httpx

from src.agentauth.gitlab_execution import project_credential
from src.gitlab.ci_identity import refused
from src.gitlab.managed_source import response_json


def require(condition):
    if not condition:
        raise refused()


def verify_records(identity, project, job, pipeline, member):
    require(project.get("id") == identity.project_id and project.get("path_with_namespace") == identity.repository)
    require(project.get("namespace", {}).get("id") == identity.namespace_id and not project.get("archived"))
    require(job.get("id") == identity.job_id and job.get("status") == "running")
    require(job.get("pipeline", {}).get("id") == identity.pipeline_id)
    require(job.get("pipeline", {}).get("project_id") == identity.project_id)
    require(job.get("commit", {}).get("id") == identity.sha and job.get("ref") == identity.ref)
    require(job.get("user", {}).get("id") == identity.user_id)
    require(pipeline.get("id") == identity.pipeline_id and pipeline.get("project_id") == identity.project_id)
    require(pipeline.get("sha") == identity.sha and pipeline.get("ref") == identity.ref)
    require(pipeline.get("status") == "running" and pipeline.get("source") == identity.pipeline_source)
    require(member.get("id") == identity.user_id and type(member.get("access_level")) is int and member["access_level"] >= 30)
    require(member.get("state") == "active")


async def verify_job(binding, identity, *, protected=False):
    require((binding.instance, binding.project_id, binding.repo) == (identity.instance, identity.project_id, identity.repository))
    if protected:
        require_deployment_identity(identity)
    credential = await asyncio.to_thread(project_credential, {**binding.model_dump(), "issue": None})
    async with httpx.AsyncClient(timeout=10, trust_env=False, follow_redirects=False) as client:
        base = f"{binding.instance}/api/v4/projects/{binding.project_id}"

        async def read(path):
            data, _ = await response_json(client, "GET", base + path, headers={"PRIVATE-TOKEN": credential["token"]})
            require(isinstance(data, dict))
            return data

        project, job, pipeline, member = await asyncio.gather(
            read(""),
            read(f"/jobs/{identity.job_id}"),
            read(f"/pipelines/{identity.pipeline_id}"),
            read(f"/members/all/{identity.user_id}"),
        )
        verify_records(identity, project, job, pipeline, member)
        if protected:
            kind = "branches" if identity.ref_type == "branch" else "tags"
            ref = await read(f"/repository/{kind}/{quote(identity.ref, safe='')}")
            require(ref.get("name") == identity.ref and ref.get("protected") is True)


def require_deployment_identity(identity):
    require(identity.protected and identity.source_project_id == identity.project_id)
    # Merge request and external pipelines never receive deployment roles.
    require(identity.pipeline_source in {"push", "web", "api", "schedule", "trigger", "pipeline", "parent_pipeline"})
