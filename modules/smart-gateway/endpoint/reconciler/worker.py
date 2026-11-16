"""Reconcile admitted Smart Endpoint operations with the von Deployment."""

import asyncio
import logging
import os
import socket
import time
from datetime import UTC, datetime

from sqlalchemy import select, update

from src.shared.database import get_session_factory
from src.shared.models.smart_endpoint import SmartEndpointEvent, SmartEndpointOperation

from .fencing import claim, finish, maintained_lease

logger = logging.getLogger(__name__)


SCALE_CONFLICT_RETRIES = 3


def is_conflict(error):
    """A Kubernetes optimistic-concurrency refusal (HTTP 409), from the client or a test double."""
    status = getattr(error, "status", None)
    return status == 409 or (isinstance(error, RuntimeError) and str(error).startswith("409"))


async def scale_and_wait(client, replicas, progress, *, timeout=900, poll_interval=10):
    deadline = time.monotonic() + timeout

    async def request(method, *args):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("von readiness timed out")
        result = await asyncio.to_thread(method, "von", "smart-gateway", *args,
                                         _request_timeout=(min(5, remaining), min(30, remaining)))
        if time.monotonic() >= deadline:
            raise TimeoutError("von readiness timed out")
        return result

    async with asyncio.timeout(timeout):
        deployment = await request(client.read_namespaced_deployment)
        resource_version = deployment.metadata.resource_version
        if not resource_version:
            raise RuntimeError("von resource version is missing")
        fence = await progress("scaling")
        deployment = await request(client.patch_namespaced_deployment,
                                   {"metadata": {"resourceVersion": resource_version,
                                                 "annotations": {"smart-endpoint.adp/claim": fence}}})
        resource_version = deployment.metadata.resource_version
        await progress("scaling")
        # The Deployment controller may write status right after the claim patch,
        # moving the resourceVersion under us (observed on EKS Auto Mode: every
        # scale patch answered 409 and the operation exhausted its recovery).
        # The claim annotation is the fence that matters: re-read, confirm the
        # claim is still ours, and retry the scale with the fresh resourceVersion.
        for attempt in range(SCALE_CONFLICT_RETRIES + 1):
            try:
                await request(client.patch_namespaced_deployment_scale,
                              {"metadata": {"resourceVersion": resource_version}, "spec": {"replicas": replicas}})
                break
            except Exception as error:  # only a 409 conflict is retried below; anything else propagates
                if not is_conflict(error) or attempt == SCALE_CONFLICT_RETRIES:
                    raise
                deployment = await request(client.read_namespaced_deployment)
                annotations = getattr(deployment.metadata, "annotations", None) or {}
                if annotations.get("smart-endpoint.adp/claim") != fence:
                    raise RuntimeError("Smart Endpoint claim was taken over during scaling") from error
                resource_version = deployment.metadata.resource_version
                await progress("scaling")
        while True:
            deployment = await request(client.read_namespaced_deployment)
            ready = deployment.status.ready_replicas or 0
            await progress(f"ready {ready}/{replicas}")
            if deployment.spec.replicas == replicas and ready == replicas:
                return
            await asyncio.sleep(min(poll_interval, max(0, deadline - time.monotonic())))


async def scan_once(session_factory, client, worker_id):
    async with session_factory() as db:
        operation_id = await db.scalar(
            select(SmartEndpointOperation.id)
            .where(SmartEndpointOperation.status.in_(("pending", "unknown")))
            .order_by(SmartEndpointOperation.created_at, SmartEndpointOperation.id)
            .limit(1)
        )
    if operation_id is None:
        return False
    async with session_factory() as db:
        exhausted = await db.scalar(
            update(SmartEndpointOperation)
            .where(SmartEndpointOperation.id == operation_id,
                   SmartEndpointOperation.status.in_(("pending", "unknown")),
                   SmartEndpointOperation.retries >= 3,
                   SmartEndpointOperation.lease_expires_at <= datetime.now(UTC))
            .values(status="failed", progress="recovery_exhausted", completed_at=datetime.now(UTC),
                    lease_owner=None, lease_expires_at=None)
            .returning(SmartEndpointOperation.id)
        )
        if exhausted is not None:
            db.add(SmartEndpointEvent(operation_id=operation_id, event_type="recovery_exhausted"))
        await db.commit()
    if exhausted is not None:
        return True
    generation = await claim(session_factory, operation_id, worker_id)
    if generation is None:
        return False

    async def owned(db):
        operation = await db.scalar(
            select(SmartEndpointOperation)
            .where(SmartEndpointOperation.id == operation_id,
                   SmartEndpointOperation.lease_owner == worker_id,
                   SmartEndpointOperation.retries == generation,
                   SmartEndpointOperation.lease_expires_at > datetime.now(UTC),
                   SmartEndpointOperation.status.in_(("pending", "unknown")))
            .with_for_update()
        )
        return operation

    async with maintained_lease(session_factory, operation_id, worker_id, generation) as leased:
        async with session_factory() as db:
            operation = await owned(db)
            if operation is None:
                return False
            action = operation.action
        replicas = 1 if action == "enable" else 0

        async def progress(value):
            async with session_factory() as db:
                updated = await db.scalar(
                    update(SmartEndpointOperation)
                    .where(SmartEndpointOperation.id == operation_id,
                           SmartEndpointOperation.lease_owner == worker_id,
                           SmartEndpointOperation.retries == generation,
                           SmartEndpointOperation.lease_expires_at > datetime.now(UTC),
                           SmartEndpointOperation.status.in_(("pending", "unknown")))
                    .values(progress=value)
                    .returning(SmartEndpointOperation.id)
                )
                await db.commit()
                if updated is None:
                    raise RuntimeError("Smart Endpoint lease lost")
                return f"{operation_id}:{generation}"

        try:
            await progress("scaling")
            await leased(scale_and_wait(client, replicas, progress))
        except Exception as error:
            async with session_factory() as db:
                operation = await owned(db)
                if operation is not None:
                    finish(operation, error)
                    if generation >= 3:
                        operation.status = "failed"
                        operation.progress = "recovery_exhausted"
                        operation.completed_at = datetime.now(UTC)
                        db.add(SmartEndpointEvent(operation_id=operation_id, event_type="recovery_exhausted"))
                    await db.commit()
            logger.exception("Smart Endpoint operation %s failed", operation_id)
            return True
        async with session_factory() as db:
            operation = await owned(db)
            if operation is None:
                return False
            operation.progress = "ready"
            operation.status = "succeeded"
            operation.completed_at = datetime.now(UTC)
            db.add(SmartEndpointEvent(operation_id=operation.id, event_type="scaled_up" if replicas else "scaled_down"))
            finish(operation)
            await db.commit()
    return True


async def serve(session_factory, client_factory, *, interval=10):
    worker_id = f"{socket.gethostname()}:{os.getpid()}"
    refreshed_at = None
    client = None
    while True:
        try:
            if refreshed_at is None or time.monotonic() - refreshed_at >= 2400:
                client = client_factory()
                refreshed_at = time.monotonic()
            await scan_once(session_factory, client, worker_id)
        except Exception:
            logger.exception("Smart Endpoint reconciliation tick failed")
        await asyncio.sleep(interval)


def main():
    from kubernetes import client, config

    logging.basicConfig(level=logging.INFO)

    def client_factory():
        config.load_incluster_config()
        return client.AppsV1Api()

    asyncio.run(serve(get_session_factory(), client_factory))


if __name__ == "__main__":
    main()
