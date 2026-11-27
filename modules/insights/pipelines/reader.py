"""Read only sealed, manifest-listed pipeline objects for a scoped viewer."""

import base64
from datetime import datetime, timedelta, timezone
import hashlib
import hmac
import io
import json
import multiprocessing
from multiprocessing.connection import wait
import os
import re
import resource
import threading
import time

import pyarrow as arrow
import pyarrow.parquet as parquet

from insights.pipelines.publisher import MAX_MANIFEST_BYTES, selection_prefix, utc_timestamp, validate_source_bindings


MAX_SCAN_BYTES = 256 * 1024 * 1024
MAX_WORKER_BYTES = 512 * 1024 * 1024
QUERY_DEADLINE_SECONDS = 30
MAX_RESPONSE_BYTES = 1 << 20
MAX_PAGE_ROWS = 100
IDENTIFIER = re.compile(r"[A-Za-z0-9_-]{1,255}\Z")
DIGEST = re.compile(r"[0-9a-f]{64}\Z")
READ_SLOTS = threading.BoundedSemaphore(2)


def query_limits():
    ceilings = {
        "scan": ("INSIGHTS_PIPELINE_QUERY_MAX_SCAN_BYTES", MAX_SCAN_BYTES),
        "memory": ("INSIGHTS_PIPELINE_QUERY_MAX_MEMORY_BYTES", MAX_WORKER_BYTES),
        "timeout": ("INSIGHTS_PIPELINE_QUERY_TIMEOUT_SECONDS", QUERY_DEADLINE_SECONDS),
    }
    limits = {}
    for purpose, (name, ceiling) in ceilings.items():
        value = os.environ.get(name, str(ceiling))
        if not re.fullmatch(r"[1-9][0-9]*", value) or int(value) > ceiling:
            raise ValueError(f"invalid {name}")
        limits[purpose] = int(value)
    return limits


class ReadError(Exception):
    def __init__(self, status, code):
        self.status = status
        self.code = code
        super().__init__(code)


def _instant(value):
    try:
        if not isinstance(value, str) or not re.fullmatch(
            r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?Z", value
        ):
            raise ValueError
        instant = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if instant.tzinfo != timezone.utc:
            raise ValueError
        return instant
    except ValueError:
        raise ReadError(422, "invalid_request") from None


def _document(storage, bucket, key, limit, *, optional=False):
    try:
        body = storage.get_object(Bucket=bucket, Key=key)["Body"].read(limit + 1)
    except Exception as error:
        if optional and getattr(error, "response", {}).get("Error", {}).get("Code") in (
            "NoSuchKey",
            "404",
        ):
            return None
        raise ReadError(409, "snapshot_incomplete") from error
    if len(body) > limit:
        raise ReadError(422, "query_limit")
    return body


