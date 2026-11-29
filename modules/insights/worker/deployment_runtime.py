"""Admit fenced repository deployment observations through native upload sessions."""

import base64
import binascii
import hashlib
import json
import re
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlsplit
from urllib.request import Request as URLRequest
from urllib.request import urlopen

from starlette.concurrency import run_in_threadpool

from fastapi import APIRouter, Header, HTTPException, Request
from insights.adapters.deployment_evidence import normalize
from insights.adapters.repository_deployments import repository_documents
from insights.pipelines.publisher import _check_policy, validate_source_bindings
from upload_sessions import ObjectDeclaration, SessionDeclaration, UploadSessions

SOURCE_FIELDS = {
    "CellID",
    "TenantID",
    "ProjectID",
    "Tool",
    "ConnectionID",
    "Scope",
    "FeedMode",
    "BindingGeneration",
}


def digest(content):
    return hashlib.sha256(content).hexdigest()


def selected(scope, tenant_id):
    if (
        scope.get("tenant_id") != tenant_id
        or scope.get("story_history") is not False
        or scope.get("feed_mode") != "repository.deployments.v1"
        or not all(
            isinstance(scope.get(name), str) and scope[name]
            for name in ("project_id", "product_id", "consumer", "cell_id")
        )
    ):
        raise PermissionError("deployment publication scope changed")
    receipt = scope.get("receipt", {})
    if (
        not isinstance(receipt, dict)
        or not re.fullmatch(r"[0-9a-f]{64}", receipt.get("content_digest", ""))
        or not isinstance(receipt.get("batch_id"), str)
        or type(receipt.get("items")) is not int
        or not 0 <= receipt["items"] <= 100000
    ):
        raise ValueError("sealed receipt required")
    keys = scope.get("source_keys")
    if (
        not isinstance(keys, list)
        or len(keys) != 1
        or not isinstance(scope.get("source_bindings"), dict)
        or set(keys) != set(scope["source_bindings"])
    ):
        raise PermissionError("selected deployment source required")
    source = json.loads(keys[0])
    validate_source_bindings(scope["source_bindings"], keys)
    binding = scope["source_bindings"][keys[0]]
    if (
        set(source) != SOURCE_FIELDS
        or source["FeedMode"] != "repository.deployments.v1"
        or source["Tool"] not in ("github", "gitlab")
        or not re.fullmatch(r"[1-9][0-9]*", source["Scope"])
        or not isinstance(source["ConnectionID"], str)
        or not source["ConnectionID"]
        or (source["CellID"], source["TenantID"], source["ProjectID"])
        != (scope["cell_id"], tenant_id, scope["project_id"])
        or type(source["BindingGeneration"]) is not int
        or source["BindingGeneration"] < 1
        or not isinstance(binding, dict)
        or binding.get("generation") != source["BindingGeneration"]
    ):
        raise PermissionError("foreign deployment source")
    return source


