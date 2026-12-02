"""Knowledge CLI safety contracts; no live configuration or provider calls."""

import base64
import importlib.util
import json
import os
import subprocess
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

CLI = Path(__file__).parents[2] / "cli"
spec = importlib.util.spec_from_file_location("knowledge_cli", CLI / "adp-knowledge.py")
k = importlib.util.module_from_spec(spec)
spec.loader.exec_module(k)


ASSET_ID = "11111111-1111-4111-8111-111111111111"


def test_product_diff_impact_is_read_only_and_preserves_advice(client, tmp_path):
    diff = tmp_path / "change.diff"
    diff.write_text("diff --git a/app.py b/app.py\n", encoding="utf-8")
    answer = {
        "source_binding_id": ASSET_ID,
        "base_revision": "base",
        "head_revision": "head",
        "candidate_tests": [{"file": "test_app.py", "reason": "direct_call", "advisory": True}],
        "coverage": {"test_coverage": "incomplete"},
    }
    client.request.return_value = answer
    result = run(
        client,
        "knowledge",
        "impact",
        "--product",
        ASSET_ID,
        "--source",
        ASSET_ID,
        "--base",
        "base",
        "--head",
        "head",
        "--diff-file",
        str(diff),
        "--json",
    )
    assert result == k.common.envelope("ok", "knowledge impact", answer)
    client.request.assert_called_once_with(
        "POST",
        f"/agent-context/products/{ASSET_ID}/impact",
        {
            "source_binding_id": ASSET_ID,
            "base_revision": "base",
            "head_revision": "head",
            "diff": diff.read_text(),
            "max_depth": 3,
            "max_nodes": 200,
        },
    )
    diff.write_text("x" * 32769)
    client.request.reset_mock()
    with pytest.raises(k.common.CliError):
        run(client, "knowledge", "impact", "--product", ASSET_ID, "--source", ASSET_ID, "--base", "base", "--head", "head", "--diff-file", str(diff))
    client.request.assert_not_called()


def test_product_map_cli_uses_shared_view(client):
    architecture = {
        "schema_version": 1,
        "product_id": ASSET_ID,
        "groups": [{"id": "repository:source"}],
        "components": [],
        "edges": [],
        "coverage": {"status": "partial", "omissions": ["unavailable_sources"]},
    }
    client.request.return_value = architecture
    result = run(client, "knowledge", "map", "--product", ASSET_ID, "--max-nodes", "10", "--json")
    assert result == k.common.envelope("ok", "knowledge map", architecture)
    client.request.assert_called_once_with("GET", f"/agent-context/products/{ASSET_ID}/map?max_nodes=10")


def test_product_explain_preserves_citations_revisions_and_coverage(client):
    answer = {
        "sections": [
            {
                "title": "Evidence",
                "claims": [
                    {
                        "text": "Pinned answer",
                        "citation_id": "citation-a",
                        "source_id": "repo-a",
                        "kind": "repository",
                        "native_revision": "rev-a",
                        "analyzed_revision": "rev-b",
                        "evidence": [{"ref": "app.py:7"}],
                    }
                ],
            }
        ],
        "coverage": {"status": "partial", "missing_sources": ["guide"]},
        "mixed_revisions": [{"source_id": "repo-a", "revisions": ["rev-a", "rev-b"]}],
        "corrections": [{"source_id": "repo-a", "entries": ["Corrected"]}],
        "truncation": {"truncated": False},
    }
    client.request.return_value = answer
    result = run(
        client,
        "knowledge",
        "explain",
        "What changed?",
        "--product",
        ASSET_ID,
        "--source-filter",
        "repo-a",
        "--max-items",
        "2",
        "--max-tokens",
        "8000",
        "--freshness",
        "include_stale",
        "--json",
    )
    assert result == k.common.envelope("ok", "knowledge explain", answer)
    client.request.assert_called_once_with(
        "POST",
        f"/agent-context/products/{ASSET_ID}/explain",
        {
            "question": "What changed?",
            "source_filters": ["repo-a"],
            "max_items": 2,
            "max_tokens": 8000,
            "freshness_policy": "include_stale",
        },
    )


