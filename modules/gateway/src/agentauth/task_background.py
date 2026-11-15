"""Tracked, bounded Task provider work independent of a short HTTP request.

Only the original authenticated proof is retained, in process memory. Polls
renew worker liveness in TaskOps; they never extend this proof or its deadline.
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

from fastapi import HTTPException
from starlette.datastructures import Headers

from src.agentauth.adapter import CREDENTIAL_HEADER
from src.agentauth.workload import WORKLOAD_HEADER
from src.tasks.store import TaskStoreError

logger = logging.getLogger(__name__)
MAX_OPERATION_SECONDS = 600
MAX_BACKGROUND_OPERATIONS = 16
PROVIDER_PROTOCOL_HEADER = "X-Adp-Task-Provider-Protocol"
PROVIDER_PROTOCOL = "async-v1"


def provider_async_requested(request):
    protocol = request.headers.get(PROVIDER_PROTOCOL_HEADER)
    if protocol is None:
        return False
    if protocol != PROVIDER_PROTOCOL:
        raise HTTPException(400, "Unsupported Task provider protocol")
    return True


def require_capacity(app):
    if getattr(app.state, "shutting_down", False) or len(getattr(app.state, "task_provider_work", {})) >= MAX_BACKGROUND_OPERATIONS:
        raise TaskStoreError("Task provider work is draining or at capacity")


def launch(app, key, work):
    require_capacity(app)
    registry = getattr(app.state, "task_provider_work", None)
    if registry is None:
        registry = app.state.task_provider_work = {}
    if key in registry:
        raise TaskStoreError("Task provider work is already active")
    task = asyncio.create_task(work(), name="task-provider:" + key)
    registry[key] = task

    def observed(done):
        if registry.get(key) is done:
            del registry[key]
        if not done.cancelled():
            error = done.exception()
            if error is not None:
                # Never log provider URLs, proofs or exception text.
                logger.warning("Task provider operation stopped", extra={"operation_key": key, "exception_type": type(error).__name__})

    task.add_done_callback(observed)


async def drain(app):
    app.state.shutting_down = True
    tasks = list(getattr(app.state, "task_provider_work", {}).values())
    for task in tasks:
        task.cancel()
    # Provider HTTP clients are async and close in their owned context. Await
    # cancellation/fenced settlement before shared clients/database are closed.
    if tasks:
        _, pending = await asyncio.wait(tasks, timeout=15)
        if pending:
            logger.warning("Task provider work exceeded shutdown drain", extra={"pending_operations": len(pending)})


class RequestProof:
    def __init__(self, headers, identity, deadline_at, app=None):
        self.request = SimpleNamespace(headers=headers)
        self.identity, self.deadline_at = identity, deadline_at
        self.app = app

    @classmethod
    def capture(cls, request, identity, task_deadline):
        from src.agentauth.run_credential import CredentialError, verify_credential
        from src.agentauth.task_agent_runtime import get_task_agent_runtime

        now = datetime.now(UTC)
        try:
            headers = Headers({key: request.headers.get(key, "") for key in (CREDENTIAL_HEADER, WORKLOAD_HEADER)})
            claims = verify_credential(headers[CREDENTIAL_HEADER], now=now, env=get_task_agent_runtime().env)
            # TokenReview already authenticated this exact token. Decoding its
            # expiry can only shorten the bounded lifetime, never grant access.
            segment = headers[WORKLOAD_HEADER].split(".")[1]
            workload = json.loads(base64.urlsafe_b64decode(segment + "=" * (-len(segment) % 4)))
            if type(workload.get("exp")) is not int:
                raise ValueError
            deadline = min(
                now + timedelta(seconds=MAX_OPERATION_SECONDS),
                claims.expires_at,
                datetime.fromtimestamp(workload["exp"], UTC),
                datetime.fromisoformat(task_deadline.replace("Z", "+00:00")),
            )
            if deadline <= now:
                raise ValueError
        except (CredentialError, ValueError, TypeError, KeyError, IndexError, OverflowError):
            raise HTTPException(403, "Task provider proof unavailable") from None
        return cls(headers, identity, deadline, request.app)

    async def reauthorize(self):
        from src.agentauth.task_runtime_routes import authenticate_task_attempt

        if (
            self.app is not None
            and getattr(self.app.state, "shutting_down", False)
            or datetime.now(UTC) >= self.deadline_at
            or await authenticate_task_attempt(self.request) != self.identity
        ):
            raise HTTPException(403, "Task provider proof expired or changed")
