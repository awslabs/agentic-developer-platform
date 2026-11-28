"""Offline HTTP delivery for the real SDK's workflow and validation refusal.

Artifact, journal, authorization, source, publication and completion requests use
the production FastAPI routes. Other lifecycle requests retain the integration
fixture's real service calls. The production worker's signing, exact HTTP status
checks, response decoding and credential renewal run for every request. Only
transport identity and external provider operations are fixtures; DynamoDB/S3
use Moto and the enrolled validator runs in a real isolated local container.
"""

from __future__ import annotations

import base64
import hashlib
import io
import json
import tarfile
from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from urllib.parse import urlparse

import requests
from botocore.credentials import Credentials
from fastapi import FastAPI
from fastapi.encoders import jsonable_encoder
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from urllib3.response import HTTPResponse


_OUTSIDE_REQUEST = object()


class RequestCredentialIdentity:
    """Authenticate the immutable wire token, including nonrouted fixture calls."""

    def __init__(self, gateway, runtime, pod):
        self.cached_identity = gateway.identity
        self.runtime = runtime
        self.pod = pod
        self.credential = ContextVar("board_http_request_credential", default=_OUTSIDE_REQUEST)

    @contextmanager
    def bind(self, credential):
        token = self.credential.set(credential)
        try:
            yield
        finally:
            self.credential.reset(token)

    def __call__(self, require_attempt=True):
        credential = self.credential.get()
        if credential is _OUTSIDE_REQUEST:
            return self.cached_identity(require_attempt)
        return self.runtime.authenticate(
            credential=credential, pod=self.pod, require_attempt=require_attempt
        )