@pytest.mark.parametrize(
    "options",
    [
        [" ", "--product", ASSET_ID],
        ["A" * 4097, "--product", ASSET_ID],
        ["question", "--product", ASSET_ID, "--max-items", "51"],
        ["question", "--product", ASSET_ID, "--max-tokens", "16001"],
        ["question", "--product", ASSET_ID, "--source-filter", "A" * 129],
        ["question", "--product", "not-a-product"],
    ],
)
def test_product_explain_rejects_invalid_input_before_transport(client, options):
    with pytest.raises(k.common.CliError) as refusal:
        run(client, "knowledge", "explain", *options)
    assert refusal.value.exit_code == 1
    client.request.assert_not_called()


def test_product_explain_exits_nonzero_on_denial_and_invalid_response(client, monkeypatch, capsys):
    monkeypatch.setattr(k.common, "Api", lambda: client)
    client.request.side_effect = k.common.CliError("Product not found", "access_denied", 3)
    assert k.main(["knowledge", "explain", "question", "--product", ASSET_ID, "--json"]) == 3
    assert json.loads(capsys.readouterr().out)["error"]["code"] == "access_denied"
    client.request.side_effect = None
    client.request.return_value = {"sections": [{"claims": [{"text": "uncited"}]}], "coverage": {}}
    assert k.main(["knowledge", "explain", "question", "--product", ASSET_ID, "--json"]) != 0
    assert json.loads(capsys.readouterr().out)["error"]["code"] == "invalid_response"


def test_product_guides_list_and_read_share_source_revision(client):
    guide_id = "11111111-1111-4111-8111-111111111112"
    guide = {
        "guide_id": guide_id,
        "source_id": ASSET_ID,
        "analyzed_revision": "revision-a",
        "producer_version": "markdown-v1",
        "coverage": {"status": "partial"},
        "sections": [
            {
                "guide_id": guide_id,
                "title": "Usage",
                "body": "See \x1b[31msource",
                "order": 1,
                "source_revision": "revision-a",
                "source_paths": ["app.py"],
                "citations": [{"version_id": "v1", "sha256": "a" * 64, "start": 0, "end": 12}],
            }
        ],
    }
    client.request.side_effect = [{"guides": [guide]}, guide]
    listing = run(
        client, "knowledge", "guides", "list", "--product", ASSET_ID, "--source", ASSET_ID, "--role", "developer", "--objective", "understand"
    )
    detail = run(client, "knowledge", "guides", "read", "--product", ASSET_ID, guide_id)
    assert listing["detail"]["guides"] == [detail["detail"]]
    assert detail["detail"]["sections"][0]["body"] == "See [31msource"
    assert detail["detail"]["sections"][0]["citations"][0]["path"] == "app.py"
    assert client.request.call_args_list[0].args == (
        "GET",
        f"/agent-context/products/{ASSET_ID}/guides?source={ASSET_ID}&role=developer&objective=understand",
    )
    assert client.request.call_args_list[1].args == ("GET", f"/agent-context/products/{ASSET_ID}/guides/{guide_id}")


def test_product_guides_refuse_malformed_detail(client):
    client.request.return_value = {"guides": [{"guide_id": ASSET_ID}]}
    with pytest.raises(k.common.CliError):
        run(client, "knowledge", "guides", "list", "--product", ASSET_ID)
    with pytest.raises(k.common.CliError):
        run(client, "knowledge", "guides", "read", "--product", ASSET_ID, "not-a-uuid")


def test_product_guides_list_reports_partial_coverage_without_sections(client):
    client.request.return_value = {"guides": [], "coverage": {"status": "partial", "unavailable_stages": ["documentation"]}}
    result = run(client, "knowledge", "guides", "list", "--product", ASSET_ID)
    assert result["detail"] == {"guides": [], "coverage": {"status": "partial", "unavailable_stages": ["documentation"]}}


def asset_payload(**changes):
    return {
        "id": ASSET_ID,
        "asset_type": "url",
        "source_ref": "https://example.test/guide",
        "created_at": "2026-09-26T00:00:00Z",
        "status": "queued",
        **changes,
    }


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(k.common, "state_dir", lambda: tmp_path / "state")
    monkeypatch.setattr(k.common, "authenticated_scope", lambda: {"identity": "alice", "tenant": "tenant-a"})
    monkeypatch.setattr(k.common, "ensure_can_mutate", Mock())
    return Mock(base="https://example.test/api")


def run(client, *args):
    return k.execute(k.parser().parse_args(list(args)), client)


def source(tmp_path):
    path = tmp_path / "sources.json"
    body = {"scope": "personal", "items": [{"asset_type": "url", "source_ref": "https://example.test/guide"}]}
    path.write_text(json.dumps(body))
    return path, body


