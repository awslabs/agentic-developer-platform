"""Installed Security worker dependencies; queue messages never supply authority."""

import asyncio
import json
import os
import re
import ssl
from datetime import UTC, datetime
from hashlib import sha256
from urllib.parse import urlsplit

import asyncpg
import boto3
import httpx
from botocore.auth import SigV4Auth
from botocore.awsrequest import AWSRequest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from l5_services.adapters.security.binding import SecurityBindingAdapter
from l5_services.adapters.security.code_review import CodeReviewAdapter
from l5_services.models.configuration import ConfigurationVersion
from l5_services.product_client import ProductClient
from l5_services.workers.execution import AuthorityRevoked, ExecutionService


def _required(name):
    value = os.environ.get(name, "").strip()
    if not value:
        raise ValueError(f"{name} is required for installed L5 workers")
    return value


def _gateway_url():
    url = _required("L5_GATEWAY_URL").rstrip("/")
    parsed = urlsplit(url)
    if (parsed.scheme != "https" or not re.fullmatch(
            r"[a-z0-9]+\.execute-api\.[a-z0-9-]+\.amazonaws\.com", parsed.hostname or "")
            or not re.fullmatch(r"/[a-zA-Z0-9_-]+", parsed.path)
            or parsed.netloc != parsed.hostname or parsed.query or parsed.fragment):
        raise ValueError("L5_GATEWAY_URL must be an API Gateway stage URL")
    return url


class _SignedGateway(httpx.Auth):
    def __init__(self, region):
        self.region = region

    def auth_flow(self, request):
        credentials = boto3.Session().get_credentials()
        if credentials is None:
            raise RuntimeError("Lambda IAM transport credentials unavailable")
        unsigned = AWSRequest(method=request.method, url=str(request.url), data=request.content,
                              headers={key: value for key, value in request.headers.items()
                                       if key.lower() not in {"authorization", "x-amz-date", "x-amz-security-token"}})
        SigV4Auth(credentials.get_frozen_credentials(), "execute-api", self.region).add_auth(unsigned)
        for key, value in unsigned.headers.items():
            request.headers[key] = value
        yield request


def _gateway_transport():
    if not os.environ.get("AWS_LAMBDA_FUNCTION_NAME"):
        raise RuntimeError("Gateway transport requires an installed Lambda workload")
    return httpx.AsyncClient(base_url=_gateway_url(), auth=_SignedGateway(_required("AWS_REGION")), timeout=15)


def _sessions():
    host = _required("L5_RDS_HOST")
    database = _required("L5_RDS_DATABASE")
    username = _required("L5_RDS_USER")
    region = _required("AWS_REGION")
    port = int(_required("L5_RDS_PORT"))
    if not 1 <= port <= 65535:
        raise ValueError("invalid RDS port")
    certificate = ssl.create_default_context()

    async def connect():
        token = boto3.client("rds", region_name=region).generate_db_auth_token(
            DBHostname=host, Port=port, DBUsername=username, Region=region)
        return await asyncpg.connect(host=host, port=port, user=username, password=token,
                                     database=database, ssl=certificate)

    engine = create_async_engine("postgresql+asyncpg://", async_creator=connect, poolclass=NullPool)
    return async_sessionmaker(engine, expire_on_commit=False)


class _ScopedSources:
    def __init__(self, transport):
        self.transport = transport

    def _client(self, request):
        return ProductClient(self.transport, request["delegation_id"])

    async def read_source(self, product_id, project_id, snapshot_id, request):
        return await self._client(request).read_source(product_id, project_id, snapshot_id, request)

    async def read_source_manifest(self, product_id, project_id, snapshot_id, request):
        return await self._client(request).read_source_manifest(product_id, project_id, snapshot_id, request)

    async def stream_source(self, product_id, project_id, snapshot_id, request):
        async for chunk in self._client(request).stream_source(product_id, project_id, snapshot_id, request):
            yield chunk