def records(pages, scope, source, generation):
    if (
        not isinstance(pages, list)
        or not pages
        or len(pages) > 1000
        or type(generation) is not int
        or generation < 1
    ):
        raise ValueError("bounded sealed export required")
    receipt = scope["receipt"]
    prepared, seen = [], set()
    count = 0
    for index, authorized in enumerate(pages):
        page, policies = authorized["page"], authorized["policies"]
        items = page["items"]
        if (
            page["batch_id"] != receipt["batch_id"]
            or page["manifest_sha256"] != receipt["content_digest"]
            or not isinstance(items, list)
            or len(items) > 100
            or page["complete"] is not (index == len(pages) - 1)
            or not page["complete"]
            and (not items or page["next_cursor"] != items[-1]["item_sha256"])
            or not isinstance(policies, list)
            or len(policies) != len(items)
        ):
            raise ValueError("foreign or incomplete sealed page")
        for item, policy in zip(items, policies):
            count += 1
            observation = item["observation"]
            key = observation["source_native_key"]
            reference = observation["source_ref"]
            if (
                any(
                    key.get(field) != source[field]
                    for field in (
                        "CellID",
                        "TenantID",
                        "ProjectID",
                        "Tool",
                        "ConnectionID",
                        "Scope",
                    )
                )
                or key.get("Kind") != "deployment_observation"
                or observation["subject_ref"] != reference
                or reference
                != {
                    "tenant_id": source["TenantID"],
                    "project_id": source["ProjectID"],
                    "source_connection_id": source["ConnectionID"],
                    "record_type": key["Kind"],
                    "record_id": key["NativeID"],
                    "record_revision": observation["source_revision"],
                }
                or observation["source_snapshot"]["generation"] != generation
                or observation["source_snapshot"]["batch_id"] != receipt["batch_id"]
                or observation["source_snapshot"]["manifest_sha256"]
                != receipt["content_digest"]
                or observation["source_snapshot"]["item_sha256"] != item["item_sha256"]
                or observation["field_map_version"] != "repository-deployments/1"
                or observation["binding"] != scope["source_bindings"][scope["source_keys"][0]]
            ):
                raise ValueError("unsealed deployment observation")
            _check_policy(policy, observation, item["item_sha256"])
            raw = base64.b64decode(observation["native_bytes"], validate=True)
            normalized = base64.b64decode(
                observation["normalized_bytes"], validate=True
            )
            if (
                raw != normalized
                or digest(raw) != observation["native_sha256"]
                or digest(normalized) != observation["normalized_sha256"]
                or digest(raw) != observation["source_revision"]
            ):
                raise ValueError("changed deployment bytes")
            native = json.loads(raw)
            deployment = native["deployment"]
            status = native["status"]
            native_id = str(deployment["id"])
            status_id = str(status["id"]) if status is not None else native_id
            if (
                key["NativeID"] != ":".join((native_id, status_id, digest(raw)[:16]))
                or native["provider"] != source["Tool"]
                or native["source_native_id"] != source["Scope"]
            ):
                raise ValueError("deployment source identity changed")
            observed_at = (
                status.get("created_at")
                if source["Tool"] == "github" and status
                else (
                    status.get("updated_at")
                    or status.get("finished_at")
                    or status.get("created_at")
                )
                if status
                else None
            )
            observed_at = observed_at or deployment.get("created_at")
            if not isinstance(observed_at, str) or not observed_at.endswith("Z"):
                raise ValueError("deployment observation time unavailable")
            (document,) = repository_documents(
                deployment,
                status,
                provider=source["Tool"],
                source_native_id=source["Scope"],
                source_repository_url=native["source_repository_url"], native_commit=native.get("commit"),
                tenant_id=source["TenantID"],
                project_id=source["ProjectID"],
                product_id=scope["product_id"],
                source_connection_id=source["ConnectionID"],
                policy_revision=observation["source_policy_version"],
                observed_at=observed_at,
            )
            (record,) = normalize(
                document,
                tenant_id=source["TenantID"],
                project_id=source["ProjectID"],
                source_connection_id=source["ConnectionID"],
            )
            identity = (
                record["record_type"],
                record["record_id"],
                record["record_revision"],
            )
            if identity in seen:
                raise ValueError("duplicate deployment revision")
            seen.add(identity)
            prepared.append((record, observation["source_policy_version"]))
    if count != receipt["items"]:
        raise ValueError("receipt item count mismatch")
    coverage = scope.get("deployment_coverage") or {}
    if coverage.get("complete") is True:
        from insights.datasets.dora import instant
        window = scope["window"]
        if instant(window["end"]) <= instant(window["start"]) or not coverage.get("policy_revision"):
            raise ValueError("invalid deployment coverage window")
        prepared.append(({
            "tenant_id": source["TenantID"], "project_id": source["ProjectID"], "product_id": scope["product_id"],
            "source_connection_id": source["ConnectionID"], "source_system": source["Tool"],
            "source_scope": source["Scope"], "record_type": "delivery_coverage",
            "record_id": "deployments/" + source["Scope"] + "/" + receipt["batch_id"],
            "record_revision": receipt["content_digest"], "source_revision": receipt["content_digest"],
            "mapping_version": "deployment-coverage/1", "feed": "deployments", "complete": True,
            "all_environments": True, "start": window["start"], "end": window["end"],
            "evidence_ref": receipt["content_digest"], "batch_id": receipt["batch_id"],
            "binding_generation": source["BindingGeneration"],
        }, coverage["policy_revision"]))
    return prepared