def preview(client, tmp_path):
    path, body = source(tmp_path)
    client.request.return_value = {"valid": body["items"], "rejected": [], "duplicates": [], "quota_ok": True}
    result = run(client, "knowledge", "bulk", "preview", "--file", str(path))
    return path, body, result["detail"]


def test_bulk_commit_uses_reviewed_receipt_and_does_not_dispatch_twice(client, tmp_path):
    path, body, detail = preview(client, tmp_path)
    path.write_text('{"items": [{"source_ref":"https://changed.test"}]}')
    client.request.return_value = {"created": 1, "skipped_duplicates": 0, "assets": [asset_payload()]}
    args = ("knowledge", "bulk", "commit", "--preview-id", detail["preview_id"], "--expect-hash", detail["hash"], "--yes")
    result = run(client, *args)
    assert result["status"] == "pending"
    client.request.assert_called_with("POST", k.ASSETS + "/bulk/commit", body)
    calls = client.request.call_count
    assert run(client, *args)["detail"] == result["detail"]
    assert client.request.call_count == calls


@pytest.mark.parametrize("change", ["hash", "actor", "tenant", "gateway"])
def test_commit_scope_or_hash_change_refused(client, tmp_path, monkeypatch, change):
    _, _, detail = preview(client, tmp_path)
    if change in {"actor", "tenant"}:
        monkeypatch.setattr(k.common, "authenticated_scope", lambda: {"identity": "bob" if change == "actor" else "alice", "tenant": "tenant-b"})
    if change == "gateway":
        client.base = "https://other.test/api"
    client.request.reset_mock()
    with pytest.raises(k.common.CliError, match="hash or authenticated scope"):
        run(
            client,
            "knowledge",
            "bulk",
            "commit",
            "--preview-id",
            detail["preview_id"],
            "--expect-hash",
            "wrong" if change == "hash" else detail["hash"],
            "--yes",
        )
    client.request.assert_not_called()


def test_unknown_bulk_response_is_not_retried(client, tmp_path):
    _, _, detail = preview(client, tmp_path)
    client.request.side_effect = k.common.CliError("lost", "unknown_mutation_outcome", 4)
    args = ("knowledge", "bulk", "commit", "--preview-id", detail["preview_id"], "--expect-hash", detail["hash"], "--yes")
    with pytest.raises(k.common.CliError):
        run(client, *args)
    calls = client.request.call_count
    with pytest.raises(k.common.CliError, match="unknown"):
        run(client, *args)
    assert client.request.call_count == calls


@pytest.mark.parametrize(
    "url", ["https://user:secret@example.test", "https://example.test?q=secret", "http://example.test", "https://example.test/#secret"]
)
def test_credential_sources_refused(url):
    with pytest.raises(k.common.CliError):
        k.source_item({"asset_type": "url", "source_ref": url})


@pytest.mark.parametrize("structure_available", [True, False])
def test_configuration_show_and_set_use_same_revisioned_api(client, tmp_path, structure_available):
    product = ASSET_ID
    document = {
        "schema_version": 1,
        "sources": [{"kind": "asset", "id": ASSET_ID}],
        "capabilities": {"search": True, "structure": False, "documentation": True, "impact": True},
        "engines": {"search": "search-v1", "structure": "scip-v1", "documentation": "markdown-v1"},
        "refresh": {"enabled": False, "interval_minutes": 1440},
        "limits": {"compute_seconds": 300, "model_tokens": 8192, "concurrency": 1},
    }
    effective = {**document, "capabilities": {**document["capabilities"], "structure": structure_available, "impact": structure_available}}
    reasons = {"structure": "required_by_impact"} if structure_available else {"structure": "engine_unavailable", "impact": "requires_structure"}
    response = {
        "product_id": product,
        "revision": 2,
        "requested": document,
        "effective": effective,
        "reasons": reasons,
        "availability": {"search": True, "structure": structure_available, "documentation": True, "impact": structure_available},
        "source_availability": [{"kind": "asset", "id": ASSET_ID, "state": "available"}],
        "coverage": "complete",
    }
    client.request.return_value = response
    shown = run(client, "knowledge", "configuration", "show", "--product", product, "--json")
    assert shown["detail"]["requested"] == document
    assert shown["detail"]["effective"] == effective
    assert shown["detail"]["reasons"] == reasons
    path = tmp_path / "configuration.json"
    update = {**document, "expected_revision": 1}
    path.write_text(json.dumps(update))
    preview = run(client, "knowledge", "configuration", "set", "--product", product, "--file", str(path))
    assert preview["status"] == "preview"
    assert client.request.call_count == 1
    result = run(client, "knowledge", "configuration", "set", "--product", product, "--file", str(path), "--yes", "--json")
    assert result["detail"]["revision"] == 2
    assert result["detail"] == shown["detail"]
    client.request.assert_called_with("PUT", f"/agent-context/products/{product}/configuration", update)
    k.common.ensure_can_mutate.assert_called_once_with("knowledge.configuration.write")
    client.request.side_effect = k.common.CliError("Revision changed", "conflict", 3)
    with pytest.raises(k.common.CliError):
        run(client, "knowledge", "configuration", "set", "--product", product, "--file", str(path), "--yes")