class _ArchiveStore:
    def __init__(self, bucket, client):
        self.bucket = bucket
        self.client = client

    async def put_archive(self, run_id, content):
        if not re.fullmatch(r"[0-9a-f-]{36}", run_id):
            raise ValueError("invalid run identity")
        digest = sha256(content).hexdigest()
        key = f"l5/security/work/{run_id}/{digest}.zip"
        response = await asyncio.to_thread(self.client.put_object, Bucket=self.bucket, Key=key,
                                           Body=content, Metadata={"sha256": digest})
        version = response.get("VersionId")
        if not version:
            raise ValueError("worker archive requires versioned storage")
        return {"artifact_id": key, "version": version, "sha256": digest,
                "media_type": "application/zip", "bytes": len(content)}

    async def get_archive(self, run_id, reference):
        key = reference["artifact_id"]
        if not key.startswith(f"l5/security/work/{run_id}/") or not key.endswith(f"/{reference['sha256']}.zip"):
            raise ValueError("archive belongs to another run")
        result = await asyncio.to_thread(self.client.get_object, Bucket=self.bucket, Key=key,
                                         VersionId=reference["version"])
        if result.get("VersionId") != reference["version"] or result.get("ContentLength", 1 << 30) > 128 * 1024 * 1024:
            raise ValueError("worker archive version or size changed")
        content = await asyncio.to_thread(result["Body"].read)
        if len(content) != reference["bytes"] or sha256(content).hexdigest() != reference["sha256"]:
            raise ValueError("worker archive content changed")
        return content


def _archive_store():
    return _ArchiveStore(_required("L5_ARCHIVE_BUCKET"), boto3.client("s3", region_name=_required("AWS_REGION")))


def _queue_publisher():
    queue = _required("L5_WORK_QUEUE_URL")
    sqs = boto3.client("sqs", region_name=_required("AWS_REGION"))

    async def publish(envelope, delay):
        await asyncio.to_thread(sqs.send_message, QueueUrl=queue,
                                MessageBody=json.dumps(envelope, sort_keys=True), DelaySeconds=delay)

    return publish


def _provider_session(credentials, region):
    return boto3.Session(aws_access_key_id=credentials["access_key_id"],
                         aws_secret_access_key=credentials["secret_access_key"],
                         aws_session_token=credentials["session_token"], region_name=region)


