"""Authenticated, bounded evidence upload and manifest admission."""

import hashlib
import json
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path

from fastapi import APIRouter, Header, HTTPException, Request, Response
from jsonschema import Draft202012Validator
from pydantic import BaseModel, ConfigDict, Field

from s3_admission import UploadTerminalError


ROOT = "/engineering-insights/v2/projects/{project_id}"
SCHEMA_PATH = Path(__file__).with_name("admission-v2.json")
if not SCHEMA_PATH.exists():
    SCHEMA_PATH = Path(__file__).resolve().parents[1] / "schemas/admission-v2.json"
RECORD_VALIDATOR = Draft202012Validator(json.loads(SCHEMA_PATH.read_text()))


class ObjectDeclaration(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(min_length=1, max_length=128)
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    size: int = Field(gt=0)
    record_count: int = Field(gt=0)
    media_type: str
    schema_version: str


class SessionDeclaration(BaseModel):
    model_config = ConfigDict(extra="forbid")
    product_id: str = Field(min_length=1)
    source_connection_id: str = Field(min_length=1)
    source_revision: str = Field(min_length=1)
    policy_revision: str = Field(min_length=1)
    idempotency_key: str = Field(min_length=1, max_length=256)
    objects: list[ObjectDeclaration] = Field(min_length=1)


class UploadSessions:
    def __init__(self, authority, sink, *, enabled=lambda: False, clock=lambda: datetime.now(UTC),
                 ttl=900, max_objects=100, max_bytes=64 * 1024 * 1024, max_records=10_000):
        if not (0 < ttl <= 900 and 0 < max_objects <= 100 and 0 < max_bytes <= 64 * 1024 * 1024
                and 0 < max_records <= 10_000):
            raise ValueError("upload limits may only be lowered")
        self.authority = authority
        self.sink = sink
        self.enabled = enabled
        self.clock = clock
        self.ttl = ttl
        self.max_objects = max_objects
        self.max_bytes = max_bytes
        self.max_records = max_records

    def actor(self, authorization):
        return self.authority.authenticate(authorization)

    def allowed(self, token, actor, project_id, product_id, sources):
        if (any(source in ("adp.profile", "adp.catalog") for source in sources)
                or not all(self.authority.grant(token, actor, actor["org_id"], project_id, product_id, source)
                           for source in sources)):
            raise HTTPException(403, detail="access_denied")

    def session(self, token, actor, project_id, session_id):
        if re.fullmatch(r"[0-9a-f]{64}", session_id) is None:
            raise HTTPException(403, detail="access_denied")
        result = self.sink.upload_session(actor["org_id"], project_id, session_id)
        if result is None or result[0]["publisher_id"] != actor["user_id"]:
            raise HTTPException(403, detail="access_denied")
        session = result[0]
        try:
            self.allowed(token, actor, project_id, session["product_id"], session["sources"])
        except HTTPException:
            if self.sink.upload_manifest(session["tenant_id"], project_id, session_id) is None:
                self.sink.set_upload_state(session, "revoked")
            raise
        return session

    def create(self, token, actor, project_id, declaration):
        if not self.enabled():
            raise HTTPException(403, detail="admission_disabled")
        objects = [item.model_dump() for item in declaration.objects]
        if (len(objects) > self.max_objects or sum(item["size"] for item in objects) > self.max_bytes
                or sum(item["record_count"] for item in objects) > self.max_records
                or len({item["name"] for item in objects}) != len(objects)
                or any(item["name"] in (".", "..") or "/" in item["name"] or "\\" in item["name"]
                       or item["media_type"] != "application/x-ndjson"
                       or item["schema_version"] != "admission-v2" for item in objects)):
            raise HTTPException(422, detail="invalid_declaration")
        self.allowed(token, actor, project_id, declaration.product_id, [declaration.source_connection_id])
        identity = [actor["org_id"], project_id, actor["user_id"], declaration.idempotency_key]
        session_id = hashlib.sha256(json.dumps(identity, separators=(",", ":")).encode()).hexdigest()
        payload = declaration.model_dump()
        digest = hashlib.sha256(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
        existing = self.sink.upload_session(actor["org_id"], project_id, session_id)
        if existing and existing[0]["declaration_digest"] != digest:
            raise HTTPException(409, detail="conflicting_session")
        session = {"session_id": session_id, "tenant_id": actor["org_id"], "project_id": project_id,
                   "publisher_id": actor["user_id"], "product_id": declaration.product_id,
                   "sources": [declaration.source_connection_id], "source_revision": declaration.source_revision,
                   "policy_revision": declaration.policy_revision, "objects": objects,
                   "declaration_digest": digest,
                   "expires_at": (self.clock() + timedelta(seconds=self.ttl)).isoformat()}
        if existing:
            session = existing[0]
        else:
            try:
                session = self.sink.create_upload_session(session)
            except ValueError as error:
                raise HTTPException(409, detail="conflicting_session") from error
        return {"session_id": session_id, "expires_at": session["expires_at"],
                "destinations": [ROOT.replace("{project_id}", project_id) +
                                 "/upload-sessions/{}/objects/{}".format(session_id, index)
                                 for index in range(len(objects))]}

    def check_expiry(self, session):
        if self.clock() >= datetime.fromisoformat(session["expires_at"]):
            self.sink.set_upload_state(session, "expired")
            raise HTTPException(422, detail="expired_session")

    def check_terminal(self, session):
        state = self.sink.upload_state(session)
        if state == "revoked":
            raise HTTPException(403, detail="access_denied")
        if state in ("quarantined", "expired"):
            raise HTTPException(422, detail="invalid_session")

    def upload(self, token, actor, project_id, session_id, index, data):
        session = self.session(token, actor, project_id, session_id)
        self.check_terminal(session)
        self.check_expiry(session)
        if not self.enabled():
            raise HTTPException(403, detail="admission_disabled")
        if index < 0 or index >= len(session["objects"]):
            raise HTTPException(422, detail="invalid_object")
        declared = session["objects"][index]
        if len(data) != declared["size"]:
            raise HTTPException(422, detail="invalid_size")
        if self.sink.upload_manifest(session["tenant_id"], project_id, session_id):
            raise HTTPException(409, detail="already_admitted")
        try:
            self.sink.upload_object(session, index, data)
        except ValueError as error:
            raise HTTPException(409, detail="conflicting_upload") from error
        self.sink.set_upload_state(session, "uploaded")

    def _sources(self, value, session):
        sources = set()
        if isinstance(value, dict):
            fields = {"tenant_id", "project_id", "source_connection_id"}
            if fields & value.keys():
                if not fields <= value.keys():
                    raise HTTPException(422, detail="incomplete_source_reference")
                if (value["tenant_id"], value["project_id"]) != (session["tenant_id"], session["project_id"]):
                    raise HTTPException(403, detail="access_denied")
                if not isinstance(value["source_connection_id"], str) or not value["source_connection_id"]:
                    raise HTTPException(422, detail="invalid_source_reference")
                sources.add(value["source_connection_id"])
            for child in value.values():
                sources.update(self._sources(child, session))
        elif isinstance(value, list):
            for child in value:
                sources.update(self._sources(child, session))
        return sources

    def replay(self, token, actor, project_id, session):
        committed = self.sink.upload_manifest(session["tenant_id"], project_id, session["session_id"])
        if committed:
            self.allowed(token, actor, project_id, session["product_id"], committed[0]["sources"])
            self.sink.commit_upload(session, committed[0])
            self.sink.discard_staging(session)
            return committed[0]["receipt"], False
        return None

    def finalize(self, token, actor, project_id, session_id):
        session = self.session(token, actor, project_id, session_id)
        committed = self.replay(token, actor, project_id, session)
        if committed:
            return committed
        if not self.enabled():
            raise HTTPException(403, detail="admission_disabled")
        self.check_terminal(session)
        self.check_expiry(session)
        self.sink.set_upload_state(session, "validating")
        verified = []
        sources = set(session["sources"])
        for index, item in enumerate(session["objects"]):
            data = self.sink.read_upload_object(session, index, item["size"])
            if data is None:
                committed = self.replay(token, actor, project_id, session)
                if committed:
                    return committed
            if data is None or len(data) != item["size"] or hashlib.sha256(data).hexdigest() != item["sha256"]:
                self.reject(session, "digest_or_size_mismatch")
            def unique_fields(pairs):
                value = {}
                for key, child in pairs:
                    if key in value:
                        raise ValueError("duplicate JSON field")
                    value[key] = child
                return value

            try:
                lines = [json.loads(line, object_pairs_hook=unique_fields) for line in data.splitlines()]
            except (ValueError, UnicodeDecodeError):
                self.reject(session, "invalid_jsonl")
            if len(lines) != item["record_count"] or any(not isinstance(line, dict) for line in lines):
                self.reject(session, "invalid_record_count")
            for line in lines:
                if not RECORD_VALIDATOR.is_valid(line):
                    self.reject(session, "invalid_record_schema")
                sources.update(self._sources(line, session))
            verified.append(data)
        try:
            self.allowed(token, actor, project_id, session["product_id"], sources)
        except HTTPException:
            self.sink.set_upload_state(session, "revoked")
            raise
        objects = []
        for index, data in enumerate(verified):
            key = self.sink.seal_upload_object(session, index, data)
            objects.append({**session["objects"][index], "key": key})
        try:
            self.allowed(token, actor, project_id, session["product_id"], sources)
        except HTTPException:
            self.sink.set_upload_state(session, "revoked")
            raise
        digest = hashlib.sha256(json.dumps([item["sha256"] for item in objects], separators=(",", ":")).encode()).hexdigest()
        receipt = {"admission_id": session_id, "digest": digest, "state": "admitted"}
        manifest = {"receipt": receipt, "objects": objects, "sources": sorted(sources),
                    "tenant_id": session["tenant_id"], "project_id": project_id,
                    "source_revision": session["source_revision"], "policy_revision": session["policy_revision"],
                    "record_count": sum(item["record_count"] for item in objects)}
        try:
            first = self.sink.commit_upload(session, manifest)
        except UploadTerminalError as error:
            if error.state == "revoked":
                raise HTTPException(403, detail="access_denied") from error
            raise HTTPException(422, detail="invalid_session") from error
        except ValueError as error:
            raise HTTPException(409, detail="conflicting_manifest") from error
        self.sink.discard_staging(session)
        return receipt, first

    def reject(self, session, reason):
        self.sink.quarantine({"tenant_id": session["tenant_id"], "project_id": session["project_id"],
                              "source_event_id": session["session_id"], "reason": reason})
        self.sink.set_upload_state(session, "quarantined")
        raise HTTPException(422, detail=reason)

    def admission(self, token, actor, project_id, admission_id):
        session = self.session(token, actor, project_id, admission_id)
        manifest = self.sink.upload_manifest(session["tenant_id"], project_id, admission_id)
        if manifest is None:
            raise HTTPException(404, detail="not_admitted")
        self.allowed(token, actor, project_id, session["product_id"], manifest[0]["sources"])
        return manifest[0]["receipt"]


def upload_router(admission):
    router = APIRouter()

    @router.post(ROOT + "/upload-sessions", status_code=201)
    def create(project_id: str, declaration: SessionDeclaration, authorization: str | None = Header(default=None)):
        token, actor = admission.actor(authorization)
        return admission.create(token, actor, project_id, declaration)

    @router.put(ROOT + "/upload-sessions/{session_id}/objects/{index}", status_code=204)
    async def upload(project_id: str, session_id: str, index: int, request: Request,
                     authorization: str | None = Header(default=None)):
        token, actor = admission.actor(authorization)
        session = admission.session(token, actor, project_id, session_id)
        if index < 0 or index >= len(session["objects"]):
            raise HTTPException(422, detail="invalid_object")
        chunks = []
        total = 0
        async for chunk in request.stream():
            total += len(chunk)
            if total > session["objects"][index]["size"]:
                raise HTTPException(422, detail="invalid_size")
            chunks.append(chunk)
        admission.upload(token, actor, project_id, session_id, index, b"".join(chunks))
        return Response(status_code=204)

    @router.post(ROOT + "/upload-sessions/{session_id}/finalize")
    def finalize(project_id: str, session_id: str, response: Response,
                 authorization: str | None = Header(default=None)):
        token, actor = admission.actor(authorization)
        receipt, first = admission.finalize(token, actor, project_id, session_id)
        response.status_code = 201 if first else 200
        return receipt

    @router.get(ROOT + "/admissions/{admission_id}")
    def read(project_id: str, admission_id: str, authorization: str | None = Header(default=None)):
        token, actor = admission.actor(authorization)
        return admission.admission(token, actor, project_id, admission_id)

    @router.get(ROOT + "/quarantine")
    def quarantine(project_id: str, product_id: str, source_connection_id: str,
                   authorization: str | None = Header(default=None)):
        token, actor = admission.actor(authorization)
        if not actor.get("is_admin"):
            raise HTTPException(403, detail="access_denied")
        admission.allowed(token, actor, project_id, product_id, [source_connection_id])
        visible = []
        for receipt in admission.sink.list_quarantine(actor["org_id"], project_id):
            session = admission.sink.upload_session(actor["org_id"], project_id, receipt["source_event_id"])
            if session is None:
                continue
            try:
                admission.allowed(token, actor, project_id, session[0]["product_id"], session[0]["sources"])
            except HTTPException:
                continue
            if session[0]["product_id"] == product_id and source_connection_id in session[0]["sources"]:
                visible.append(receipt)
        return visible

    return router