def test_configuration_rejects_unexpected_response_or_request(client, tmp_path):
    path = tmp_path / "configuration.json"
    path.write_text(json.dumps({"expected_revision": 0, "password": "no"}))
    with pytest.raises(k.common.CliError, match="complete configuration"):
        run(client, "knowledge", "configuration", "set", "--product", ASSET_ID, "--file", str(path), "--yes")
    client.request.assert_not_called()
    client.request.return_value = {
        "product_id": ASSET_ID,
        "revision": 1,
        "requested": {"password": "not-output"},
        "effective": {},
        "availability": {},
        "reasons": {},
        "source_availability": [],
        "coverage": "complete",
    }
    with pytest.raises(k.common.CliError, match="Malformed knowledge response"):
        run(client, "knowledge", "configuration", "show", "--product", ASSET_ID)


def test_status_requires_real_successful_stages():
    value = {"asset_id": ASSET_ID, "status": "queued", "stages": [], "run_status": None}
    assert k.status_result(value)["status"] == "pending"
    value.update(
        status="indexed", run_id="22222222-2222-4222-8222-222222222222", run_status="succeeded", stages=[{"stage": "clone", "status": "verified"}]
    )
    assert k.status_result(value)["detail"]["usable"] is True
    value["stages"][0]["status"] = "failed"
    assert k.status_result(value)["detail"]["usable"] is False
    value["run_status"] = "failed"
    assert k.status_result(value)["status"] == "failed"


def test_output_redacts_free_text_source_and_artifact_credentials():
    value = k.safe(
        {
            "id": "asset",
            "source_ref": "https://u:secret@example.test?q=token",
            "last_error": "secret",
            "metadata": {"token": "secret"},
            "stages": [{"stage": "clone", "error": "secret", "artifact_ref": "s3://private/key?secret"}],
        }
    )
    assert "secret" not in json.dumps(value)
    assert value["last_error_present"] is True
    assert value["stages"][0]["artifact_ref_sha256"]


def test_delete_preview_has_no_request_and_describes_soft_removal(client):
    result = run(client, "knowledge", "delete", str(uuid.uuid4()))
    assert "artifacts retained" in result["detail"]["effect"]
    client.request.assert_not_called()


def test_reindex_passes_stable_key_to_canonical_api(client):
    asset, key = str(uuid.uuid4()), str(uuid.uuid4())
    client.request.return_value = asset_payload(id=asset, status="registered")
    assert run(client, "knowledge", "reindex", asset, "--key", key, "--yes")["status"] == "pending"
    client.request.assert_called_once_with("POST", k.ASSETS + "/" + asset + "/reindex?request_id=" + key)


def test_admin_reads_use_existing_guarded_endpoint(client):
    client.request.return_value = {"items": [], "page": 1, "page_size": 20, "total": 0, "has_more": False}
    run(client, "admin", "indexing", "list")
    client.request.assert_called_once_with("GET", "/admin/indexing/runs?page=1&page_size=20")


def test_add_receipt_deduplicates_and_rejects_changed_input(client, tmp_path):
    key = str(uuid.uuid4())
    body = {"asset_type": "url", "source_ref": "https://example.test"}
    client.request.return_value = asset_payload(**body)
    k.mutation(client, key, body, "POST", k.ASSETS)
    k.mutation(client, key, body, "POST", k.ASSETS)
    client.request.assert_called_once()
    with pytest.raises(k.common.CliError, match="different inputs"):
        k.mutation(client, key, {**body, "source_ref": "https://changed.test"}, "POST", k.ASSETS)


