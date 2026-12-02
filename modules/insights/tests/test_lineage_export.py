"""Fixed-clock, source-boundary lineage fixture for a retained story."""

import io
import json
import sys
from urllib.error import HTTPError
from tempfile import TemporaryDirectory
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "emitter"))

WHEN = "2026-01-01T00:00:00Z"


def fact(kind, identifier, payload, *, project="project-a", node="node-a"):
    return {
        "record_type": kind,
        "record_id": identifier,
        "event_time": WHEN,
        "tenant_id": "tenant-a",
        "project_id": project,
        "product_id": "product-a",
        "flow_id": "flow-a",
        "node_id": node,
        "payload": payload,
    }


class FixtureSource:
    def __init__(self):
        self.items = [
            fact(
                "node",
                "node-a",
                {
                    "node_kind": "story",
                    "title": "Saved cards",
                    "lineage": {"size": "M", "type": "feature", "risk_class": "ui"},
                },
            ),
            fact(
                "decision",
                "decision-1",
                {"actor_kind": "human", "decision_kind": "plan_accepted"},
            ),
            fact(
                "run_report",
                "run-1",
                {
                    "attempt": 1,
                    "persona": "developer",
                    "task_board_snapshot": {
                        "text": "first attempt",
                        "head_sha": "sha-a",
                    },
                    "terminal_receipt": {"outcome": "failed"},
                },
            ),
            fact(
                "run_report",
                "run-2",
                {
                    "attempt": 2,
                    "persona": "developer",
                    "task_board_snapshot": {"text": "recovery", "head_sha": "sha-b"},
                    "terminal_receipt": {"outcome": "complete"},
                },
            ),
            fact(
                "pr_binding",
                "binding-1",
                {"provider_pr_node_id": "PR-1", "head_sha": "sha-b", "run_id": "run-2"},
            ),
            fact(
                "action",
                "deploy-action",
                {
                    "action_kind": "deployment_verification",
                    "detail": {
                        "deployment_receipt": {
                            "operation_key": "deploy-1",
                            "actual_revision": "a" * 40,
                            "targets": [{
                                "provider": "aws",
                                "account_id": "123456789012",
                                "region": "us-east-1",
                                "resource_kind": "eks-namespace",
                                "resource_id": "example-cluster/example-namespace",
                            }],
                            "delivery_complete": True,
                            "docs_only": False,
                        },
                    },
                },
            ),
            fact(
                "action",
                "test-action",
                {
                    "action_kind": "test_run",
                    "detail": {
                        "test_run_id": "test-1",
                        "test_id": "suite-1",
                        "commit_sha": "sha-b",
                        "build_id": "build-1",
                        "result": "passed",
                    },
                },
            ),
        ]

    def page(self, product_id, project_id, *, limit, cursor):
        assert (product_id, project_id) == ("product-a", "project-a")
        return {
            "schema_version": "lineage-source-v1",
            "source_stream": "project",
            "tenant_id": "tenant-a",
            "project_id": "project-a",
            "items": self.items,
            "next_cursor": None,
            "high_watermark": WHEN,
            "complete": True,
        }


class RecordingSink:
    def __init__(self):
        self.records = {}
        self.source_items = {}
        self.cursor = None

    def checkpoint(self, tenant_id, project_id):
        return self.cursor, None

    def commit_page(self, tenant_id, project_id, page, records, previous_cursor):
        assert previous_cursor == self.cursor

    def advance(self, tenant_id, project_id, next_cursor, previous_etag):
        self.cursor = next_cursor

    def admit_source(self, item):
        self.source_items[item["record_id"]] = item

    def admit_record(self, record_type, record):
        key = record_type, record["source_event_id"]
        stable = {key: value for key, value in record.items() if key != "ingested_at"}
        if key in self.records:
            assert {
                key: value
                for key, value in self.records[key].items()
                if key != "ingested_at"
            } == stable
        else:
            self.records[key] = record


def test_native_trace_admission_failure_keeps_export_cursor():
    from lineage_export import emit_page

    class CursorSink(RecordingSink):
        def advance(self, tenant_id, project_id, next_cursor, previous_etag):
            pytest.fail("native admission failed before cursor advancement")

    def denied(page):
        raise ValueError("native admission rejected")

    with pytest.raises(ValueError, match="native admission rejected"):
        emit_page(FixtureSource(), CursorSink(), tenant_id="tenant-a", project_id="project-a",
                  product_id="product-a", enabled=True, publish_trace=denied)


