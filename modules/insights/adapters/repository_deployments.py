"""Project scoped provider deployments without asserting target verification."""

import base64
import hashlib
import json
import re
from datetime import datetime

from .source import reference


def repository_documents(deployment, status, *, provider, source_native_id, tenant_id, project_id,
                         product_id, source_connection_id, policy_revision, observed_at, source_repository_url=None, native_commit=None):
    if provider not in ("github", "gitlab") or not isinstance(deployment, dict) or not isinstance(source_native_id, str):
        raise ValueError("invalid repository deployment source")
    deployment_id = deployment.get("id")
    if type(deployment_id) is not int or deployment_id < 1:
        raise ValueError("invalid native deployment identity")
    if provider == "github":
        if (not re.fullmatch(r"[1-9][0-9]{0,19}", source_native_id)
                or not isinstance(source_repository_url, str)
                or not re.fullmatch(r"https://api\.github\.com/repos/[A-Za-z0-9-]{1,39}/[A-Za-z0-9_.-]{1,100}", source_repository_url)
                or deployment.get("repository_url") != source_repository_url
                or deployment.get("url") != source_repository_url + "/deployments/" + str(deployment_id)):
            raise ValueError("foreign repository deployment")
        if status is not None and (not isinstance(status, dict) or type(status.get("id")) is not int
                                   or status["id"] < 1 or status.get("deployment_url") != deployment.get("url")):
            raise ValueError("foreign deployment status")
        native_status_id = str(status["id"]) if status else None
        native_job_id = None
        source_status = status.get("state") if status else None
        source_time = status.get("created_at") if status else None
    else:
        if (not re.fullmatch(r"[1-9][0-9]{0,19}", source_native_id)
                or source_repository_url is not None
                or "project_id" in deployment and deployment["project_id"] != int(source_native_id)
                or status is not None and (not isinstance(status, dict) or type(status.get("id")) is not int
                                           or status["id"] != deployment_id
                                           or "project_id" in status and status["project_id"] != int(source_native_id))):
            raise ValueError("foreign project deployment")
        detail = status if status is not None else deployment
        job = detail.get("deployable") or {}
        if not isinstance(job, dict) or job and (type(job.get("id")) is not int or job["id"] < 1):
            raise ValueError("invalid native deployment job")
        native_status_id = None
        native_job_id = str(job["id"]) if job else None
        source_status = detail.get("status")
        source_time = detail.get("updated_at") or detail.get("finished_at") or detail.get("created_at")
    if status is not None and (not isinstance(source_status, str) or not source_status):
        raise ValueError("native deployment status missing")
    if source_time is not None and (not isinstance(source_time, str) or not source_time.endswith("Z")):
        raise ValueError("invalid native deployment observation time")
    native = {"provider": provider, "source_native_id": source_native_id,
              "source_repository_url": source_repository_url, "deployment": deployment, "status": status}
    if native_commit is not None:
        native["commit"] = native_commit
    commit_record = deployment_commit_record(native, tenant_id=tenant_id, project_id=project_id,
                                             source_connection_id=source_connection_id)
    raw = json.dumps(native, sort_keys=True, separators=(",", ":")).encode()
    revision = hashlib.sha256(raw).hexdigest()
    payload = {"status": source_status, "observed_at": source_time, "artifact_digest": None} if source_status and source_time else None
    digest = hashlib.sha256(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()).hexdigest() if payload else None
    environment = deployment.get("environment")
    if isinstance(environment, dict):
        environment = environment.get("name")
    if environment is not None and (not isinstance(environment, str) or not environment):
        raise ValueError("invalid native deployment environment")
    commit = deployment.get("sha")
    if not isinstance(commit, str) or not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", commit):
        commit = None
    return [{
        "schema_version": "deployment-evidence-v1", "kind": "deployment",
        "tenant_id": tenant_id, "project_id": project_id, "product_id": product_id,
        "source_connection_id": source_connection_id, "policy_revision": policy_revision,
        "source_revision": revision, "produced_at": observed_at,
        "source_native_id": source_native_id, "source_repository_url": source_repository_url,
        "deployment_id": str(deployment_id),
        "attempt_id": (native_status_id or native_job_id or str(deployment_id)) + ":" + revision[:16],
        "native_status_id": native_status_id, "native_job_id": native_job_id,
        "service": None, "environment": environment, "classification": None,
        "started_at": deployment.get("created_at"), "finished_at": deployment.get("finished_at"),
        "source_commit": commit, "actual_revision": None,
        "native_item_b64": base64.b64encode(raw).decode(), "native_sha256": revision, "native_kind": provider,
        "receipt": {"version_id": revision, "sha256": digest, "observer": provider, "payload": payload} if payload else None,
        **({"commit_ref": reference(commit_record)} if commit_record else {}),
    }]


def deployment_commit_record(native, *, tenant_id, project_id, source_connection_id):
    """Project the deployed revision's commit; do not infer all intervening changes."""
    provider, deployment, status = native["provider"], native["deployment"], native["status"]
    commit = native.get("commit") if provider == "github" else ((status or deployment).get("deployable") or {}).get("commit")
    if commit is None:
        return None
    if not isinstance(commit, dict):
        raise ValueError("invalid native commit")
    sha = deployment.get("sha") or (status or {}).get("sha")
    if not isinstance(sha, str) or not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", sha):
        raise ValueError("deployment commit identity missing")
    if provider == "github":
        if commit.get("sha") != sha or commit.get("url") != native["source_repository_url"] + "/commits/" + sha:
            raise ValueError("foreign deployment commit")
        at = (commit.get("commit") or {}).get("committer", {}).get("date")
    elif provider == "gitlab":
        if commit.get("id") != sha:
            raise ValueError("foreign deployment commit")
        at = commit.get("committed_date")
    else:
        raise ValueError("invalid commit provider")
    if not isinstance(at, str) or datetime.fromisoformat(at.replace("Z", "+00:00")).tzinfo is None:
        raise ValueError("native commit timestamp missing")
    revision = hashlib.sha256(json.dumps(commit, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    return {"tenant_id": tenant_id, "project_id": project_id, "source_connection_id": source_connection_id,
            "source_system": provider, "source_scope": native["source_native_id"], "record_type": "commit",
            "record_id": sha, "record_revision": revision, "committed_at": at}