@pytest.mark.parametrize("value", [None, {}, [], {"items": []}])
@pytest.mark.parametrize(
    "command",
    [("knowledge", "list"), ("knowledge", "show", ASSET_ID), ("admin", "indexing", "list"), ("admin", "indexing", "show", "--run", ASSET_ID)],
)
def test_malformed_reads_never_emit_success(client, value, command):
    client.request.return_value = value
    with pytest.raises(k.common.CliError) as exc:
        run(client, *command)
    assert exc.value.code == "invalid_response"


@pytest.mark.parametrize("value", [{}, None, {"id": ASSET_ID}, asset_payload(id="22222222-2222-4222-8222-222222222222")])
def test_reindex_ack_binds_exact_asset(client, value):
    client.request.return_value = value
    with pytest.raises(k.common.CliError) as exc:
        run(client, "knowledge", "reindex", ASSET_ID, "--key", str(uuid.uuid4()), "--yes")
    assert exc.value.code == "unknown_mutation_outcome"


def test_status_rejects_other_asset(client):
    client.request.return_value = {"asset_id": str(uuid.uuid4()), "stages": [], "status": "queued"}
    with pytest.raises(k.common.CliError, match="another resource"):
        run(client, "knowledge", "status", ASSET_ID)


@pytest.mark.parametrize("value", [{}, None, asset_payload(source_ref="https://foreign.test/source")])
def test_add_refuses_malformed_or_foreign_source_ack(client, value):
    client.request.return_value = value
    body = {"asset_type": "url", "source_ref": "https://example.test/guide"}
    with pytest.raises(k.common.CliError) as exc:
        k.mutation(client, str(uuid.uuid4()), body, "POST", k.ASSETS)
    assert exc.value.code == "unknown_mutation_outcome"


@pytest.mark.parametrize("action", ["add", "delete", "reindex"])
def test_dry_run_wins_over_yes_without_request(client, tmp_path, action):
    argv = ["knowledge", action, "--dry-run", "--yes"]
    if action == "add":
        path = tmp_path / "asset.json"
        path.write_text(json.dumps({"asset_type": "url", "source_ref": "https://example.test"}))
        argv.extend(["--file", str(path), "--key", str(uuid.uuid4())])
    else:
        argv.append(ASSET_ID)
        if action == "reindex":
            argv.extend(["--key", str(uuid.uuid4())])
    assert run(client, *argv)["status"] == "preview"
    client.request.assert_not_called()
    k.common.ensure_can_mutate.assert_not_called()


def test_bulk_commit_dry_run_with_yes_cannot_send(client, tmp_path):
    _, _, detail = preview(client, tmp_path)
    client.request.reset_mock()
    assert (
        run(client, "knowledge", "bulk", "commit", "--preview-id", detail["preview_id"], "--expect-hash", detail["hash"], "--dry-run", "--yes")[
            "status"
        ]
        == "preview"
    )
    client.request.assert_not_called()


def test_interrupted_mutation_is_unknown_not_detached_watch(client, monkeypatch, capsys):
    monkeypatch.setattr(k.common, "Api", lambda: client)
    client.request.side_effect = KeyboardInterrupt()
    assert k.main(["knowledge", "reindex", ASSET_ID, "--key", str(uuid.uuid4()), "--yes", "--json"]) == 130
    result = json.loads(capsys.readouterr().out)
    assert result["error"]["code"] == "unknown_mutation_outcome"
    assert result["detail"]["mutation_may_have_completed"] is True
    assert "detached" not in result["detail"]


def test_legacy_complete_asset_can_be_discovered_without_claiming_usability(client):
    client.request.return_value = {"items": [asset_payload(status="complete")], "total": 1, "page": 1, "page_size": 1, "has_more": False}
    result = run(client, "knowledge", "list", "--page-size", "1")
    assert result["status"] == "ok"
    assert result["detail"]["items"][0]["status"] == "complete"
    observed = k.status_result({"asset_id": ASSET_ID, "status": "complete", "stages": []})
    assert observed["status"] == "pending"
    assert observed["detail"]["usable"] is False