def test_closed_story_all_five_lineage_types_and_replay(monkeypatch):
    import lineage_mappers
    from lineage_export import emit_page
    from schemas.validate import validate_record

    class FixedClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 1, 2, tzinfo=UTC)

    monkeypatch.setattr(lineage_mappers, "datetime", FixedClock)
    sink = RecordingSink()
    source = FixtureSource()
    with pytest.raises(PermissionError):
        emit_page(
            source,
            sink,
            tenant_id="tenant-a",
            product_id="product-a",
            project_id="project-a",
        )
    result = emit_page(
        source,
        sink,
        tenant_id="tenant-a",
        product_id="product-a",
        project_id="project-a",
        enabled=True,
        limit=10,
    )
    assert result == {
        "records": 7,
        "quarantined": 0,
        "next_cursor": None,
        "complete": True,
    }
    assert {kind for kind, _ in sink.records} == {
        "story",
        "task",
        "commit_pr",
        "deployment",
        "test_run",
    }
    for (kind, _), record in sink.records.items():
        assert not list(validate_record(record, kind))
        assert all(
            record[field]
            for field in (
                "tenant_id",
                "project_id",
                "source_event_id",
                "event_time",
                "ingested_at",
            )
        )
    assert {
        record["outcome"]
        for (kind, _), record in sink.records.items()
        if kind == "task" and "outcome" in record
    } >= {"failed", "complete"}
    assert "merged_at" not in sink.records["commit_pr", "pr_binding:binding-1"]
    assert sink.records["deployment", "action:deploy-action"]["story_ids"] == ["node-a"]
    assert "release_id" not in sink.records["deployment", "action:deploy-action"]
    assert (
        sink.source_items["run-1"]["payload"]["task_board_snapshot"]["head_sha"]
        == "sha-a"
    )
    emit_page(
        source,
        sink,
        tenant_id="tenant-a",
        product_id="product-a",
        project_id="project-a",
        enabled=True,
        limit=10,
    )
    assert len(sink.records) == 7


@pytest.mark.parametrize("change", [
    {"delivery_complete": False},
    {"docs_only": True, "targets": []},
    {"targets": []},
    {"targets": [{"provider": "aws"}]},
])
def test_native_receipt_does_not_infer_runtime_success_or_environment(change):
    from lineage_mappers import map_item

    item = next(item for item in FixtureSource().items if item["record_id"] == "deploy-action")
    item["payload"]["detail"]["deployment_receipt"].update(change)
    assert map_item(item) is None


def test_native_receipt_preserves_target_set_without_observation_metadata():
    from lineage_mappers import map_item

    item = next(item for item in FixtureSource().items if item["record_id"] == "deploy-action")
    receipt = item["payload"]["detail"]["deployment_receipt"]
    original = receipt["targets"][0]
    other = {**original, "resource_id": "example-cluster/other-namespace"}
    receipt["targets"] = [other, {**original, "evidence": {"verified_at": WHEN}}, other]
    kind, record = map_item(item)
    assert kind == "deployment"
    assert json.loads(record["environment"]) == [original, other]
    receipt["targets"] = [original, other]
    assert map_item(item)[1]["environment"] == record["environment"]


def test_durable_evidence_replay_retains_original_ingestion_and_source_board():
    from lineage_export import LineageS3, emit_page
    from test_registry_runtime import SharedS3

    with TemporaryDirectory() as directory:
        sink = LineageS3(SharedS3(directory), "example-bucket", "example-kms-key")
        source = FixtureSource()
        for _ in range(2):
            result = emit_page(
                source,
                sink,
                tenant_id="tenant-a",
                product_id="product-a",
                project_id="project-a",
                enabled=True,
                limit=10,
            )
            assert result["records"] == 7
        files = list(Path(directory).rglob("*.json"))
        assert len(files) == 16
        manifests = list(Path(directory).rglob("manifests/day=*/*.json"))
        assert len(manifests) == 1
        assert {
            key: json.loads(manifests[0].read_text())[key]
            for key in ("source_count", "record_count", "quarantined_count")
        } == {"source_count": 7, "record_count": 7, "quarantined_count": 0}
        source_board = next(
            json.loads(path.read_text())
            for path in files
            if "/sources/type=run_report/id=run-1/" in str(path)
        )
        assert source_board["payload"]["task_board_snapshot"]["head_sha"] == "sha-a"


