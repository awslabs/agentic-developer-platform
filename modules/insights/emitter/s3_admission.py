"""Shared conditional evidence storage for native registry and later admissions."""

import hashlib
import json
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import quote

from botocore.exceptions import ClientError


def _missing(error):
    return error.response["Error"]["Code"] in ("NoSuchKey", "404", "NotFound")


def _raced(error):
    return error.response["Error"]["Code"] in ("PreconditionFailed", "412", "ConditionalRequestConflict", "409")


class UploadTerminalError(RuntimeError):
    def __init__(self, state):
        super().__init__(state)
        self.state = state


class S3Admission:
    def __init__(self, client, bucket, kms_key_id):
        self.client = client
        self.bucket = bucket
        self.kms_key_id = kms_key_id

    @staticmethod
    def _part(value):
        if not isinstance(value, str) or not value or value in (".", ".."):
            raise ValueError("invalid evidence scope")
        return quote(value, safe="")

    def _prefix(self, tenant_id, project_id):
        return "registry/v1/tenant={}/project={}/".format(self._part(tenant_id), self._part(project_id))

    def _read(self, key):
        try:
            result = self.client.get_object(Bucket=self.bucket, Key=key)
        except ClientError as error:
            if _missing(error):
                return None
            raise
        return json.loads(result["Body"].read()), result["ETag"]

    def _put(self, key, data, **condition):
        return self.client.put_object(
            Bucket=self.bucket, Key=key, Body=json.dumps(data, sort_keys=True, separators=(",", ":")).encode(),
            ContentType="application/json", ServerSideEncryption="aws:kms", SSEKMSKeyId=self.kms_key_id,
            **condition,
        )

    def _fact_key(self, fact):
        prefix = self._prefix(fact["tenant_id"], fact["project_id"])
        return (prefix + "facts/source={}/schema={}/mapping={}/{}.json".format(
            self._part(fact["source_connection_id"]), self._part(fact["schema_version"]),
            self._part(fact["mapping_version"]), self._part(fact["normalized_revision"])))

    def admit(self, normalized_revision, fact):
        if normalized_revision != fact["normalized_revision"]:
            raise ValueError("fact identity mismatch")
        key = self._fact_key(fact)
        try:
            self._put(key, fact, IfNoneMatch="*")
            return None
        except ClientError as error:
            if not _raced(error):
                raise
        existing = self._read(key)
        if existing is None:
            raise RuntimeError("conditional fact write not visible; retry")
        return existing[0]

    def existing_fact(self, fact):
        result = self._read(self._fact_key(fact))
        return result[0] if result else None

    def read_fact(self, tenant_id, project_id, source, mapping, revision):
        prefix = self._prefix(tenant_id, project_id)
        visible = False
        for page in self.client.get_paginator("list_objects_v2").paginate(Bucket=self.bucket,
                                                                            Prefix=prefix + "manifests/"):
            for item in page.get("Contents", []):
                manifest = self._read(item["Key"])
                if manifest and revision in manifest[0]["facts"]:
                    visible = True
                    break
            if visible:
                break
        if not visible:
            return None
        key = self._prefix(tenant_id, project_id) + "facts/source={}/schema=registry%2F1.0/mapping={}/{}.json".format(
            self._part(source), self._part(mapping), self._part(revision))
        result = self._read(key)
        return result[0] if result else None

    def commit_batch(self, tenant_id, project_id, source, batch_id, facts):
        for fact in facts:
            if (fact["tenant_id"], fact["project_id"], fact["source_connection_id"]) != (
                    tenant_id, project_id, source):
                raise ValueError("batch fact outside source scope")
            stored = self._read(self._fact_key(fact))
            if stored is None or stored[0] != fact:
                raise ValueError("batch fact not committed")
        identity = json.dumps([source, batch_id], separators=(",", ":")).encode()
        key = (self._prefix(tenant_id, project_id) + "manifests/source={}/{}.json".format(
            self._part(source), hashlib.sha256(identity).hexdigest()))
        manifest = {"source": source, "batch_id": batch_id,
                    "facts": sorted(fact["normalized_revision"] for fact in facts)}
        try:
            self._put(key, manifest, IfNoneMatch="*")
        except ClientError as error:
            if not _raced(error):
                raise
            existing = self._read(key)
            if existing is None or existing[0] != manifest:
                self.quarantine({"tenant_id": tenant_id, "project_id": project_id,
                                 "source_event_id": batch_id, "reason": "conflicting_batch_manifest"})
                raise ValueError("conflicting batch manifest") from error

    def quarantine(self, reason):
        prefix = self._prefix(reason["tenant_id"], reason["project_id"])
        encoded = json.dumps(reason, sort_keys=True, separators=(",", ":")).encode()
        digest = hashlib.sha256(encoded).hexdigest()
        key = prefix + "quarantine/{}.json".format(digest)
        try:
            self._put(key, reason, IfNoneMatch="*")
        except ClientError as error:
            if not _raced(error):
                raise
            existing = self._read(key)
            if existing is None or existing[0] != reason:
                raise RuntimeError("quarantine collision") from error

    def list_quarantine(self, tenant_id, project_id):
        prefix = self._prefix(tenant_id, project_id) + "quarantine/"
        items = []
        paginator = self.client.get_paginator("list_objects_v2")
        for page in paginator.paginate(Bucket=self.bucket, Prefix=prefix):
            for item in page.get("Contents", []):
                result = self._read(item["Key"])
                if result is not None:
                    items.append(result[0])
        return items

    def checkpoint(self, tenant_id, project_id, source, product_id):
        key = self._prefix(tenant_id, project_id) + "cursors/{}/{}.json".format(
            self._part(source), self._part(product_id))
        result = self._read(key)
        return (result[0], result[1]) if result else (None, None)

    def advance(self, tenant_id, project_id, source, product_id, cursor, previous):
        key = self._prefix(tenant_id, project_id) + "cursors/{}/{}.json".format(
            self._part(source), self._part(product_id))
        try:
            self._put(key, {"cursor": cursor}, **({"IfMatch": previous} if previous else {"IfNoneMatch": "*"}))
            return True
        except ClientError as error:
            if not _raced(error):
                raise
            return False

    def _upload_prefix(self, tenant_id, project_id):
        return self._prefix(tenant_id, project_id) + "uploads/"

    def upload_session(self, tenant_id, project_id, session_id):
        return self._read(self._upload_prefix(tenant_id, project_id) +
                          "sessions/{}.json".format(self._part(session_id)))

    def create_upload_session(self, session):
        key = self._upload_prefix(session["tenant_id"], session["project_id"]) + \
            "sessions/{}.json".format(self._part(session["session_id"]))
        try:
            self._put(key, session, IfNoneMatch="*")
            return session
        except ClientError as error:
            if not _raced(error):
                raise
        existing = self._read(key)
        if existing is None or existing[0]["declaration_digest"] != session["declaration_digest"]:
            raise ValueError("conflicting session idempotency key")
        return existing[0]

    def upload_object(self, session, index, data):
        key = self._upload_prefix(session["tenant_id"], session["project_id"]) + \
            "staging/{}/{}".format(self._part(session["session_id"]), index)
        try:
            self.client.put_object(Bucket=self.bucket, Key=key, Body=data,
                                   ServerSideEncryption="aws:kms", SSEKMSKeyId=self.kms_key_id,
                                   IfNoneMatch="*")
        except ClientError as error:
            if not _raced(error):
                raise
            if self.read_upload_object(session, index) != data:
                raise ValueError("conflicting upload bytes") from error

    def read_upload_object(self, session, index, max_bytes=None):
        key = self._upload_prefix(session["tenant_id"], session["project_id"]) + \
            "staging/{}/{}".format(self._part(session["session_id"]), index)
        try:
            return self.client.get_object(Bucket=self.bucket, Key=key)["Body"].read(
                max_bytes + 1 if max_bytes is not None else -1)
        except ClientError as error:
            if _missing(error):
                return None
            raise

    def read_sealed_upload_object(self, session, index, max_bytes):
        key = self._upload_prefix(session["tenant_id"], session["project_id"]) + \
            "objects/{}/{}".format(self._part(session["session_id"]), index)
        try:
            return self.client.get_object(Bucket=self.bucket, Key=key)["Body"].read(max_bytes + 1)
        except ClientError as error:
            if _missing(error):
                return None
            raise

    def upload_manifest(self, tenant_id, project_id, session_id):
        prefix = self._upload_prefix(tenant_id, project_id)
        manifest = self._read(prefix + "manifests/{}.json".format(self._part(session_id)))
        if manifest:
            return manifest
        state = self._read(prefix + "states/{}.json".format(self._part(session_id)))
        if state and state[0]["state"] == "admitted" and "manifest" in state[0]:
            return state[0]["manifest"], state[1]
        return None

    def commit_upload(self, session, manifest):
        prefix = self._upload_prefix(session["tenant_id"], session["project_id"])
        key = prefix + "manifests/{}.json".format(self._part(session["session_id"]))
        published = self._read(key)
        if published:
            if published[0] != manifest:
                raise ValueError("conflicting upload manifest")
            self._index_committed_upload(session, manifest)
            return False
        state_key = prefix + "states/{}.json".format(self._part(session["session_id"]))
        first = False
        for _ in range(3):
            existing = self._read(state_key)
            if existing and existing[0]["state"] in ("revoked", "expired", "quarantined"):
                raise UploadTerminalError(existing[0]["state"])
            if existing and existing[0]["state"] == "admitted":
                if existing[0].get("manifest") != manifest:
                    raise ValueError("conflicting upload manifest")
                break
            try:
                self._put(state_key, {"state": "admitted", "manifest": manifest},
                          **({"IfMatch": existing[1]} if existing else {"IfNoneMatch": "*"}))
                first = True
                break
            except ClientError as error:
                if not _raced(error):
                    raise
        else:
            raise RuntimeError("upload commit raced; retry")
        try:
            self._put(key, manifest, IfNoneMatch="*")
        except ClientError as error:
            if not _raced(error):
                raise
            existing = self._read(key)
            if existing is None or existing[0] != manifest:
                raise ValueError("conflicting upload manifest")
        self._index_committed_upload(session, manifest)
        return first

    def _index_committed_upload(self, session, manifest):
        tenant_id, project_id = session["tenant_id"], session["project_id"]
        admission_id = session["session_id"]
        committed = self.upload_manifest(tenant_id, project_id, admission_id)
        if (committed is None or committed[0] != manifest
                or (manifest["tenant_id"], manifest["project_id"], manifest["receipt"]["admission_id"]) !=
                (tenant_id, project_id, admission_id)):
            raise ValueError("index requires committed admission")
        key = (self._upload_prefix(tenant_id, project_id) + "pending/product={}/{}.json".format(
            self._part(session["product_id"]), self._part(admission_id)))
        data = {"admission_id": admission_id, "product_id": session["product_id"],
                "manifest_sha256": hashlib.sha256(json.dumps(
                    manifest, sort_keys=True, separators=(",", ":")).encode()).hexdigest()}
        try:
            self._put(key, data, IfNoneMatch="*")
        except ClientError as error:
            if not _raced(error):
                raise
            existing = self._read(key)
            if existing is None or existing[0] != data:
                raise ValueError("conflicting committed admission index") from error

    def _admission_page(self, prefix, limit, token):
        if type(limit) is not int or not 0 < limit <= 100:
            raise ValueError("invalid admission page limit")
        if token is not None and (not isinstance(token, str) or not token):
            raise ValueError("invalid admission page cursor")
        page = self.client.list_objects_v2(Bucket=self.bucket, Prefix=prefix, MaxKeys=limit,
                                           **({"ContinuationToken": token} if token else {}))
        return page.get("Contents", []), page.get("NextContinuationToken")

    def repair_committed_index(self, tenant_id, project_id, product_id, *, cursor=None, limit=100):
        if cursor is not None and (not isinstance(cursor, dict)
                                   or cursor.get("phase") not in ("manifests", "states")
                                   or set(cursor) != {"phase", "token"}):
            raise ValueError("invalid repair cursor")
        phase = cursor["phase"] if cursor else "manifests"
        prefix = self._upload_prefix(tenant_id, project_id)
        entries, next_token = self._admission_page(prefix + phase + "/", limit,
                                                    cursor["token"] if cursor else None)
        for entry in entries:
            key = entry["Key"]
            if not key.endswith(".json"):
                continue
            admission_id = key.rsplit("/", 1)[-1][:-5]
            session = self.upload_session(tenant_id, project_id, admission_id)
            if session is None or session[0]["product_id"] != product_id:
                continue
            committed = self.upload_manifest(tenant_id, project_id, admission_id)
            if committed:
                self._index_committed_upload(session[0], committed[0])
        if next_token:
            return {"phase": phase, "token": next_token}
        return {"phase": "states", "token": None} if phase == "manifests" else None

    def repair_pending_admissions(self, tenant_id, project_id, product_id, *, limit=100):
        key = self._upload_prefix(tenant_id, project_id) + "repair/product={}.json".format(
            self._part(product_id))
        checkpoint = self._read(key)
        cursor = self.repair_committed_index(
            tenant_id, project_id, product_id,
            cursor=checkpoint[0]["cursor"] if checkpoint else None, limit=limit)
        data = {"cursor": cursor, "generation": checkpoint[0]["generation"] + 1 if checkpoint else 1}
        try:
            self._put(key, data, **({"IfMatch": checkpoint[1]} if checkpoint else {"IfNoneMatch": "*"}))
        except ClientError as error:
            if not _raced(error):
                raise
            return None
        return cursor

    def list_committed_admissions(self, tenant_id, project_id, product_id, *, cursor=None, limit=100):
        prefix = (self._upload_prefix(tenant_id, project_id) + "pending/product={}/".format(
            self._part(product_id)))
        entries, next_token = self._admission_page(prefix, limit, cursor)
        def validate_entry(entry):
            indexed = self._read(entry["Key"])
            if indexed is None:
                raise ValueError("committed admission index disappeared")
            record = indexed[0]
            admission_id = record["admission_id"]
            session = self.upload_session(tenant_id, project_id, admission_id)
            committed = self.upload_manifest(tenant_id, project_id, admission_id)
            if (entry["Key"] != prefix + self._part(admission_id) + ".json"
                    or session is None or session[0]["product_id"] != product_id or committed is None
                    or record != {"admission_id": admission_id, "product_id": product_id,
                                  "manifest_sha256": hashlib.sha256(json.dumps(
                                      committed[0], sort_keys=True, separators=(",", ":")).encode()).hexdigest()}):
                raise ValueError("committed admission index does not match manifest")
            return admission_id
        # Verify independent immutable entries concurrently, retaining the S3
        # page order and failing the entire page if any entry is invalid.
        with ThreadPoolExecutor(max_workers=8) as executor:
            admissions = list(executor.map(validate_entry, entries))
        return admissions, next_token

    def seal_upload_object(self, session, index, data):
        key = self._upload_prefix(session["tenant_id"], session["project_id"]) + \
            "objects/{}/{}".format(self._part(session["session_id"]), index)
        try:
            self.client.put_object(Bucket=self.bucket, Key=key, Body=data,
                                   ServerSideEncryption="aws:kms", SSEKMSKeyId=self.kms_key_id,
                                   IfNoneMatch="*")
        except ClientError as error:
            if not _raced(error):
                raise
            stored = self.client.get_object(Bucket=self.bucket, Key=key)["Body"].read(len(data) + 1)
            if stored != data:
                raise ValueError("conflicting sealed object") from error
        return key

    def discard_staging(self, session):
        for index in range(len(session["objects"])):
            key = self._upload_prefix(session["tenant_id"], session["project_id"]) + \
                "staging/{}/{}".format(self._part(session["session_id"]), index)
            self.client.delete_object(Bucket=self.bucket, Key=key)

    def upload_state(self, session):
        key = self._upload_prefix(session["tenant_id"], session["project_id"]) + \
            "states/{}.json".format(self._part(session["session_id"]))
        result = self._read(key)
        return result[0]["state"] if result else "created"

    def set_upload_state(self, session, state):
        key = self._upload_prefix(session["tenant_id"], session["project_id"]) + \
            "states/{}.json".format(self._part(session["session_id"]))
        for _ in range(3):
            existing = self._read(key)
            if existing and existing[0]["state"] in ("admitted", "revoked", "expired", "quarantined"):
                return
            try:
                self._put(key, {"state": state}, **({"IfMatch": existing[1]} if existing else {"IfNoneMatch": "*"}))
                return
            except ClientError as error:
                if not _raced(error):
                    raise
        raise RuntimeError("upload state raced; retry")