def test_worker_complete_run_contract_is_usable_only_with_verified_stages(monkeypatch):
    # Execute the actual ingestion run finalizer against a fake cursor: its
    # persisted status must be accepted by the CLI, not an invented synonym.
    path = CLI.parents[1] / "agent-context/images/ingestion/db.py"
    # Match the ingestion image's /app import path for its local RPC adapter.
    monkeypatch.syspath_prepend(str(path.parent))
    spec = importlib.util.spec_from_file_location("knowledge_worker_db", path)
    worker_db = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(worker_db)
    connection = Mock()
    cursor = connection.cursor.return_value
    cursor.fetchone.return_value = (0, 2, 2)
    run_id = "22222222-2222-4222-8222-222222222222"
    worker_db.complete_index_run(connection, run_id)
    persisted_status = cursor.execute.call_args_list[-1].args[1][0]
    assert persisted_status == "complete"
    value = {
        "asset_id": ASSET_ID,
        "status": "complete",
        "run_id": run_id,
        "run_status": persisted_status,
        "stages": [{"stage": "s3_upload", "status": "verified"}, {"stage": "graphrag", "status": "skipped"}],
    }
    observed = k.status_result(value)
    assert observed["status"] == "ok" and observed["detail"]["usable"] is True
    for change in ({"run_id": None}, {"run_status": "partial"}, {"stages": []}, {"stages": [{"stage": "s3_upload", "status": "skipped"}]}):
        result = k.status_result({**value, **change})
        assert result["status"] == "pending" and result["detail"]["usable"] is False
    failed = k.status_result({**value, "stages": [{"stage": "s3_upload", "status": "failed"}]})
    assert failed["status"] == "failed" and failed["detail"]["usable"] is False


# ---------------------------------------------------------------------------
# Issue #6437 — E32 regressions across the dispatcher/helper boundary.
#
# Every test above drives `k.execute` directly with a Mock client, which is why
# three real defects were invisible to them: a Mock accepts any request path, and
# `k.execute` is never reached by the dispatcher's pre-dispatch tenant resolution.
# The tests below run the installed `adp` dispatcher as a subprocess against a
# stand-in gateway, so the path, the exit code and the emitted envelope are all
# observed rather than assumed.
# ---------------------------------------------------------------------------

STATUS_PATH = f"/api/agent-context/assets/{ASSET_ID}/status"


def _fixture_token():
    claims = {"sub": "human", "org_id": "home", "iss": "pool"}
    encoded = base64.urlsafe_b64encode(json.dumps(claims).encode()).decode().rstrip("=")
    return "e30." + encoded + ".sig"


@pytest.fixture
def served_cli(tmp_path):
    """The installed dispatcher, a signed-in HOME, and a gateway that records paths."""
    calls: list[tuple[str, str]] = []
    faults: dict[str, int] = {}

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def respond(self, data, status=200):
            payload = json.dumps(data).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def do_GET(self):  # noqa: N802 -- BaseHTTPRequestHandler protocol
            calls.append(("GET", self.path))
            if self.path.endswith("/workspaces"):
                self.respond({"items": [{"org_id": "home", "name": "Home"}]})
            elif self.path == STATUS_PATH:
                self.respond({"asset_id": ASSET_ID, "status": "queued", "stages": [{"stage": "fetch", "status": "queued"}]})
            else:
                # Anything else is a path the gateway does not serve. Answering 404
                # is what let a doubled "/api" prefix pass as "indexing unavailable".
                self.respond({"detail": "Not Found"}, 404)

        def do_POST(self):  # noqa: N802 -- BaseHTTPRequestHandler protocol
            calls.append(("POST", self.path))
            length = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(length)) if length else {}
            if self.path.endswith("/workspaces/context"):
                if faults.get("tenant_context"):
                    self.respond({"error": "too_many_requests"}, faults["tenant_context"])
                    return
                self.respond({"tenant_id": body.get("org_id"), "identity": "human", "membership_id": "m", "context_token": "signed.lease.value"})
            else:
                self.respond({"detail": "Not Found"}, 404)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    home = tmp_path / "served-home"
    directory = home / ".bedrock-gateway"
    directory.mkdir(mode=0o700, parents=True)
    (directory / "config.json").write_text(json.dumps({"gateway_url": f"http://127.0.0.1:{server.server_port}/api"}))
    fixture_session = {
        "access_token": _fixture_token(),
        "id_token": _fixture_token(),
        "refresh_token": "fixture",
        "expires_at": int(time.time()) + 3600,
    }
    (directory / "tokens.json").write_text(json.dumps(fixture_session))
    os.chmod(directory / "tokens.json", 0o600)

    def run(*args):
        environment = {key: value for key, value in os.environ.items() if not key.startswith(("ADP_", "BG_"))}
        environment.update(HOME=str(home), ADP_TENANT="home")
        return subprocess.run(["bash", str(CLI / "adp"), *args], env=environment, text=True, capture_output=True, timeout=60)

    try:
        yield SimpleNamespace(run=run, calls=calls, faults=faults, directory=directory)
    finally:
        server.shutdown()
        server.server_close()