def test_unbound_flow_quarantined_with_reason_once_and_counted():
    from lineage_export import LineageS3, emit_page
    from test_registry_runtime import SharedS3

    class UnboundSource:
        def page(self, product_id, project_id, *, limit, cursor):
            assert product_id is None and project_id is None
            return {
                "schema_version": "lineage-source-v1",
                "source_stream": "tenant-reconciliation",
                "tenant_id": "tenant-a",
                "project_id": None,
                "items": [
                    fact(
                        "flow",
                        "unbound-1",
                        {"title": "Unbound", "slug": "unbound"},
                        project=None,
                        node=None,
                    )
                ],
                "next_cursor": None,
                "high_watermark": WHEN,
                "complete": True,
            }

    with TemporaryDirectory() as directory:
        sink = LineageS3(SharedS3(directory), "example-bucket", "example-kms-key")
        for _ in range(2):
            result = emit_page(
                UnboundSource(),
                sink,
                tenant_id="tenant-a",
                product_id=None,
                project_id=None,
                enabled=True,
                limit=2,
            )
            assert result["records"] == 0 and result["quarantined"] == 1
        assert sink.unbound_count("tenant-a") == 1
        assert sink.unbound_count("tenant-b") == 0
        quarantine = next(Path(directory).rglob("quarantine/unbound/*.json"))
        assert (
            json.loads(quarantine.read_text())["reason"]
            == "unresolved_project_identity"
        )
        assert not list(Path(directory).rglob("records/type=*/id=*/*.json"))


def test_cursor_waits_for_manifest_and_retries_after_crash(monkeypatch):
    from lineage_export import LineageS3, emit_page
    from test_registry_runtime import SharedS3

    with TemporaryDirectory() as directory:
        sink = LineageS3(SharedS3(directory), "example-bucket", "example-kms-key")
        source = FixtureSource()
        commit = sink.commit_page

        def crash(*args):
            raise RuntimeError("before manifest")

        monkeypatch.setattr(sink, "commit_page", crash)
        with pytest.raises(RuntimeError, match="before manifest"):
            emit_page(
                source,
                sink,
                tenant_id="tenant-a",
                product_id="product-a",
                project_id="project-a",
                enabled=True,
                limit=10,
            )
        assert sink.checkpoint("tenant-a", "project-a") == (None, None)
        assert not list(Path(directory).rglob("manifests/day=*/*.json"))
        monkeypatch.setattr(sink, "commit_page", commit)
        emit_page(
            source,
            sink,
            tenant_id="tenant-a",
            product_id="product-a",
            project_id="project-a",
            enabled=True,
            limit=10,
        )
        assert len(list(Path(directory).rglob("manifests/day=*/*.json"))) == 1
        assert len(list(Path(directory).rglob("records/type=*/id=*/*.json"))) == 7
        assert sink.checkpoint("tenant-a", "project-a")[1] is not None


def test_same_source_revision_changed_bytes_conflict_without_cursor_advance():
    from lineage_export import LineageS3, emit_page
    from test_registry_runtime import SharedS3

    with TemporaryDirectory() as directory:
        sink = LineageS3(SharedS3(directory), "example-bucket", "example-kms-key")
        source = FixtureSource()
        source.items[0]["payload"]["revision"] = 1
        emit_page(
            source,
            sink,
            tenant_id="tenant-a",
            product_id="product-a",
            project_id="project-a",
            enabled=True,
            limit=10,
        )
        cursor, etag = sink.checkpoint("tenant-a", "project-a")
        source.items[0]["payload"]["title"] = "Changed without revision"
        with pytest.raises(ValueError, match="conflicting_immutable_revision"):
            emit_page(
                source,
                sink,
                tenant_id="tenant-a",
                product_id="product-a",
                project_id="project-a",
                enabled=True,
                limit=10,
            )
        assert sink.checkpoint("tenant-a", "project-a") == (cursor, etag)