def factory():
    """Fail closed without the mounted Gateway and explicit worker resources."""
    transport = _gateway_transport()
    sessions = _sessions()
    archive = _archive_store()
    publish = _queue_publisher()

    async def authorize_setup(intent, claim):
        from fastapi import HTTPException

        if intent.service_id != "security" or intent.operation_id != claim.operation_id:
            raise AuthorityRevoked("installed Security worker does not own this setup")
        async with sessions() as session:
            version = await session.get(ConfigurationVersion, (
                intent.tenant_id, intent.configuration_id, intent.request["configuration_revision"]))
            if version is None:
                raise AuthorityRevoked("setup configuration unavailable")
            connection = version.settings.get("connection_ref") or {}
        selected = {**connection, "record_type": "credential"}
        request = {"delegation_id": intent.authorization["delegation_id"],
                   "delegation_revision": intent.authorization["delegation_revision"],
                   "operation_id": intent.operation_id, "attempt_id": claim.work_id,
                   "lease_owner": claim.owner, "lease_fence": claim.fence,
                   "connection_ref": selected}

        async def verify():
            response = await transport.post("/internal/v1/l5/credential-session", json=request)
            if response.status_code in {401, 403, 404, 409, 410}:
                raise HTTPException(response.status_code, detail={"code": "setup_authority_denied"})
            response.raise_for_status()
            result = response.json()
            verified = result.get("setup_verified") or {}
            identity = result.get("provider_identity") or {}
            if (result.get("operation_id") != intent.operation_id or result.get("attempt_id") != claim.work_id
                    or result.get("delegation_revision") != intent.authorization["delegation_revision"]
                    or verified.get("configuration_id") != intent.configuration_id
                    or verified.get("configuration_revision") != intent.request["configuration_revision"]
                    or verified.get("scope") != intent.scope or verified.get("connection_ref") != connection
                    or verified.get("authorization") != intent.authorization
                    or any(verified.get(field) != identity.get(field) for field in ("account_id", "role_arn", "region"))):
                raise AuthorityRevoked("setup broker returned another scope")
            try:
                deadline = datetime.fromisoformat(result["expires_at"])
            except (KeyError, TypeError, ValueError) as error:
                raise AuthorityRevoked("setup session expiry unavailable") from error
            if deadline.tzinfo is None or deadline <= datetime.now(UTC):
                raise AuthorityRevoked("setup session expired")
            return result, verified, identity, deadline

        result, verified, identity, deadline = await verify()
        provider = _provider_session(result, identity["region"])
        loop = asyncio.get_running_loop()

        class ScopedClient:
            def __init__(self, client):
                self.client = client

            def __getattr__(self, name):
                method = getattr(self.client, name)
                if not callable(method):
                    return method

                def guarded(*args, **kwargs):
                    if datetime.now(UTC) >= deadline:
                        raise AuthorityRevoked("setup session expired")
                    verification = asyncio.run_coroutine_threadsafe(verify(), loop)
                    try:
                        verification.result(timeout=12)
                    except Exception as error:
                        verification.cancel()
                        raise AuthorityRevoked("current setup work unavailable") from error
                    return method(*args, **kwargs)

                return guarded

        return verified, SecurityBindingAdapter(
            ScopedClient(provider.client("securityagent", region_name=identity["region"])), identity)

    async def verify_sources(run, claim):
        admission = run.admission
        snapshots = admission.get("source_snapshots") or []
        if not snapshots or len(snapshots) != len(run.input["sources"]):
            raise AuthorityRevoked("work has no pinned Product sources")
        for snapshot, selected_source in zip(snapshots, run.input["sources"], strict=True):
            if snapshot.get("source_ref") != selected_source:
                raise AuthorityRevoked("work source changed")
            request = {"delegation_id": admission["delegation_id"],
                       "delegation_revision": admission["delegation_version"],
                       "operation_id": run.run_id, "attempt_id": claim.work_id,
                       "lease_owner": claim.owner, "lease_fence": claim.fence}
            receipt = await _ScopedSources(transport).read_source(
                run.product_id, run.project_id, snapshot["snapshot_id"], request)
            if receipt != snapshot:
                raise AuthorityRevoked("work source receipt changed")

    async def authorize(run, claim, operation):
        if run.service_id != "security" or run.input.get("capability") != "code_review":
            raise AuthorityRevoked("installed Security worker does not own this capability")
        admission = run.admission
        if operation == "materialize":
            await verify_sources(run, claim)
            return None
        connection = admission["connection_ref"]
        selected = {**connection, "record_type": "credential"}
        request = {"delegation_id": admission["delegation_id"],
                   "delegation_revision": admission["delegation_version"],
                   "operation_id": run.run_id, "attempt_id": claim.work_id,
                   "lease_owner": claim.owner, "lease_fence": claim.fence,
                   "connection_ref": selected}
        response = await transport.post("/internal/v1/l5/credential-session", json=request)
        response.raise_for_status()
        result = response.json()
        identity = admission["provider_identity"]
        selected_identity = result.get("provider_identity") or {}
        if (result.get("operation_id") != run.run_id or result.get("attempt_id") != claim.work_id
                or result.get("delegation_revision") != admission["delegation_version"]
                or any(selected_identity.get(field) != identity.get(field)
                       for field in ("account_id", "role_arn", "region"))):
            raise AuthorityRevoked("broker returned another work or provider identity")
        try:
            deadline = datetime.fromisoformat(result["expires_at"])
        except (TypeError, KeyError, ValueError, AttributeError) as error:
            raise AuthorityRevoked("broker session expiry unavailable") from error
        if deadline.tzinfo is None or deadline <= datetime.now(UTC):
            raise AuthorityRevoked("broker session expired")
        try:
            provider = _provider_session(result, identity["region"])
        except (KeyError, TypeError, ValueError) as error:
            raise AuthorityRevoked("broker session credentials unavailable") from error

        loop = asyncio.get_running_loop()

        class NativeClient:
            def __init__(self, client):
                self.client = client

            def __getattr__(self, name):
                method = getattr(self.client, name)
                if not callable(method):
                    return method

                def guarded(*args, **kwargs):
                    verification = asyncio.run_coroutine_threadsafe(verify_sources(run, claim), loop)
                    try:
                        verification.result(timeout=12)
                    except Exception as error:
                        verification.cancel()
                        raise AuthorityRevoked("current Product work unavailable") from error
                    return method(*args, **kwargs)

                return guarded

        class ScopedSession:
            account_id = identity["account_id"]
            role_arn = identity["role_arn"]
            region = identity["region"]

            def client(self, service):
                if datetime.now(UTC) >= deadline:
                    raise AuthorityRevoked("broker session expired")
                if service not in {"securityagent", "s3"}:
                    raise AuthorityRevoked("provider client outside Security scope")
                return NativeClient(provider.client(service, region_name=self.region))

        return ScopedSession()

    return ExecutionService(sessions, _ScopedSources(transport), CodeReviewAdapter(archive),
                            publish, authorize, archive_store=archive, binding_authorize=authorize_setup, service_id="security")