def envelope_from(result):
    for line in reversed(result.stdout.splitlines()):
        line = line.strip()
        if line.startswith("{"):
            return json.loads(line)
    raise AssertionError(f"no JSON envelope on stdout (exit {result.returncode})")


def test_served_cli_refuses_malformed_status_target_locally(served_cli):
    """E32's third case: the refusal is the CLI's own, not the gateway's."""
    result = served_cli.run("knowledge", "status", "not-a-uuid", "--json")
    assert result.returncode == 1, envelope_from(result)
    assert envelope_from(result)["error"]["code"] == "usage_error"
    # No indexing mutation, and no read of the asset registry either: a malformed
    # target must never become a request.
    assert not [path for _, path in served_cli.calls if "agent-context" in path]


def test_served_cli_valid_status_reaches_canonical_asset_path(served_cli):
    """The other half of E32's contract: a well-formed target reaches the real API.

    Asserting the exact path is the check that was missing. `ASSETS` carried a
    second "/api" that adp_common.gateway_url() already appends, so this request
    used to land on /api/api/agent-context/assets/... and answer 404 — which E32
    accepts as "this deployment has no indexing".
    """
    result = served_cli.run("knowledge", "status", ASSET_ID, "--json")
    observed = envelope_from(result)
    assert ("GET", STATUS_PATH) in served_cli.calls
    assert not [path for _, path in served_cli.calls if "/api/api/" in path]
    assert observed["command"] == "knowledge status" and observed["status"] == "pending"
    assert observed["detail"]["asset_id"] == ASSET_ID


def test_served_cli_tenant_resolution_failure_is_reported_not_swallowed(served_cli):
    """Valid targets still report tenant failures before reaching the asset API."""
    served_cli.faults["tenant_context"] = 429
    result = served_cli.run("knowledge", "status", ASSET_ID, "--json")
    assert result.returncode != 0
    observed = envelope_from(result)
    assert observed["status"] == "failed"
    assert observed["command"] == "adp tenant"
    assert observed["error"]["code"] == "too_many_requests"
    assert not [path for _, path in served_cli.calls if "agent-context" in path]


@pytest.mark.parametrize("args", [("knowledge", "status", "not-a-uuid"), ("admin", "indexing", "show", "--run", "not-a-uuid")])
def test_served_cli_refuses_bad_target_before_tenant_failure(served_cli, args):
    served_cli.faults["tenant_context"] = 429
    result = served_cli.run(*args, "--json")
    assert result.returncode == 1
    assert envelope_from(result)["error"]["code"] == "usage_error"
    assert served_cli.calls == []


@pytest.mark.parametrize("args", [("knowledge", "status", "not-a-uuid"), ("admin", "indexing", "show", "--run", "not-a-uuid")])
def test_served_cli_refuses_bad_target_without_auth_or_deployment(served_cli, args):
    (served_cli.directory / "tokens.json").unlink()
    (served_cli.directory / "config.json").unlink()
    result = served_cli.run(*args, "--json")
    assert result.returncode == 1
    assert envelope_from(result)["error"]["code"] == "usage_error"
    assert served_cli.calls == []


def test_malformed_target_refusal_does_not_depend_on_gateway_configuration(capsys):
    """A local refusal must not change meaning with unrelated environment state.

    conftest leaves HOME with no gateway configuration, so building the API client
    fails. `common.Api()` used to be constructed as an argument to `execute`, ahead
    of the target check, turning the documented usage refusal into
    `gateway_not_configured` (exit 2).
    """
    assert k.main(["knowledge", "status", "not-a-uuid", "--json"]) == 1
    assert json.loads(capsys.readouterr().out.strip())["error"]["code"] == "usage_error"
    assert k.main(["admin", "indexing", "show", "--run", "not-a-uuid", "--json"]) == 1
    assert json.loads(capsys.readouterr().out.strip())["error"]["code"] == "usage_error"