def deployment_router(gateway_url, sink, *, enabled, opener=urlopen):
    origin = urlsplit(gateway_url)
    private_gateway = (
        gateway_url == "http://bedrockgateway.adp-gateway.svc.cluster.local"
    )
    if (
        (not private_gateway and origin.scheme != "https")
        or not origin.netloc
        or origin.username
        or origin.query
        or origin.fragment
    ):
        raise ValueError("Gateway publication authority requires HTTPS")
    router = APIRouter()

    @router.post("/internal/v1/deployments/publish")
    async def publish(
        request: Request,
        tenant_id: str,
        job_id: str,
        authorization: str | None = Header(default=None),
    ):
        if not enabled():
            raise HTTPException(403, detail="admission_disabled")
        if not authorization or not re.fullmatch(
            r"Bearer [A-Za-z0-9_-]{43}", authorization
        ):
            raise HTTPException(401, detail="publication_unauthorized")

        def current():
            path = "/internal/v1/collection-jobs/{}/{}/publication-authority".format(
                quote(tenant_id, safe=""), quote(job_id, safe="")
            )
            check = URLRequest(
                gateway_url.rstrip("/") + path,
                method="POST",
                headers={"Authorization": authorization},
            )
            try:
                with opener(check, timeout=30) as response:
                    return json.load(response)
            except (HTTPError, URLError, ValueError) as error:
                raise PermissionError("publication authority unavailable") from error

        try:
            scope = await run_in_threadpool(current)
            source = selected(scope, tenant_id)
            payload = bytearray()
            async for chunk in request.stream():
                payload.extend(chunk)
                if len(payload) > 100 * 1024 * 1024 + 8192:
                    raise ValueError("sealed export exceeds bound")
            def publish_sync():
                body = json.loads(payload)
                prepared = records(body["pages"], scope, source, body["generation"])

                class AdmissionAuthority:
                    def grant(self, token, actor, tenant, project, product, connection):
                        return current() == scope and (
                            tenant,
                            project,
                            product,
                            connection,
                        ) == (
                            tenant_id,
                            scope["project_id"],
                            scope["product_id"],
                            source["ConnectionID"],
                        )

                admission = UploadSessions(AdmissionAuthority(), sink, enabled=enabled)
                actor = {"org_id": tenant_id, "user_id": scope["consumer"]}
                def admit_record(item):
                    record, policy_revision = item
                    identity = [
                        record[field]
                        for field in (
                            "tenant_id",
                            "project_id",
                            "source_connection_id",
                            "record_type",
                            "record_id",
                            "record_revision",
                            "mapping_version",
                        )
                    ]
                    key = digest(json.dumps(identity, separators=(",", ":")).encode())
                    data = (
                        json.dumps(record, sort_keys=True, separators=(",", ":")).encode()
                        + b"\n"
                    )
                    declaration = SessionDeclaration(
                        product_id=scope["product_id"],
                        source_connection_id=record["source_connection_id"],
                        source_revision=record["source_revision"],
                        policy_revision=policy_revision,
                        idempotency_key=key,
                        objects=[
                            ObjectDeclaration(
                                name="deployment.jsonl",
                                sha256=digest(data),
                                size=len(data),
                                record_count=1,
                                media_type="application/x-ndjson",
                                schema_version="admission-v2",
                            )
                        ],
                    )
                    # Expired uploads remain terminal evidence. A fresh, currently
                    # authorized attempt gets a distinct deterministic session;
                    # committed receipts and revoked/quarantined uploads are reused
                    # or rejected by the existing admission checks.
                    for _ in range(8):
                        session = admission.create(authorization, actor, scope["project_id"], declaration)
                        session_id = session["session_id"]
                        previous_session = sink.upload_session(tenant_id, scope["project_id"], session_id)[0]
                        manifest = sink.upload_manifest(tenant_id, scope["project_id"], session_id)
                        state = sink.upload_state(previous_session)
                        if (manifest is None and state not in ("revoked", "quarantined")
                                and (state == "expired" or admission.clock() >= datetime.fromisoformat(session["expires_at"]))):
                            key = digest(json.dumps(["deployment-publication-retry/1", session_id,
                                                     job_id, session["expires_at"]], separators=(",", ":")).encode())
                            declaration = declaration.model_copy(update={"idempotency_key": key})
                            continue
                        break
                    else:
                        raise HTTPException(503, detail="publication_retry_limit")
                    if manifest:
                        item = manifest[0]["objects"][0]
                        previous = sink.read_sealed_upload_object(previous_session, 0, item["size"])
                        if (previous is None or len(previous) != item["size"]
                                or digest(previous) != item["sha256"] or previous != data):
                            raise HTTPException(409, detail="conflicting_session")
                    if (
                        sink.upload_manifest(
                            tenant_id, scope["project_id"], session["session_id"]
                        )
                        is None
                    ):
                        admission.upload(
                            authorization,
                            actor,
                            scope["project_id"],
                            session["session_id"],
                            0,
                            data,
                        )
                    admission.finalize(
                        authorization, actor, scope["project_id"], session["session_id"]
                    )
                    receipt = admission.admission(
                        authorization, actor, scope["project_id"], session["session_id"]
                    )
                    if (
                        receipt["state"] != "admitted"
                        or receipt["admission_id"] != session["session_id"]
                    ):
                        raise ValueError("admission readback mismatch")
                    return receipt["digest"]

                # Sessions have distinct record identities; map preserves receipt
                # order so replay keeps the same dataset digest.
                with ThreadPoolExecutor(max_workers=8) as executor:
                    receipts = list(executor.map(admit_record, prepared))
                if current() != scope:
                    raise PermissionError("publication authority changed")
                return {
                    "dataset_version": digest(
                        json.dumps(
                            [scope["receipt"]["content_digest"], *receipts],
                            separators=(",", ":"),
                        ).encode()
                    )
                }

            return await run_in_threadpool(publish_sync)
        except PermissionError as error:
            raise HTTPException(403, detail="publication_unauthorized") from error
        except (
            ValueError,
            KeyError,
            TypeError,
            IndexError,
            binascii.Error,
            UnicodeError,
        ) as error:
            raise HTTPException(422, detail="invalid_sealed_export") from error

    return router
