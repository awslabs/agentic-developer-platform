"""Owner admission and separately verified, role-free helper checkpoint routes."""

import os
from functools import lru_cache
from typing import Annotated

import boto3
from botocore.exceptions import BotoCoreError, ClientError
from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.exc import SQLAlchemyError
from starlette.concurrency import run_in_threadpool
from starlette.responses import JSONResponse

from src.crew.checkpoint_identity import (
    CheckpointHelperVerifier,
    CheckpointIdentityRefusedError,
    CheckpointIdentityUnavailableError,
    RestoreHelperVerifier,
)
from src.crew.checkpoint_objects import InvalidCheckpointObjectsError, VersionedCheckpointObjects
from src.crew.checkpoint_store import CheckpointConflictError, CheckpointMissingError, CrewCheckpointStore
from src.crew.proxy import current_crew_owner
from src.crew.targets import CrewLeaseFencedError, CrewOwner
from src.shared.database import get_session_factory

router = APIRouter(tags=["crew-checkpoints"])
NO_CACHE = {"Cache-Control": "no-store"}


def enabled():
    if os.environ.get("ADP_CREW_CHECKPOINTS_ENABLED") != "true":
        raise HTTPException(503, detail={"error": "crew_checkpoints_disabled"}, headers=NO_CACHE)


def get_store():
    retention = os.environ.get("ADP_CREW_CHECKPOINT_RETENTION_SECONDS")
    try:
        return CrewCheckpointStore(get_session_factory(), retention_seconds=int(retention) if retention is not None else None)
    except (ValueError, OverflowError):
        raise HTTPException(503, detail={"error": "checkpoint_retention_unavailable"}, headers=NO_CACHE) from None


def get_objects():
    bucket = os.environ.get("ADP_CREW_CHECKPOINT_BUCKET", "")
    if not bucket:
        raise HTTPException(503, detail={"error": "checkpoint_storage_unavailable"}, headers=NO_CACHE)
    try:
        return VersionedCheckpointObjects(boto3.client("s3"), bucket)
    except InvalidCheckpointObjectsError:
        raise HTTPException(503, detail={"error": "checkpoint_storage_unavailable"}, headers=NO_CACHE) from None


@lru_cache(maxsize=1)
def get_verifier():
    try:
        return CheckpointHelperVerifier.in_cluster()
    except CheckpointIdentityRefusedError:
        raise HTTPException(503, detail={"error": "checkpoint_identity_unavailable"}, headers=NO_CACHE) from None


@lru_cache(maxsize=1)
def get_restore_verifier():
    try:
        return RestoreHelperVerifier.in_cluster()
    except CheckpointIdentityRefusedError:
        raise HTTPException(503, detail={"error": "checkpoint_identity_unavailable"}, headers=NO_CACHE) from None


async def restore_identity(request: Request, verifier=Depends(get_restore_verifier)):
    return await _verify_helper(request, verifier)


async def helper_identity(request: Request, verifier=Depends(get_verifier)):
    return await _verify_helper(request, verifier)


async def _verify_helper(request, verifier):
    scheme, _, token = request.headers.get("Authorization", "").partition(" ")
    if scheme.lower() != "bearer" or not token or len(token) > 8192:
        raise HTTPException(401, detail={"error": "helper_identity_invalid"}, headers=NO_CACHE)
    try:
        return await run_in_threadpool(verifier.verify, token)
    except CheckpointIdentityRefusedError:
        raise HTTPException(404, detail={"error": "checkpoint_unavailable"}, headers=NO_CACHE) from None
    except CheckpointIdentityUnavailableError:
        raise HTTPException(503, detail={"error": "checkpoint_identity_unavailable"}, headers=NO_CACHE) from None


class Admission(BaseModel):
    model_config = ConfigDict(extra="forbid")
    idempotency_key: str = Field(min_length=1, max_length=128)
    expected_predecessor_id: str | None = Field(default=None, max_length=36)


class UploadGrant(BaseModel):
    model_config = ConfigDict(extra="forbid")
    owner_key: str = Field(pattern=r"^[a-f0-9]{52}$")
    archive_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    manifest_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    archive_size: int = Field(strict=True, gt=0)
    manifest_size: int = Field(strict=True, gt=0)
    crew_version: str = Field(pattern=r"^0\.8\.0$")