def install_board_http_transport(
    gateway,
    *,
    monkeypatch,
    request,
    runtime,
    pod,
    reads,
    policy,
    events,
    workflow,
    admission_budget,
    asynchronous=True,
):
    from src.agentauth import (
        task_agent_runtime,
        task_background,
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
    from src.shared import database
    from src.tasks import command_routes, http, internal_artifacts, routes

    store = reads.repository
    source_binding = repositories(policy)["application"]
    exchanges = []
    request_identity = RequestCredentialIdentity(gateway, runtime, pod)
    monkeypatch.setattr(gateway, "identity", request_identity)
    routed = {
        "artifact",
        "tool-operation",
        "tool-authorize",
        "repository-source",
        "repository-publication",
        "repository-completion",
        "finalize",
    }

    # Transport identity remains a fixture, but the original run credential is
    # really signed by TaskRuntime and capture() checks its actual expiry. The
    # projected workload represents the bounded token accepted by TokenReview.
    claims = (
        base64.urlsafe_b64encode(
            json.dumps(
                {
                    "exp": int((datetime.now(UTC) + timedelta(hours=1)).timestamp()),
                    "sub": "fixture:" + pod.uid,
                }
            ).encode()
        )
        .decode()
        .rstrip("=")
    )
    workload_token = "fixture." + claims + ".signature"
    monkeypatch.setattr("lib.task_run_client.read_workload_token", lambda: workload_token)
    if not asynchronous:
        # Emulate the pre-negotiation worker: it signs no protocol header and
        # accepts only HTTP200 for these operations. Never rewrite signed wire
        # headers in the delivery fixture or make the production route lie.
        monkeypatch.setattr("lib.task_run_client._PENDING_OPERATIONS", frozenset())

    async def authenticate(incoming):
        assert incoming.headers["X-Adp-Workload-Token"] == workload_token
        return runtime.authenticate(
            credential=incoming.headers["X-Adp-Run-Credential"], pod=pod, require_attempt=True
        )

    async def authenticate_settlement(incoming):
        assert incoming.headers["X-Adp-Workload-Token"] == workload_token
        return runtime.authenticate_settlement(pod=pod)

    monkeypatch.setattr(task_runtime_routes, "authenticate_task_attempt", authenticate)
    monkeypatch.setattr(task_tool_routes, "authenticate_task_attempt", authenticate)
    monkeypatch.setattr(task_tool_routes, "authenticate_task_settlement", authenticate_settlement)

    def fixture_runtime():
        return SimpleNamespace(env=runtime.env)

    monkeypatch.setattr(task_agent_runtime, "get_task_agent_runtime", fixture_runtime)
    monkeypatch.setattr(task_tool_routes, "get_task_agent_runtime", fixture_runtime)
    monkeypatch.setattr(
        task_tool_routes, "task_runtime", lambda *args, **kwargs: SimpleNamespace(repository=store)
    )
    monkeypatch.setattr(internal_artifacts, "get_store", lambda: reads)
    monkeypatch.setattr(routes, "get_store", lambda: reads)
    monkeypatch.setattr(command_routes, "get_store", lambda: reads)

    async def settle_admission(repository, identity):
        from src.agentauth.task_budget_settlement import settle_task_admission

        assert repository is store
        assert await settle_task_admission(repository, identity, budget=admission_budget) is True

    monkeypatch.setattr(command_routes, "settle_admission_headroom", settle_admission)
    monkeypatch.setenv(http.FLAG_WORKER, "true")
    monkeypatch.setattr(
        "adp_trigger.transport_identity.worker_credentials",
        lambda _: Credentials("fixture", "fixture", "fixture"),
    )

    sessions = []

    class OwnedSession(AsyncSession):
        async def __aenter__(self):
            await super().__aenter__()
            self.info["fixture_open"] = True
            sessions.append(self)
            return self

        async def __aexit__(self, *args):
            try:
                return await super().__aexit__(*args)
            finally:
                self.info["fixture_open"] = False

    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    session_factory = async_sessionmaker(engine, class_=OwnedSession, expire_on_commit=False)
    monkeypatch.setattr(database, "get_session_factory", lambda: session_factory)

    async def request_session():
        async with session_factory() as session:
            session.info["fixture_request"] = True
            yield session

    async def require_provider_session(db):
        assert isinstance(db, OwnedSession) and db.info["fixture_open"]
        assert not db.info.get("fixture_request"), "provider borrowed the HTTP request's session"
        assert await db.scalar(text("SELECT 1")) == 1

    async def fetch_source(
        *, db, tenant, frozen, reauthorize, selected_commit=None, on_selected=None
    ):
        await require_provider_session(db)
        assert tenant == gateway.identity().tenant
        assert frozen == {"alias": "application", "binding": source_binding}
        assert selected_commit in (None, "b" * 40)
        await reauthorize()
        if on_selected is not None:
            await on_selected("b" * 40)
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
        assert isinstance(db, OwnedSession) and db.info["fixture_open"]
        assert tenant == gateway.identity().tenant
        assert binding == source_binding

    async def publish_change(*, db, **kwargs):
        await require_provider_session(db)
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
        await require_provider_session(db)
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

    @asynccontextmanager
    async def lifespan(app):
        try:
            yield
        finally:
            # Match the gateway's production cancellation/drain before closing
            # SQL resources. One event loop survives all requests and polls.
            try:
                await task_background.drain(app)
                assert not getattr(app.state, "task_provider_work", {})
                assert sessions and all(not session.info["fixture_open"] for session in sessions)
            finally:
                await engine.dispose()

    app = FastAPI(lifespan=lifespan)
    app.dependency_overrides[require_agent_transport] = lambda: None
    app.dependency_overrides[database.get_db] = request_session
    app.include_router(internal_artifacts.router)
    app.include_router(task_tool_routes.router)
    app.include_router(command_routes.router)
    transport = TestClient(app)
    transport.__enter__()
    request.addfinalizer(lambda: transport.__exit__(None, None, None))

    class Session:
        trust_env = True

        def __enter__(self):
            return self

        def __exit__(self, *_):
            pass

        def post(self, url, **kwargs):
            # A concurrent provider request can renew the client's cache after
            # control captured its header. The real routes authenticate that
            # signed header; nonrouted fixture services must do the same.
            with request_identity.bind(kwargs["headers"].get("X-Adp-Run-Credential")):
                return self._post(url, **kwargs)

        def _post(self, url, **kwargs):
            parsed = urlparse(url)
            assert (
                parsed.scheme == "https"
                and parsed.netloc == "fixture.execute-api.us-east-1.amazonaws.com"
            )
            assert self.trust_env is False and kwargs["allow_redirects"] is False
            assert kwargs["headers"]["Authorization"].startswith("AWS4-HMAC-SHA256 ")
            assert kwargs["headers"]["X-Adp-Workload-Token"] == workload_token
            action = parsed.path.removeprefix("/internal/v1/agent/task/")
            if action in {
                "repository-source",
                "repository-publication",
                "repository-completion",
                "finalize",
            }:
                protocol = kwargs["headers"].get(task_background.PROVIDER_PROTOCOL_HEADER)
                assert protocol == (task_background.PROVIDER_PROTOCOL if asynchronous else None)
                signed = (
                    kwargs["headers"]["Authorization"]
                    .split("SignedHeaders=", 1)[1]
                    .split(",", 1)[0]
                    .split(";")
                )
                assert (task_background.PROVIDER_PROTOCOL_HEADER.lower() in signed) is asynchronous
            if action in {"bootstrap", "settlement"}:
                # Both authenticate with workload proof: settlement must still
                # work after an attempt's run credential has expired or stopped.
                assert "X-Adp-Run-Credential" not in kwargs["headers"]
            else:
                assert kwargs["headers"].get("X-Adp-Run-Credential")
            body = json.loads(kwargs["data"])
            try:
                if action in routed:
                    if action == "finalize":
                        if gateway.finalize_body is None:
                            gateway.inspect_finalization_evidence(body)
                        else:
                            assert gateway.finalize_body == body, "finalization poll changed body"
                    response = transport.post(
                        parsed.path, content=kwargs["data"], headers=kwargs["headers"]
                    )
                    if action == "repository-publication" and response.status_code == 200:
                        # A repeated transport delivery returns the same
                        # durable result and cannot publish a second PR.
                        duplicate = transport.post(
                            parsed.path, content=kwargs["data"], headers=kwargs["headers"]
                        )
                        assert (
                            duplicate.status_code == response.status_code
                            and duplicate.json() == response.json()
                        )
                        workflow["publication"] = publication().read(gateway.identity())
                    status, content = response.status_code, response.content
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