class S3UsageSink:
    """Project/stream-scoped usage records and cursor in the shared admission bucket."""

    def __init__(self, admission, tenant_id, project_id, product_id, *, source_stream="project"):
        if source_stream == "project" and project_id and product_id:
            prefix = admission._prefix(tenant_id, project_id)
        elif source_stream == "tenant-reconciliation" and project_id is None and product_id is None:
            prefix = "registry/v1/tenant={}/tenant-reconciliation/".format(admission._part(tenant_id))
        else:
            raise ValueError("invalid usage sink scope")
        self.admission = admission
        self.tenant_id = tenant_id
        self.project_id = project_id
        self.source_stream = source_stream
        self.prefix = prefix + "usage/{}/".format(source_stream) + (
            "product={}/".format(admission._part(product_id)) if product_id else "")

    def _key(self, revision):
        if not isinstance(revision, str) or len(revision) != 64 or any(
                character not in "0123456789abcdef" for character in revision):
            raise ValueError("invalid usage revision")
        return self.prefix + "facts/{}.json".format(revision)

    def admit(self, revision, record):
        line = record["line"]
        if (line["tenant_id"], line["project_id"]) != (self.tenant_id, self.project_id):
            raise ValueError("usage record outside sink scope")
        key = self._key(revision)
        digest = hashlib.sha256(json.dumps(record, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
        try:
            self.admission._put(key, record, IfNoneMatch="*")
        except ClientError as error:
            if not _raced(error):
                raise
            existing = self.admission._read(key)
            if existing is None:
                raise RuntimeError("usage write not visible; retry") from error
            if existing[0] != record:
                self.admission.quarantine({"tenant_id": self.tenant_id,
                                            "project_id": self.project_id or "tenant-reconciliation",
                                            "source_event_id": line["source_event_id"],
                                            "reason": "conflicting_usage_revision"})
                raise ValueError("conflicting immutable usage revision") from error
        return digest

    def readback(self, revision, receipt):
        existing = self.admission._read(self._key(revision))
        if existing is None:
            return None
        digest = hashlib.sha256(json.dumps(existing[0], sort_keys=True, separators=(",", ":")).encode()).hexdigest()
        return existing[0] if digest == receipt else None

    def checkpoint(self):
        result = self.admission._read(self.prefix + "cursor.json")
        return (result[0]["cursor"], result[1]) if result else (None, None)

    def advance(self, cursor, previous):
        try:
            self.admission._put(self.prefix + "cursor.json", {"cursor": cursor},
                                **({"IfMatch": previous} if previous else {"IfNoneMatch": "*"}))
            return True
        except ClientError as error:
            if not _raced(error):
                raise
            return False