class ObjectReceipt(BaseModel):
    model_config = ConfigDict(extra="forbid")
    bucket: str = Field(min_length=3, max_length=255)
    key: str = Field(min_length=1, max_length=1024)
    version_id: str = Field(min_length=1, max_length=255)
    sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    size: int = Field(strict=True, gt=0)


class Completion(BaseModel):
    model_config = ConfigDict(extra="forbid")
    owner_key: str = Field(pattern=r"^[a-f0-9]{52}$")
    objects: dict[str, ObjectReceipt]


def _map_error(error):
    if isinstance(error, CheckpointMissingError | CheckpointIdentityRefusedError):
        return HTTPException(404, detail={"error": "checkpoint_unavailable"}, headers=NO_CACHE)
    if isinstance(error, CheckpointConflictError | CrewLeaseFencedError):
        return HTTPException(409, detail={"error": "checkpoint_conflict"}, headers=NO_CACHE)
    if isinstance(error, InvalidCheckpointObjectsError):
        return HTTPException(422, detail={"error": "checkpoint_verification_failed"}, headers=NO_CACHE)
    return HTTPException(503, detail={"error": "checkpoint_unavailable"}, headers=NO_CACHE)


@router.post("/v1/crew/checkpoints", dependencies=[Depends(enabled)])
async def admit_checkpoint(
    body: Admission, owner: Annotated[CrewOwner, Depends(current_crew_owner)], store: Annotated[CrewCheckpointStore, Depends(get_store)]
):
    try:
        checkpoint, created = await store.admit(owner, body.idempotency_key, expected_predecessor_id=body.expected_predecessor_id, with_creation=True)
    except (CheckpointConflictError, SQLAlchemyError) as error:
        raise _map_error(error) from None
    return JSONResponse(
        {"id": checkpoint.id, "status": checkpoint.status, "sequence": checkpoint.sequence}, status_code=202 if created else 200, headers=NO_CACHE
    )


@router.get("/v1/crew/checkpoints/selection", dependencies=[Depends(enabled)])
async def checkpoint_selection(owner: Annotated[CrewOwner, Depends(current_crew_owner)], store: Annotated[CrewCheckpointStore, Depends(get_store)]):
    try:
        return JSONResponse(await store.selection_for_owner(owner), headers=NO_CACHE)
    except SQLAlchemyError as error:
        raise _map_error(error) from None


@router.get("/v1/crew/checkpoints/coverage", dependencies=[Depends(enabled)])
async def checkpoint_coverage(owner: Annotated[CrewOwner, Depends(current_crew_owner)], store: Annotated[CrewCheckpointStore, Depends(get_store)]):
    try:
        return JSONResponse(await store.coverage_for_owner(owner), headers=NO_CACHE)
    except SQLAlchemyError as error:
        raise _map_error(error) from None


@router.get("/v1/crew/checkpoints", dependencies=[Depends(enabled)])
async def list_checkpoints(owner: Annotated[CrewOwner, Depends(current_crew_owner)], store: Annotated[CrewCheckpointStore, Depends(get_store)]):
    try:
        return JSONResponse({"checkpoints": await store.list_for_owner(owner)}, headers=NO_CACHE)
    except SQLAlchemyError as error:
        raise _map_error(error) from None


@router.get("/v1/crew/checkpoints/{checkpoint_id}", dependencies=[Depends(enabled)])
async def checkpoint_status(
    checkpoint_id: str, owner: Annotated[CrewOwner, Depends(current_crew_owner)], store: Annotated[CrewCheckpointStore, Depends(get_store)]
):
    try:
        return JSONResponse(await store.status_for_owner(owner, checkpoint_id), headers=NO_CACHE)
    except (CheckpointMissingError, SQLAlchemyError) as error:
        raise _map_error(error) from None


@router.delete("/v1/crew/checkpoints/{checkpoint_id}", dependencies=[Depends(enabled)])
async def request_checkpoint_deletion(
    checkpoint_id: str,
    owner: Annotated[CrewOwner, Depends(current_crew_owner)],
    store: Annotated[CrewCheckpointStore, Depends(get_store)],
    storage: Annotated[VersionedCheckpointObjects, Depends(get_objects)],
):
    try:
        status = await store.request_delete(owner, checkpoint_id)
        if status != "deleted":
            status = await store.reconcile_delete(owner, checkpoint_id, storage)
        return JSONResponse({"id": checkpoint_id, "status": status}, headers=NO_CACHE)
    except (CheckpointMissingError, CheckpointConflictError, InvalidCheckpointObjectsError, BotoCoreError, ClientError, SQLAlchemyError) as error:
        raise _map_error(error) from None