def test_cursor_advances_after_manifest_and_expiry_reconciles(monkeypatch):
    from lineage_export import LineageS3, emit_page
    from test_registry_runtime import SharedS3

    class PagedSource(FixtureSource):
        def __init__(self):
            super().__init__()
            self.seen = []

        def page(self, product_id, project_id, *, limit, cursor):
            self.seen.append(cursor)
            result = super().page(product_id, project_id, limit=limit, cursor=cursor)
            if cursor is None and len(self.seen) == 1:
                return {
                    **result,
                    "items": self.items[:3],
                    "next_cursor": "opaque-2",
                    "complete": False,
                }
            if cursor == "opaque-2" and len(self.seen) == 3:
                raise HTTPError("https://gateway.example", 409, "expired", {}, None)
            return result

    with TemporaryDirectory() as directory:
        sink = LineageS3(SharedS3(directory), "example-bucket", "example-kms-key")
        source = PagedSource()
        emit_page(
            source,
            sink,
            tenant_id="tenant-a",
            product_id="product-a",
            project_id="project-a",
            enabled=True,
            limit=10,
        )
        assert sink.checkpoint("tenant-a", "project-a")[0] == "opaque-2"
        with pytest.raises(ValueError, match="outside committed checkpoint"):
            emit_page(
                source,
                sink,
                tenant_id="tenant-a",
                product_id="product-a",
                project_id="project-a",
                enabled=True,
                cursor="stale",
                limit=10,
            )
        cursor, etag = sink.checkpoint("tenant-a", "project-a")
        advance = sink.advance

        def crash(*args):
            raise RuntimeError("after manifest")

        monkeypatch.setattr(sink, "advance", crash)
        with pytest.raises(RuntimeError, match="after manifest"):
            emit_page(
                source,
                sink,
                tenant_id="tenant-a",
                product_id="product-a",
                project_id="project-a",
                enabled=True,
                limit=10,
            )
        assert sink.checkpoint("tenant-a", "project-a") == (cursor, etag)
        assert len(list(Path(directory).rglob("manifests/day=*/*.json"))) == 2
        monkeypatch.setattr(sink, "advance", advance)
        emit_page(
            source,
            sink,
            tenant_id="tenant-a",
            product_id="product-a",
            project_id="project-a",
            enabled=True,
            limit=10,
        )
        assert source.seen == [None, "opaque-2", "opaque-2", None]
        assert len(list(Path(directory).rglob("records/type=*/id=*/*.json"))) == 7
        assert sink.checkpoint("tenant-a", "project-a")[0] is None
        assert len(list(Path(directory).rglob("manifests/day=*/*.json"))) == 2


def test_source_client_requires_https_and_bounds_response():
    from lineage_export import SourceAPI

    with pytest.raises(ValueError):
        SourceAPI("http://gateway.example", lambda: {})

    def open_source(request, timeout):
        assert urlsplit(request.full_url).path == "/service/v1/insights/export"
        params = parse_qs(urlsplit(request.full_url).query)
        assert params["limit"] == ["2"]
        if "project_id" not in params:
            assert params["source_stream"] == ["tenant-reconciliation"]
        assert (
            dict((key.lower(), value) for key, value in request.header_items())[
                "x-service"
            ]
            == "accepted"
        )
        return io.BytesIO(json.dumps({"items": []}).encode())

    client = SourceAPI(
        "https://gateway.example", lambda: {"X-Service": "accepted"}, opener=open_source
    )
    assert client.page("product-a", "project-a", limit=2) == {"items": []}
    assert client.page(None, None, limit=2) == {"items": []}
    with pytest.raises(ValueError):
        client.page("product-a", None, limit=2)


def test_delivery_lineage_documentation_preserves_scope_and_live_boundary():
    insights = (ROOT.parents[1] / "doc/engineering-insights/native-lineage-export.md").read_text()
    delivery = (ROOT.parents[1] / "docs/delivery-flow/README.md").read_text()
    for requirement in (
        "GET /service/v1/insights/export",
        "tenant-reconciliation",
        "unresolved_project_identity",
        "EI-S04-AC01",
        "EI-S04-AC02",
        "EI-S04-AC03",
        "EI-S04-AC04",
        "EI-S04-AC05",
        "EI-S04-AC09",
        "SCN-ARCH-01",
        "#8375",
    ):
        assert requirement in insights
    assert "default-off emitter" in delivery
    assert "EI-S04-AC03" in delivery
