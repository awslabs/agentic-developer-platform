"""Admit complete selected story exports through the existing upload sessions."""

import base64
import binascii
import hashlib
import json
import re
from concurrent.futures import ThreadPoolExecutor
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlsplit
from urllib.request import Request as URLRequest, urlopen

from starlette.concurrency import run_in_threadpool

from fastapi import APIRouter, Header, HTTPException, Request

from insights.adapters.story_history import map_records
from insights.adapters.jira_snapshot import map_records as map_jira_records
from upload_sessions import ObjectDeclaration, SessionDeclaration, UploadSessions

BASE_SOURCE_FIELDS = {"CellID", "TenantID", "ProjectID", "Tool", "ConnectionID", "Scope"}


def _digest(value):
    return hashlib.sha256(value).hexdigest()


def _selected(scope, tenant_id, *, jira=False):
    if (scope.get("tenant_id") != tenant_id or scope.get("story_history") is jira
            or bool(scope.get("jira_snapshot")) is not jira
            or not all(isinstance(scope.get(field), str) and scope[field]
                       for field in ("project_id", "product_id", "consumer", "cell_id"))):
        raise PermissionError("story publication scope changed")
    receipt = scope.get("receipt", {})
    if (not isinstance(receipt, dict) or not isinstance(receipt.get("batch_id"), str)
            or not re.fullmatch(r"[0-9a-f]{64}", receipt.get("content_digest", ""))
            or type(receipt.get("items")) is not int or not 0 <= receipt["items"] <= 100000):
        raise ValueError("sealed receipt required")
    keys = scope.get("source_keys")
    if not isinstance(keys, list) or not 1 <= len(keys) <= 20 or len(keys) != len(set(keys)):
        raise PermissionError("selected source keys required")
    sources = {}
    for key in keys:
        source = json.loads(key)
        feed_fields = BASE_SOURCE_FIELDS | {"FeedMode", "BindingGeneration"}
        if (set(source) not in ((feed_fields,) if jira else (BASE_SOURCE_FIELDS, feed_fields))
                or set(source) == feed_fields and
                (source["FeedMode"] != ("backlog.issue_snapshot.v1" if jira else "repository.story_history.v1") or
                 type(source["BindingGeneration"]) is not int or source["BindingGeneration"] < 1 or
                 not isinstance(scope.get("source_bindings"), dict) or
                 not isinstance(scope["source_bindings"].get(key), dict) or
                 scope["source_bindings"][key].get("generation") != source["BindingGeneration"])
                or source["Tool"] not in (("jira",) if jira else ("github", "gitlab"))
                or (source["CellID"], source["TenantID"], source["ProjectID"]) !=
                (scope["cell_id"], tenant_id, scope["project_id"])
                or not isinstance(source["ConnectionID"], str) or not source["ConnectionID"]
                or not isinstance(source["Scope"], str)
                or not re.fullmatch(r"[1-9][0-9]*:[1-9][0-9]*" if jira else r"[1-9][0-9]*", source["Scope"])
                or (source["Tool"], source["ConnectionID"], source["Scope"]) in sources):
            raise PermissionError("foreign story source")
        sources[source["Tool"], source["ConnectionID"], source["Scope"]] = source
    if set(scope.get("source_bindings", {})) != set(keys):
        raise PermissionError("source binding changed")
    return sources


