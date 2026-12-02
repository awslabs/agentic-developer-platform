"""Conditional, recoverable publication of general admitted evidence datasets."""

import json
import io
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from pathlib import Path

import pyarrow.parquet as parquet
from jsonschema import Draft202012Validator

from .catalog import MAX_ADMISSIONS, digest, encoded


MANIFEST_SCHEMA = Draft202012Validator(json.loads(
    (Path(__file__).resolve().parents[1] / "schemas/dataset-manifest-v2.json").read_text()))
MAX_MANIFEST_BYTES = 1 << 20


class CapacityError(ValueError):
    pass


def prefix(sink, tenant_id, project_id, product_id):
    return ("datasets/v2/tenant={}/project={}/product={}/".format(
        sink._part(tenant_id), sink._part(project_id), sink._part(product_id)))


def document(storage, bucket, key):
    try:
        response = storage.get_object(Bucket=bucket, Key=key)
    except Exception as error:
        if getattr(error, "response", {}).get("Error", {}).get("Code") in ("NoSuchKey", "404"):
            return None, None
        raise
    content = response["Body"].read(MAX_MANIFEST_BYTES + 1)
    if len(content) > MAX_MANIFEST_BYTES:
        raise ValueError("dataset document exceeds limit")
    return json.loads(content), response["ETag"]


def put(storage, bucket, key, value, etag=None):
    storage.put_object(Bucket=bucket, Key=key, Body=encoded(value), ContentType="application/json",
                       **({"IfMatch": etag} if etag else {"IfNoneMatch": "*"}))


def store_dataset(storage, bucket, sink, *, content, manifest):
    contents = content if isinstance(content, dict) else {"evidence.parquet": content}
    expected = [{"name": "evidence.parquet", "sha256": digest(contents["evidence.parquet"]),
                 "size": len(contents["evidence.parquet"]), "row_count": manifest["row_count"]}]
    if "history" in manifest and "history.parquet" in contents:
        expected.append({"name": "history.parquet", "sha256": digest(contents["history.parquet"]),
                         "size": len(contents["history.parquet"]), "row_count": manifest["history"]["row_count"]})
    if (not MANIFEST_SCHEMA.is_valid(manifest) or manifest["objects"] != expected
            or set(contents) != {item["name"] for item in expected}
            or len(encoded(manifest)) > MAX_MANIFEST_BYTES):
        raise ValueError("dataset does not match manifest")
    version = digest(encoded(manifest))
    base = prefix(sink, manifest["tenant_id"], manifest["project_id"], manifest["product_id"])
    objects = [(base + f"versions/{version}/{name}", body, "application/vnd.apache.parquet")
               for name, body in contents.items()]
    objects.append((base + f"versions/{version}/manifest.json", encoded(manifest), "application/json"))
    for key, body, content_type in objects:
        try:
            storage.put_object(Bucket=bucket, Key=key, Body=body, ContentType=content_type,
                               IfNoneMatch="*")
        except Exception as error:
            if getattr(error, "response", {}).get("Error", {}).get("Code") not in ("PreconditionFailed", "412"):
                raise
        if storage.get_object(Bucket=bucket, Key=key)["Body"].read(len(body) + 1) != body:
            raise ValueError("immutable dataset object changed")
    return version


def verified_manifest(storage, bucket, sink, tenant_id, project_id, product_id, version, *, max_input_bytes=None):
    base = prefix(sink, tenant_id, project_id, product_id) + f"versions/{version}/"
    content = storage.get_object(Bucket=bucket, Key=base + "manifest.json")["Body"].read(MAX_MANIFEST_BYTES + 1)
    if len(content) > MAX_MANIFEST_BYTES or digest(content) != version:
        raise ValueError("pinned manifest digest mismatch")
    manifest = json.loads(content)
    if (not MANIFEST_SCHEMA.is_valid(manifest) or
            (manifest["tenant_id"], manifest["project_id"], manifest["product_id"]) !=
            (tenant_id, project_id, product_id)):
        raise ValueError("pinned dataset scope or schema mismatch")
    if max_input_bytes is not None and (len(manifest["inputs"]) > MAX_ADMISSIONS or
            sum(source["size"] for admitted in manifest["inputs"] for source in admitted["objects"]) > max_input_bytes):
        raise CapacityError("pinned input exceeds trace limit")
    expected = [("evidence.parquet", manifest["row_count"])]
    if "history" in manifest:
        expected.append(("history.parquet", manifest["history"]["row_count"]))
    if [(item["name"], item["row_count"]) for item in manifest["objects"]] != expected:
        raise ValueError("pinned dataset object declaration mismatch")
    for item in manifest["objects"]:
        if type(item["size"]) is not int or item["size"] <= 0 or item["size"] > 2 * 64 * 1024 * 1024:
            raise ValueError("pinned dataset object exceeds limit")
        content = storage.get_object(Bucket=bucket, Key=base + item["name"])["Body"].read(item["size"] + 1)
        if len(content) != item["size"] or digest(content) != item["sha256"]:
            raise ValueError("pinned dataset object digest mismatch")
        if parquet.read_metadata(io.BytesIO(content)).num_rows != item["row_count"]:
            raise ValueError("pinned dataset row count mismatch")
    def verify_admitted(admitted):
        admission_id = admitted["admission_id"]
        if (not isinstance(admission_id, str) or len(admission_id) != 64
                or any(character not in "0123456789abcdef" for character in admission_id)):
            raise ValueError("invalid pinned admission")
        for index, source in enumerate(admitted["objects"]):
            expected = sink._upload_prefix(tenant_id, project_id) + f"objects/{admission_id}/{index}"
            size = source["size"]
            if (source["key"] != expected or type(size) is not int or not 0 < size <= 64 * 1024 * 1024):
                raise ValueError("invalid pinned input key or size")
            body = storage.get_object(Bucket=bucket, Key=expected)["Body"].read(size + 1)
            if len(body) != size or digest(body) != source["sha256"]:
                raise ValueError("pinned input digest mismatch")
    with ThreadPoolExecutor(max_workers=min(8, max(1, len(manifest["inputs"])))) as executor:
        list(executor.map(verify_admitted, manifest["inputs"]))
    return manifest