class PipelineReader:
    def __init__(self, storage, bucket, cursor_secret):
        self.limits = query_limits()
        if not cursor_secret or not bucket:
            raise ValueError("reader requires a bucket and signing secret")
        self.storage = storage
        self.bucket = bucket
        self.secret = cursor_secret.encode()

    def _cursor(self, position, scope):
        payload = (
            base64.urlsafe_b64encode(
                json.dumps(position, separators=(",", ":")).encode()
            )
            .decode()
            .rstrip("=")
        )
        signature = hmac.new(
            self.secret,
            (payload + json.dumps(scope, separators=(",", ":"))).encode(),
            hashlib.sha256,
        ).hexdigest()
        return payload + "." + signature

    def _position(self, cursor, scope):
        if cursor is None:
            return 0
        if not isinstance(cursor, str) or len(cursor) > 512:
            raise ReadError(422, "invalid_request")
        try:
            payload, signature = cursor.split(".")
            expected = hmac.new(
                self.secret,
                (payload + json.dumps(scope, separators=(",", ":"))).encode(),
                hashlib.sha256,
            ).hexdigest()
            if not hmac.compare_digest(expected, signature):
                raise ReadError(409, "cursor_invalidated")
            position = json.loads(
                base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4))
            )
            if type(position) is not int or position < 0:
                raise ValueError
            return position
        except (ValueError, TypeError, UnicodeError):
            raise ReadError(422, "invalid_request") from None

    def read(
        self,
        *,
        tenant_id,
        viewer_id,
        product_id,
        project_id,
        sources,
        start,
        end,
        authorized,
        limit=25,
        cursor=None,
    ):
        if (
            any(
                not isinstance(value, str) or not IDENTIFIER.fullmatch(value)
                for value in (tenant_id, viewer_id, product_id, project_id)
            )
            or not isinstance(sources, (list, tuple))
            or not 1 <= len(sources) <= 20
            or any(not isinstance(source, str) for source in sources)
            or len(sources) != len(set(sources))
            or type(limit) is not int
            or not 1 <= limit <= MAX_PAGE_ROWS
        ):
            raise ReadError(422, "invalid_request")
        lower, upper = _instant(start), _instant(end)
        if not lower < upper <= lower + timedelta(days=30):
            raise ReadError(422, "invalid_request")

        def require_access():
            if not authorized():
                raise ReadError(404, "not_found")

        require_access()
        if os.environ.get("INSIGHTS_PIPELINE_ENABLED", "true") != "true":
            raise ReadError(503, "feature_disabled")
        prefix = f"pipelines/v1/{tenant_id}/{project_id}/"
        pointer_bytes = _document(
            self.storage, self.bucket, selection_prefix(tenant_id, project_id, sources) + "published.json", 8192, optional=True
        )
        if pointer_bytes is None:
            pointer_bytes = _document(
                self.storage, self.bucket, prefix + "published.json", 8192, optional=True
            )
        if pointer_bytes is None:
            raise ReadError(503, "dataset_unavailable")
        try:
            pointer = json.loads(pointer_bytes)
            version = pointer["dataset_version"]
            if (
                pointer["schema_version"] != "pipeline-pointer/1.0"
                or not DIGEST.fullmatch(version)
                or pointer["manifest_sha256"] != version
                or sorted(pointer["sources"]) != sorted(sources)
            ):
                raise ValueError
            refresh = pointer.get("refresh")
            if refresh is not None and (
                not isinstance(refresh, dict)
                or set(refresh) != {"state", "content_digest", "reason"}
                or refresh["state"] not in ("pending", "failed", "published")
                or refresh["content_digest"] is not None
                and (not isinstance(refresh["content_digest"], str) or not DIGEST.fullmatch(refresh["content_digest"]))
                or refresh["reason"] is not None
                and (not isinstance(refresh["reason"], str) or not re.fullmatch(r"[a-z_]{1,64}", refresh["reason"]))
            ):
                raise ValueError
        except (ValueError, KeyError, TypeError):
            raise ReadError(409, "snapshot_incomplete") from None
        scope = [
            "pipeline-history/1.0",
            tenant_id,
            viewer_id,
            product_id,
            project_id,
            sorted(sources),
            start,
            end,
            limit,
            version,
        ]
        position = self._position(cursor, scope)
        manifest_bytes = _document(
            self.storage,
            self.bucket,
            prefix + f"datasets/{version}/manifest.json",
            MAX_MANIFEST_BYTES,
        )
        try:
            manifest = json.loads(manifest_bytes)
            objects = manifest["objects"]
            if (
                hashlib.sha256(manifest_bytes).hexdigest() != version
                or manifest["schema_version"] != "pipeline-history/1.0"
                or (manifest["tenant_id"], manifest["project_id"])
                != (tenant_id, project_id)
                or sorted(manifest["sources"]) != sorted(sources)
                or len(objects) != 1
                or objects[0]["name"] != "pipelines.parquet"
                or not DIGEST.fullmatch(objects[0]["sha256"])
                or objects[0]["size"] < 1
            ):
                raise ValueError
            if "source_bindings" in manifest:
                validate_source_bindings(manifest["source_bindings"], sources)
        except (ValueError, KeyError, TypeError):
            raise ReadError(409, "snapshot_incomplete") from None
        if objects[0]["size"] > self.limits["scan"]:
            raise ReadError(422, "query_limit")
        stored = _document(
            self.storage,
            self.bucket,
            prefix + f"datasets/{version}/pipelines.parquet",
            objects[0]["size"],
        )
        if (
            len(stored) != objects[0]["size"]
            or hashlib.sha256(stored).hexdigest() != objects[0]["sha256"]
        ):
            raise ReadError(409, "snapshot_incomplete")
        try:
            table = parquet.read_table(io.BytesIO(stored), use_threads=False)
            if (
                table.num_rows != manifest["row_count"]
                or table.num_rows != objects[0]["row_count"]
            ):
                raise ValueError
            rows = table.to_pylist()
            selected_sources = {
                (source["Tool"], source["ConnectionID"], source["Scope"])
                for source in map(json.loads, sources)
            }
            if any(
                (row["tenant_id"], row["project_id"]) != (tenant_id, project_id)
                or (row["provider"], row["connection_id"], row["scope"]) not in selected_sources
                for row in rows
            ):
                raise ValueError
            entries = []
            for row in rows:
                normalized = json.loads(row["normalized_json"])
                started = normalized.get("StartedDate")
                if started is not None:
                    try:
                        started_at = _instant(started)
                    except ReadError as error:
                        raise ValueError("invalid published start time") from error
                    if not lower <= started_at < upper:
                        continue
                entries.append(
                    {
                        "provider": row["provider"],
                        "source_name": normalized.get("Name") or None,
                        "native_id": row["native_id"],
                        "url": normalized.get("Url") or None,
                        "started_at": started,
                        "finished_at": normalized.get("FinishedDate"),
                        "duration_seconds": normalized.get("DurationSec"),
                        "status": row["status"],
                        "result": row["result"],
                        "original_status": row["original_status"],
                        "original_result": row["original_result"],
                        "source_ref": {
                            "tenant_id": tenant_id,
                            "project_id": project_id,
                            "source_connection_id": row["connection_id"],
                            "record_type": "cicd_pipelines",
                            "record_id": row["native_id"],
                            "record_revision": row["source_revision"],
                        },
                    }
                )
                if row["provider"] == "github":
                    _, run_id, run_attempt = row["native_id"].rsplit(":", 2)
                    if not run_id.isdecimal() or not run_attempt.isdecimal() or int(run_attempt) not in range(1, 6):
                        raise ValueError("invalid GitHub attempt identity")
                    entries[-1]["source_ref"].update(run_id=run_id, run_attempt=int(run_attempt))
                    api_url = entries[-1]["url"]
                    if api_url is not None:
                        match = re.fullmatch(
                            rf"https://api\.github\.com/repos/([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)/actions/runs/{run_id}(?:/attempts/{run_attempt})?", api_url
                        )
                        if not match:
                            raise ValueError("GitHub run URL does not match attempt provenance")
                        entries[-1]["url"] = (
                            f"https://github.com/{match.group(1)}/actions/runs/{run_id}/attempts/{run_attempt}"
                        )
            entries.sort(
                key=lambda item: (
                    item["provider"],
                    item["source_ref"]["source_connection_id"],
                    item["native_id"],
                )
            )
            entries.sort(
                key=lambda item: _instant(item["started_at"]).timestamp()
                if item["started_at"]
                else float("-inf"),
                reverse=True,
            )
            if position > len(entries):
                raise ReadError(409, "cursor_invalidated")
            selected = entries[position : position + limit]
            coverage_window = manifest["window"]
            if not isinstance(coverage_window, dict) or set(coverage_window) != {"start", "end"}:
                raise ValueError
            try:
                covered = _instant(utc_timestamp(coverage_window["start"])) <= lower and upper <= _instant(utc_timestamp(coverage_window["end"]))
            except ReadError as error:
                raise ValueError("invalid published window") from error
            reasons = [] if covered else ["window_not_covered"]
            if refresh is not None and refresh["state"] in ("pending", "failed"):
                reasons.append("refresh_" + refresh["state"])
            response = {
                "schema_version": "pipeline-history/1.0",
                "product_id": product_id,
                "project_id": project_id,
                "dataset_version": version,
                "as_of": manifest["observed_at"],
                "window": {"start": start, "end": end},
                "coverage": {
                    "status": "incomplete" if not covered else "stale" if reasons else "complete",
                    "reasons": reasons,
                    "sources": sorted(sources),
                    "refresh": refresh,
                },
                "items": selected,
                "next_cursor": self._cursor(position + limit, scope)
                if position + limit < len(entries)
                else None,
            }
            if "source_bindings" in manifest:
                response["coverage"]["source_bindings"] = manifest["source_bindings"]
                response["coverage"]["input_receipts"] = [
                    {"batch_id": batch["batch_id"], "content_digest": batch["manifest_sha256"]}
                    for batch in manifest["batches"]
                ]
            if (
                len(json.dumps(response, separators=(",", ":")).encode())
                > MAX_RESPONSE_BYTES
            ):
                raise ReadError(422, "query_limit")
        except (ValueError, KeyError, TypeError, OSError) as error:
            raise ReadError(409, "snapshot_incomplete") from error
        require_access()
        return response


