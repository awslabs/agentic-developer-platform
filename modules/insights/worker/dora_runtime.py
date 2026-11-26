"""Read DORA measures from a sealed publication with current repository access."""

import io
import json
import re
import time
from datetime import UTC, datetime

import pyarrow.parquet as parquet
from fastapi import APIRouter, Header, HTTPException, Response
from insights.datasets import catalog, dora, publisher


def dora_router(authority, sink, *, enabled, clock=time.monotonic):
    router = APIRouter()

    @router.get("/internal/v2/dora")
    def read_dora(tenant_id: str, project_id: str, product_id: str, source_connection_id: str,
                  source_system: str, source_scope: str, environment: str, start: str, end: str,
                  response: Response, authorization: str | None = Header(default=None)):
        if not enabled():
            raise HTTPException(503, detail="feature_disabled")
        entered = clock()
        if (source_system not in ("github", "gitlab") or not re.fullmatch(r"[1-9][0-9]{0,19}", source_scope)
                or any(not re.fullmatch(r"[A-Za-z0-9_-]{1,255}", v)
                       for v in (tenant_id, project_id, product_id, source_connection_id))
                or not environment or len(environment) > 128):
            raise HTTPException(422, detail="invalid_query")
        token, actor = authority.authenticate(authorization)
        selected = {"source_connection_id": source_connection_id, "source_system": source_system, "source_scope": source_scope}

        def allowed():
            return actor["org_id"] == tenant_id and authority.grant(
                token, actor, tenant_id, project_id, product_id, source_connection_id,
                {"record_type": "repository", "record_id": source_scope})

        def budget():
            if clock() - entered >= 25:
                raise HTTPException(503, detail="reader_deadline")

        if not allowed():
            raise HTTPException(403, detail="access_denied")
        try:
            as_of = datetime.now(UTC).isoformat()
            # Validate the requested window before storage work.
            dora.report([], selected=selected, start=start, end=end, environment=environment, as_of=as_of)
            base = publisher.prefix(sink, tenant_id, project_id, product_id)
            pointer, _ = publisher.document(sink.client, sink.bucket, base + "published.json")
            if pointer is None:
                raise HTTPException(409, detail="snapshot_pending")
            version = pointer["dataset_version"]
            manifest = publisher.verified_manifest(sink.client, sink.bucket, sink,
                tenant_id, project_id, product_id, version, max_input_bytes=64 * 1024 * 1024)
            budget()
            if "history" not in manifest or manifest["generation"] != pointer["generation"]:
                raise HTTPException(409, detail="snapshot_pending")
            source = next(item for item in manifest["objects"] if item["name"] == "history.parquet")
            if source["size"] > 64 * 1024 * 1024 or manifest["history"]["row_count"] > 100000:
                raise HTTPException(429, detail="metric_scan_limit")
            raw = sink.client.get_object(Bucket=sink.bucket,
                Key=base + f"versions/{version}/history.parquet")["Body"].read(source["size"] + 1)
            if len(raw) != source["size"] or catalog.digest(raw) != source["sha256"]:
                raise ValueError("history changed")
            records = [json.loads(row["record_json"]) for row in parquet.read_table(io.BytesIO(raw)).to_pylist()]
            budget()
            if len(records) != manifest["history"]["row_count"] or any(
                row.get("tenant_id") != tenant_id or row.get("project_id") != project_id
                or row.get("product_id", product_id) != product_id for row in records):
                raise ValueError("invalid history scope")
            result = dora.report(records, selected=selected, start=start, end=end, environment=environment, as_of=as_of)
            result.update(schema_version="dora-report/1.0", product_id=product_id, project_id=project_id,
                          subject_ref=selected, environment=environment, window={"start": start, "end": end},
                          dataset_version=version, as_of=as_of, published_at=pointer.get("published_at"))
            budget()
            if not allowed():
                raise HTTPException(403, detail="access_denied")
            current, _ = publisher.document(sink.client, sink.bucket, base + "published.json")
            if current != pointer:
                raise HTTPException(409, detail="snapshot_changed")
            budget()
            if len(catalog.encoded(result)) > 2 * 1024 * 1024:
                raise HTTPException(429, detail="metric_scan_limit")
            response.headers["Cache-Control"] = "no-store"
            return result
        except HTTPException:
            raise
        except publisher.CapacityError:
            raise HTTPException(429, detail="metric_scan_limit") from None
        except (ValueError, KeyError, TypeError, AttributeError, OSError, StopIteration):
            raise HTTPException(409, detail="metric_snapshot_incomplete") from None

    return router
