"""Shared conditional evidence storage for native registry and later admissions."""

import hashlib
import json
from urllib.parse import quote

from botocore.exceptions import ClientError


def _missing(error):
    return error.response["Error"]["Code"] in ("NoSuchKey", "404", "NotFound")


def _raced(error):
    return error.response["Error"]["Code"] in ("PreconditionFailed", "412", "ConditionalRequestConflict", "409")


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