def _child_read(channel, storage, bucket, secret, parameters, read_function=None):
    try:
        limits = query_limits()
        arrow.set_cpu_count(1)
        arrow.set_io_thread_count(1)
        resource.setrlimit(resource.RLIMIT_AS, (limits["memory"], limits["memory"]))
        resource.setrlimit(
            resource.RLIMIT_CPU, (limits["timeout"], limits["timeout"])
        )
        if storage is None:
            import boto3

            storage = boto3.client("s3", region_name=os.environ["AWS_REGION"])
        if read_function is None:
            result = PipelineReader(storage, bucket, secret).read(
                **parameters, authorized=lambda: True
            )
        else:
            result = read_function(storage, bucket, secret, parameters)
        channel.send((200, result))
    except ReadError as error:
        channel.send((error.status, error.code))
    except MemoryError:
        channel.send((503, "reader_memory"))
    except (OSError, RuntimeError):
        channel.send((503, "reader_unavailable"))
    finally:
        channel.close()


def run_isolated(
    storage, bucket, secret, parameters, *, deadline=QUERY_DEADLINE_SECONDS,
    expires_at=None, cancelled=None, read_function=None
):
    expires_at = min(
        expires_at if expires_at is not None else float("inf"),
        time.monotonic() + min(deadline, query_limits()["timeout"]),
    )
    if time.monotonic() >= expires_at or cancelled is not None and cancelled.is_set():
        raise ReadError(503, "reader_deadline")
    if not READ_SLOTS.acquire(blocking=False):
        raise ReadError(429, "worker_capacity")
    receiver = sender = process = None
    try:
        context = multiprocessing.get_context("spawn")
        receiver, sender = context.Pipe(duplex=False)
        if getattr(storage.__class__, "__module__", "").startswith("botocore."):
            storage = None
        process = context.Process(
            target=_child_read, args=(sender, storage, bucket, secret, parameters, read_function)
        )
        process.start()
        sender.close()
        while True:
            remaining = expires_at - time.monotonic()
            if remaining <= 0 or cancelled is not None and cancelled.is_set():
                raise ReadError(503, "reader_deadline")
            ready = wait([receiver, process.sentinel], timeout=min(remaining, 0.05))
            if ready:
                break
        if time.monotonic() >= expires_at or cancelled is not None and cancelled.is_set():
            raise ReadError(503, "reader_deadline")
        if receiver in ready and receiver.poll():
            try:
                status, result = receiver.recv()
            except EOFError:
                raise ReadError(503, "reader_unavailable") from None
            if status != 200:
                raise ReadError(status, result)
            return result
        if process.sentinel in ready:
            raise ReadError(503, "reader_unavailable")
        raise ReadError(503, "reader_deadline")
    except (OSError, RuntimeError, TypeError) as error:
        raise ReadError(503, "reader_unavailable") from error
    finally:
        if process is not None:
            if process.is_alive():
                process.kill()
            process.join(timeout=1)
        if receiver is not None:
            receiver.close()
        if sender is not None:
            sender.close()
        READ_SLOTS.release()