def _finish(storage, bucket, key, expected):
    current, etag = document(storage, bucket, key)
    if current == {**expected, "state": "completed"}:
        return
    if current != expected:
        raise ValueError("pending publication changed")
    put(storage, bucket, key, {**expected, "state": "completed"}, etag)


def publish(storage, bucket, sink, *, manifest, authorize):
    if not callable(authorize) or not authorize(manifest):
        raise PermissionError("current dataset authority required")
    tenant_id, project_id, product_id = (manifest[name] for name in
                                         ("tenant_id", "project_id", "product_id"))
    version = digest(encoded(manifest))
    confirmed = verified_manifest(storage, bucket, sink, tenant_id, project_id, product_id, version)
    if confirmed != manifest:
        raise ValueError("dataset manifest changed")
    base = prefix(sink, tenant_id, project_id, product_id)
    pointer_key = base + "published.json"
    pending_key = base + "pending.json"
    pointer = {"schema_version": "dataset-pointer/2.0", "dataset_version": version,
               "generation": manifest["generation"], "manifest_sha256": version}
    current, current_etag = document(storage, bucket, pointer_key)
    if current is not None:
        if (current["generation"] > pointer["generation"] or
                current["generation"] == pointer["generation"] and
                current.get("dataset_version") == version):
            return current
        if current["generation"] == pointer["generation"]:
            raise ValueError("conflicting dataset generation")
    old_pending, pending_etag = document(storage, bucket, pending_key)
    if "history" in manifest:
        if (old_pending and old_pending.get("state") == "pending"
                and old_pending.get("pointer", {}).get("dataset_version") == version):
            candidate = old_pending["pointer"]
            if (any(candidate.get(field) != value for field, value in pointer.items())
                    or not isinstance(candidate.get("published_at"), str)
                    or not candidate["published_at"].endswith("Z")):
                raise ValueError("pending history pointer changed")
            pointer = candidate
        else:
            pointer["published_at"] = datetime.now(UTC).isoformat().replace("+00:00", "Z")
    pending = {"schema_version": "dataset-pending/2.0", "state": "pending", "pointer": pointer}
    if old_pending is not None and old_pending.get("state") == "pending" and old_pending != pending:
        raise ValueError("another dataset publication needs reconciliation")
    if old_pending != pending:
        put(storage, bucket, pending_key, pending, pending_etag)
    if not authorize(manifest):
        raise PermissionError("dataset authority changed")
    verified_manifest(storage, bucket, sink, tenant_id, project_id, product_id, version)
    try:
        storage.put_object(Bucket=bucket, Key=pointer_key, Body=encoded(pointer),
                           ContentType="application/json",
                           **({"IfMatch": current_etag} if current_etag else {"IfNoneMatch": "*"}))
    except Exception as error:
        if getattr(error, "response", {}).get("Error", {}).get("Code") not in (
                "PreconditionFailed", "412", "ConditionalRequestConflict", "409"):
            raise
        winner, _ = document(storage, bucket, pointer_key)
        if winner is None or winner["generation"] < pointer["generation"]:
            raise
        winner_manifest = verified_manifest(storage, bucket, sink, tenant_id, project_id,
                                            product_id, winner["dataset_version"])
        if winner_manifest["generation"] != winner["generation"]:
            raise ValueError("current dataset generation mismatch") from error
        if not authorize(winner_manifest):
            raise PermissionError("current dataset authority required") from error
        return winner
    visible, _ = document(storage, bucket, pointer_key)
    if visible != pointer:
        raise ValueError("dataset pointer readback mismatch")
    _finish(storage, bucket, pending_key, pending)
    return pointer


def reconcile(storage, bucket, sink, *, tenant_id, project_id, product_id, authorize):
    base = prefix(sink, tenant_id, project_id, product_id)
    pending_key = base + "pending.json"
    pending, _ = document(storage, bucket, pending_key)
    if pending is None or pending.get("state") == "completed":
        return None
    pointer = pending.get("pointer", {})
    version = pointer.get("dataset_version")
    if (pending.get("schema_version") != "dataset-pending/2.0" or pending.get("state") != "pending"
            or not isinstance(version, str) or len(version) != 64
            or any(character not in "0123456789abcdef" for character in version)
            or pointer.get("manifest_sha256") != version or pointer.get("schema_version") != "dataset-pointer/2.0"):
        raise ValueError("invalid pending dataset publication")
    manifest = verified_manifest(storage, bucket, sink, tenant_id, project_id, product_id, version)
    if manifest["generation"] != pointer.get("generation"):
        raise ValueError("pending dataset generation mismatch")
    current, _ = document(storage, bucket, base + "published.json")
    if (current and current["generation"] >= pointer["generation"]
            and current["dataset_version"] != version):
        winner = verified_manifest(storage, bucket, sink, tenant_id, project_id,
                                   product_id, current["dataset_version"])
        if winner["generation"] != current["generation"]:
            raise ValueError("current dataset generation mismatch")
        if not authorize(winner):
            raise PermissionError("current dataset authority required")
        _finish(storage, bucket, pending_key, pending)
        return current
    result = publish(storage, bucket, sink, manifest=manifest, authorize=authorize)
    _finish(storage, bucket, pending_key, pending)
    return result