class RestoreRelease(BaseModel):
    model_config = ConfigDict(extra="forbid")
    restore_token: str = Field(min_length=32, max_length=128)


@router.post("/internal/v1/agent/crew/checkpoints/{checkpoint_id}/restore-grant", dependencies=[Depends(enabled)])
async def restore_grant(
    checkpoint_id: str,
    identity=Depends(restore_identity),
    store: CrewCheckpointStore = Depends(get_store),
    storage=Depends(get_objects),
    verifier: RestoreHelperVerifier = Depends(get_restore_verifier),
):
    try:
        owner = await store.restore_owner(checkpoint_id, identity)
        record, token = await store.start_restore(
            owner, checkpoint_id, owner_key=identity.owner_key, pod_uid=identity.pod_uid, pod_name=identity.pod_name, pod_is_gone=verifier.pod_is_gone
        )
        try:
            objects = storage.grant_read(record)
        except (InvalidCheckpointObjectsError, BotoCoreError, ClientError):
            await store.end_restore(owner, checkpoint_id, token)
            raise
        return JSONResponse(
            {
                "id": checkpoint_id,
                "restore_token": token,
                "objects": objects,
                "crew_version": record.crew_version,
                "schema_version": record.schema_version,
            },
            headers=NO_CACHE,
        )
    except (
        CheckpointMissingError,
        CheckpointConflictError,
        InvalidCheckpointObjectsError,
        CheckpointIdentityUnavailableError,
        BotoCoreError,
        ClientError,
        SQLAlchemyError,
    ) as error:
        raise _map_error(error) from None


@router.post("/internal/v1/agent/crew/checkpoints/{checkpoint_id}/restore-release", dependencies=[Depends(enabled)])
async def restore_release(
    checkpoint_id: str, body: RestoreRelease, identity=Depends(restore_identity), store: CrewCheckpointStore = Depends(get_store)
):
    try:
        owner = await store.restore_owner(checkpoint_id, identity, require_selected=False)
        await store.end_restore(owner, checkpoint_id, body.restore_token)
        return JSONResponse({"id": checkpoint_id, "status": "released"}, headers=NO_CACHE)
    except (CheckpointMissingError, SQLAlchemyError) as error:
        raise _map_error(error) from None


@router.post("/internal/v1/agent/crew/checkpoints/{checkpoint_id}/upload-grant", dependencies=[Depends(enabled)])
async def upload_grant(
    checkpoint_id: str,
    body: UploadGrant,
    identity=Depends(helper_identity),
    store: CrewCheckpointStore = Depends(get_store),
    storage=Depends(get_objects),
):
    if body.owner_key != identity.owner_key:
        raise _map_error(CheckpointMissingError("foreign helper"))
    try:
        result = await store.grant(
            checkpoint_id,
            identity,
            {
                "archive": {"sha256": body.archive_sha256, "size": body.archive_size},
                "manifest": {"sha256": body.manifest_sha256, "size": body.manifest_size},
            },
            storage,
        )
        return JSONResponse(result, headers=NO_CACHE)
    except (
        CheckpointMissingError,
        CheckpointConflictError,
        InvalidCheckpointObjectsError,
        CrewLeaseFencedError,
        SQLAlchemyError,
        BotoCoreError,
        ClientError,
    ) as error:
        raise _map_error(error) from None


@router.post("/internal/v1/agent/crew/checkpoints/{checkpoint_id}/complete", dependencies=[Depends(enabled)])
async def complete_checkpoint(
    checkpoint_id: str,
    body: Completion,
    identity=Depends(helper_identity),
    store: CrewCheckpointStore = Depends(get_store),
    storage=Depends(get_objects),
):
    if body.owner_key != identity.owner_key or set(body.objects) != {"archive", "manifest"}:
        raise _map_error(CheckpointMissingError("foreign or incomplete receipt"))
    try:
        record = await store.complete(checkpoint_id, identity, {label: item.model_dump() for label, item in body.objects.items()}, storage)
        return JSONResponse({"id": record.id, "status": record.status}, headers=NO_CACHE)
    except (
        CheckpointMissingError,
        CheckpointConflictError,
        InvalidCheckpointObjectsError,
        CrewLeaseFencedError,
        SQLAlchemyError,
        BotoCoreError,
        ClientError,
    ) as error:
        raise _map_error(error) from None