def _records(pages, scope, sources, generation, *, jira=False):
    if not isinstance(pages, list) or not pages or len(pages) > 1000 or type(generation) is not int or generation < 1:
        raise ValueError("complete bounded sealed export required")
    observed = scope["window"]["end"]
    receipt = scope["receipt"]
    prepared, seen = [], set()
    previous_cursor = None
    count = 0
    for index, authorized in enumerate(pages):
        page = authorized["page"]
        items = page["items"]
        if (page["batch_id"] != receipt["batch_id"] or page["manifest_sha256"] != receipt["content_digest"]
                or not isinstance(items, list) or len(items) > 100
                or page["complete"] is not (index == len(pages) - 1)
                or index > 0 and previous_cursor is None):
            raise ValueError("incomplete or foreign sealed page")
        if not page["complete"] and (not items or page["next_cursor"] != items[-1]["item_sha256"]):
            raise ValueError("page cursor mismatch")
        previous_cursor = page.get("next_cursor")
        policies = authorized["policies"]
        if len(policies) != sum("observation" in item for item in items):
            raise ValueError("missing export policy")
        policy_index = 0
        for item in items:
            count += 1
            observation = item.get("observation")
            if observation is None:
                if not item.get("removal_reason"):
                    raise ValueError("unqualified removal")
                continue
            source_key = observation["source_native_key"]
            source = sources.get((source_key["Tool"], source_key["ConnectionID"], source_key["Scope"]))
            if (source is None or any(source_key[field] != source[field] for field in BASE_SOURCE_FIELDS)
                    or observation["source_ref"] != observation["subject_ref"]
                    or observation["source_revision"] != observation["source_ref"]["record_revision"]
                    or observation["source_snapshot"]["generation"] != generation
                    or observation["source_snapshot"]["manifest_sha256"] != receipt["content_digest"]
                    or observation["source_snapshot"]["item_sha256"] != item["item_sha256"]
                    or not jira and observation.get("raw_data_origin") is None
                    or observation["field_map_version"] != ("provider-native-v1" if jira else "story-history/1")):
                raise ValueError("foreign or unsealed story observation")
            for field, value in (("tenant_id", source["TenantID"]), ("project_id", source["ProjectID"]),
                                 ("source_connection_id", source["ConnectionID"]),
                                 ("record_type", source_key["Kind"]), ("record_id", source_key["NativeID"])):
                if observation["source_ref"][field] != value:
                    raise ValueError("foreign story reference")
            raw = base64.b64decode(observation["native_bytes"], validate=True)
            normalized = base64.b64decode(observation["normalized_bytes"], validate=True)
            if _digest(raw) != observation["native_sha256"] or _digest(normalized) != observation["normalized_sha256"]:
                raise ValueError("changed sealed bytes")
            decoded = json.loads(normalized)
            if jira:
                if (source_key["Kind"] != "issue" or decoded["Key"] != source_key
                        or decoded["Revision"] != observation["source_revision"]
                        or decoded["Native"] != json.loads(raw)):
                    raise ValueError("decoded Jira origin changed")
            elif (decoded["Kind"] != source_key["Kind"] or decoded["ID"] != source_key["NativeID"]
                  or decoded["Revision"] != observation["source_revision"]
                  or base64.b64decode(decoded["Raw"], validate=True) != raw):
                raise ValueError("decoded native origin changed")
            policy = policies[policy_index]
            policy_index += 1
            if policy["item_sha256"] != item["item_sha256"] or not policy.get("descriptor_sha256"):
                raise ValueError("export policy mismatch")
            if jira:
                record, = map_jira_records([(decoded, raw)], tenant_id=scope["tenant_id"], project_id=scope["project_id"],
                                           source_connection_id=source["ConnectionID"], scope=source["Scope"],
                                           observed_at=observed)
            else:
                record, = map_records([decoded], tenant_id=scope["tenant_id"], project_id=scope["project_id"],
                                      source_connection_id=source["ConnectionID"], source_system=source["Tool"],
                                      scope=source["Scope"], observed_at=observed)
            identity = tuple(record[field] for field in
                             ("source_connection_id", "record_type", "record_id", "record_revision"))
            if identity in seen:
                raise ValueError("duplicate story revision")
            seen.add(identity)
            prepared.append((record, observation["source_policy_version"]))
    if count != receipt["items"]:
        raise ValueError("receipt item count mismatch")
    return prepared


