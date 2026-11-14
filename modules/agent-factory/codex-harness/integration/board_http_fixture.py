"""Offline HTTP delivery for the real SDK's workflow and validation refusal.

Artifact, journal, authorization, source, publication and completion requests use
the production FastAPI routes. Other lifecycle requests retain the integration
fixture's real service calls. The production worker's signing, exact HTTP status
checks, response decoding and credential renewal run for every request. Only
transport identity and external provider operations are fixtures; DynamoDB/S3
use Moto and the enrolled validator runs in a real isolated local container.
"""

from __future__ import annotations

import asyncio
import hashlib
import io
import json
import tarfile
from types import SimpleNamespace
from urllib.parse import urlparse

import requests
from botocore.credentials import Credentials
from fastapi import FastAPI
from fastapi.encoders import jsonable_encoder
from httpx import ASGITransport, AsyncClient
from urllib3.response import HTTPResponse


def install_board_http_transport(gateway, *, monkeypatch, reads, policy, events, workflow):
    from src.agentauth import (
        task_repository_publication,
        task_repository_source,
        task_runtime_routes,
        task_tool_routes,
    )
    from src.agentauth.github_provider import ArchiveSlice
    from src.agentauth.routes import require_agent_transport
    from src.agentauth.task_publication_service import TaskPublicationService
    from src.agentauth.task_repository_policy import repositories
    from src.agentauth.task_source_staging import TaskSourceStaging
    from src.agentauth.task_validation_evidence import TaskValidationEvidence
    from src.shared.database import get_db
    from src.tasks import http, internal_artifacts, routes

    store = reads.repository
    source_binding = repositories(policy)["application"]
    exchanges = []
    routed = {
        "artifact",
        "tool-operation",
        "tool-authorize",
        "repository-source",
        "repository-publication",
        "repository-completion",
    }

    async def authenticate(_):
        return gateway.identity()

    monkeypatch.setattr(task_runtime_routes, "authenticate_task_attempt", authenticate)
    monkeypatch.setattr(task_tool_routes, "authenticate_task_attempt", authenticate)
    monkeypatch.setattr(task_tool_routes, "authenticate_task_settlement", authenticate)
    monkeypatch.setattr(task_tool_routes, "get_task_agent_runtime", lambda: SimpleNamespace())
    monkeypatch.setattr(
        task_tool_routes, "task_runtime", lambda *args, **kwargs: SimpleNamespace(repository=store)
    )
    monkeypatch.setattr(internal_artifacts, "get_store", lambda: reads)
    monkeypatch.setattr(routes, "get_store", lambda: reads)
    monkeypatch.setenv(http.FLAG_WORKER, "true")
    monkeypatch.setattr(
        "adp_trigger.transport_identity.worker_credentials",
        lambda _: Credentials("fixture", "fixture", "fixture"),
    )

    async def fetch_source(*, db, tenant, frozen, reauthorize):
        assert db is None and tenant == gateway.identity().tenant
        assert frozen == {"alias": "application", "binding": source_binding}
        await reauthorize()
        source = io.BytesIO()
        with tarfile.open(fileobj=source, mode="w:gz") as archive:
            for path, content in (
                ("source.txt", b"Task SDK workspace fixture source"),
                ("test.sh", b'test "$(cat source.txt)" = expected\n'),
            ):
                entry = tarfile.TarInfo("provider-root/" + path)
                entry.size = len(content)
                archive.addfile(entry, io.BytesIO(content))
        content = source.getvalue()
        events.append("source-staged")
        return ArchiveSlice(
            commit_sha="b" * 40,
            total_bytes=len(content),
            digest=hashlib.sha256(content).hexdigest(),
            content=content,
        )

    async def authorize_connection(*, db, tenant, binding):
        assert db is None and tenant == gateway.identity().tenant
        assert binding == source_binding

    async def publish_change(*, db, **kwargs):
        assert db is None
        await kwargs["reauthorize"]()
        proposal = kwargs["manifest"]
        workflow["manifest"] = proposal
        events.append("publication-effect")
        task_id = gateway.identity().task_id
        return {
            "schema_version": "1.0",
            "task_id": task_id,
            "provider": "github",
            "repository_id": proposal["repository_id"],
            "source_revision": proposal["source_revision"],
            "local_head": proposal["local_head"],
            "tree": proposal["tree"],
            "provider_head": "e" * 40,
            "branch": "adp-task-" + task_id.removeprefix("tsk_"),
            "number": 7,
            "url": "https://github.com/" + proposal["repository"] + "/pull/7",
            "state": "open",
            "draft": False,
        }

    async def observe_change(*, db, **kwargs):
        assert db is None
        await kwargs["reauthorize"]()
        events.append("completion-observed")
        return dict(kwargs["receipt"])

    monkeypatch.setattr(task_repository_source, "fetch_task_source", fetch_source)
    monkeypatch.setattr(task_repository_source, "authorize_source_connection", authorize_connection)
    monkeypatch.setattr(task_repository_publication, "publish_task_change", publish_change)
    monkeypatch.setattr(task_repository_publication, "observe_task_change", observe_change)

    def publication():
        def authorize(identity, tool):
            return task_tool_routes.authorize_tool(
                store, SimpleNamespace(get=lambda **kwargs: policy), identity, tool
            )

        return TaskPublicationService(
            store,
            artifacts=reads,
            staging=TaskSourceStaging(store, s3=reads.s3, bucket=reads.bucket, authorize=authorize),
            validations=TaskValidationEvidence(store, artifacts=reads, authorize=authorize),
            authorize=authorize,
            publisher=None,
        )

    app = FastAPI()
    app.dependency_overrides[require_agent_transport] = lambda: None
    app.dependency_overrides[get_db] = lambda: None
    app.include_router(internal_artifacts.router)
    app.include_router(task_tool_routes.router)

    class Session:
        trust_env = True

        def __enter__(self):
            return self

        def __exit__(self, *_):
            pass

        def post(self, url, **kwargs):
            parsed = urlparse(url)
            assert (
                parsed.scheme == "https"
                and parsed.netloc == "fixture.execute-api.us-east-1.amazonaws.com"
            )
            assert self.trust_env is False and kwargs["allow_redirects"] is False
            assert kwargs["headers"]["Authorization"].startswith("AWS4-HMAC-SHA256 ")
            assert kwargs["headers"]["X-Adp-Workload-Token"] == "fixture-projected-workload"
            action = parsed.path.removeprefix("/internal/v1/agent/task/")
            if action in {"bootstrap", "settlement"}:
                # Both authenticate with workload proof: settlement must still
                # work after an attempt's run credential has expired or stopped.
                assert "X-Adp-Run-Credential" not in kwargs["headers"]
            else:
                assert kwargs["headers"]["X-Adp-Run-Credential"] == gateway._run_credential
            body = json.loads(kwargs["data"])
            try:
                if action in routed:

                    async def deliver():
                        async with AsyncClient(
                            transport=ASGITransport(app=app),
                            base_url="https://fixture.execute-api.us-east-1.amazonaws.com",
                        ) as client:
                            response = await client.post(
                                parsed.path, content=kwargs["data"], headers=kwargs["headers"]
                            )
                            if action == "repository-publication" and response.status_code == 200:
                                # A repeated transport delivery returns the same
                                # durable result and cannot publish a second PR.
                                duplicate = await client.post(
                                    parsed.path, content=kwargs["data"], headers=kwargs["headers"]
                                )
                                assert (
                                    duplicate.status_code == response.status_code
                                    and duplicate.json() == response.json()
                                )
                                workflow["publication"] = publication().read(gateway.identity())
                            return response.status_code, response.content

                    status, content = asyncio.run(deliver())
                else:
                    result = getattr(gateway, "gateway_" + action.replace("-", "_"))(body)
                    status, content = 200, json.dumps(jsonable_encoder(result)).encode()
                exchanges.append((action, body.get("operation"), status))
                wire = requests.Response()
                wire.status_code = status
                wire.raw = HTTPResponse(body=io.BytesIO(content), preload_content=False)
                return wire
            except Exception as error:
                events.append(f"fixture-gateway-error:{action}:{type(error).__name__}:{error}")
                raise

    monkeypatch.setattr("lib.task_run_client.requests.Session", Session)
    return exchanges