def story_router(gateway_url, sink, *, enabled, opener=urlopen):
    origin = urlsplit(gateway_url)
    private_gateway = gateway_url == "http://bedrockgateway.adp-gateway.svc.cluster.local"
    if (not private_gateway and origin.scheme != "https") or not origin.netloc or origin.username or origin.query or origin.fragment:
        raise ValueError("Gateway publication authority requires HTTPS")
    router = APIRouter()

    @router.post("/internal/v1/stories/publish")
    @router.post("/internal/v1/jira-snapshots/publish")
    async def publish(request: Request, tenant_id: str, job_id: str,
                      authorization: str | None = Header(default=None)):
        if not enabled():
            raise HTTPException(403, detail="admission_disabled")
        if not authorization or not re.fullmatch(r"Bearer [A-Za-z0-9_-]{43}", authorization):
            raise HTTPException(401, detail="publication_unauthorized")

        def current():
            path = "/internal/v1/collection-jobs/{}/{}/publication-authority".format(
                quote(tenant_id, safe=""), quote(job_id, safe=""))
            check = URLRequest(gateway_url.rstrip("/") + path, method="POST", headers={"Authorization": authorization})
            try:
                with opener(check, timeout=30) as response:
                    return json.load(response)
            except (HTTPError, URLError, ValueError) as error:
                raise PermissionError("publication authority unavailable") from error

        try:
            scope = await run_in_threadpool(current)
            jira = request.url.path.endswith("/jira-snapshots/publish")
            sources = _selected(scope, tenant_id, jira=jira)
            payload = bytearray()
            async for chunk in request.stream():
                payload.extend(chunk)
                if len(payload) > 100 * 1024 * 1024 + 8192:
                    raise ValueError("sealed export exceeds bound")
            def publish_sync():
                body = json.loads(payload)
                prepared = _records(body["pages"], scope, sources, body["generation"], jira=jira)

                class AdmissionAuthority:
                    def grant(self, token, actor, tenant, project, product, source):
                        return (current() == scope and (tenant, project, product) ==
                                (tenant_id, scope["project_id"], scope["product_id"]) and
                                any(selected["ConnectionID"] == source for selected in sources.values()))

                admission = UploadSessions(AdmissionAuthority(), sink, enabled=enabled)
                actor = {"org_id": tenant_id, "user_id": scope["consumer"]}
                def publish_record(item):
                    record, policy_revision = item
                    identity = [record[field] for field in ("tenant_id", "project_id", "source_connection_id",
                                                           "record_type", "record_id", "record_revision", "mapping_version")]
                    key = _digest(json.dumps(identity, separators=(",", ":")).encode())
                    session_id = _digest(json.dumps([tenant_id, scope["project_id"], actor["user_id"], key],
                                                    separators=(",", ":")).encode())
                    prior = sink.upload_session(tenant_id, scope["project_id"], session_id)
                    if prior:
                        previous_session = prior[0]
                        manifest = sink.upload_manifest(tenant_id, scope["project_id"], session_id)
                        if manifest:
                            item = manifest[0]["objects"][0]
                            previous = sink.read_sealed_upload_object(previous_session, 0, item["size"])
                        else:
                            item = previous_session["objects"][0]
                            previous = sink.read_upload_object(previous_session, 0, item["size"])
                        if previous is not None:
                            if (len(previous) != item["size"] or _digest(previous) != item["sha256"]
                                    or manifest and item["key"] != sink._upload_prefix(tenant_id, scope["project_id"]) +
                                    "objects/{}/0".format(session_id)):
                                raise HTTPException(409, detail="conflicting_session")
                            earlier = json.loads(previous)
                            observed = earlier["ingested_at"]
                            record["ingested_at"] = observed
                            if jira:
                                record["history_start"] = earlier["history_start"]
                            if not any(record.get(field) for field in ("updated_at", "created_at", "merged_at")):
                                record["event_time"] = observed
                            if (json.dumps(record, sort_keys=True, separators=(",", ":")).encode() + b"\n" != previous):
                                raise HTTPException(409, detail="conflicting_session")
                    data = json.dumps(record, sort_keys=True, separators=(",", ":")).encode() + b"\n"
                    declaration = SessionDeclaration(
                        product_id=scope["product_id"], source_connection_id=record["source_connection_id"],
                        source_revision=record["record_revision"], policy_revision=policy_revision,
                        idempotency_key=key, objects=[ObjectDeclaration(
                            name="tracker.jsonl" if jira else "story.jsonl", sha256=_digest(data), size=len(data), record_count=1,
                            media_type="application/x-ndjson", schema_version="admission-v2")])
                    session = admission.create(authorization, actor, scope["project_id"], declaration)
                    if sink.upload_manifest(tenant_id, scope["project_id"], session["session_id"]) is None:
                        admission.upload(authorization, actor, scope["project_id"], session["session_id"], 0, data)
                    admission.finalize(authorization, actor, scope["project_id"], session["session_id"])
                    receipt = admission.admission(authorization, actor, scope["project_id"], session["session_id"])
                    if receipt["state"] != "admitted" or receipt["admission_id"] != session["session_id"]:
                        raise ValueError("admission readback mismatch")
                    return receipt["digest"]

                # Independent immutable records retain every admission and
                # authority check; collect digests in sealed source order.
                with ThreadPoolExecutor(max_workers=8) as executor:
                    receipts = list(executor.map(publish_record, prepared))
                if current() != scope:
                    raise PermissionError("publication authority changed")
                version = _digest(json.dumps([scope["receipt"]["content_digest"], *receipts],
                                             separators=(",", ":")).encode())
                return {"dataset_version": version}

            return await run_in_threadpool(publish_sync)
        except PermissionError as error:
            raise HTTPException(403, detail="publication_unauthorized") from error
        except (ValueError, KeyError, TypeError, IndexError, binascii.Error, UnicodeError) as error:
            raise HTTPException(422, detail="invalid_sealed_export") from error

    return router
