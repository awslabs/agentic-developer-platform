"""SCN-01–04: pinned structural diffs and advisory impact."""

import httpx
import json
import pytest

from door import server
from door.acl import CallerPrincipal
from door.product_diff_impact import recommend_impact, resolve_diff_changes
from tests.integration.test_product_structure import ScopedObjects, fixture_index, records_for, scoped_artifact
from tests.unit.test_door_auth import identity, token  # noqa: F401


def publication(path, content, revision):
    source = content.encode()
    function_name = "serve" if "serve" in content else "render"
    definition = source.index(function_name.encode())
    def evidence(start, end):
        return [{"start": start, "end": end, "version_id": revision}]
    return {"source_revision": revision, "source_bytes": source, "records": [
        {"record_id": "file-id", "kind": "entity", "payload": {"type": "file", "file": path},
         "evidence_refs": evidence(0, len(source))},
        {"record_id": "function-id", "kind": "entity", "payload": {
            "type": "symbol", "file": path, "name": function_name},
         "evidence_refs": evidence(definition, definition + len(function_name))},
    ]}


@pytest.mark.parametrize(
    "path,old,new,hunk",
    [
        (
            "src/service.py",
            "def serve():\n    return 1\n",
            "def serve():\n    return 2\n",
            "@@ -1,2 +1,2 @@\n def serve():\n-    return 1\n+    return 2\n",
        ),
        (
            "src/service.ts",
            "export function serve() { return 1; }\n",
            "export function serve() { return 2; }\n",
            "@@ -1 +1 @@\n-export function serve() { return 1; }\n+export function serve() { return 2; }\n",
        ),
    ],
)
@pytest.mark.parametrize("paged", [False, True])
def test_known_diff_dependents_and_tests(path, old, new, hunk, paged):
    base = publication(path, old, "base-commit")
    head = publication(path, new, "head-commit")
    for snapshot in (base, head):
        for row in snapshot['records']:
            row['native_ref'] = {'tenant_id': 'tenant-one', 'product_id': 'product-one',
                                 'source_id': 'asset-one', 'native_id': row['record_id'],
                                 'native_revision': snapshot['source_revision']}
    if paged:
        import hashlib

        for snapshot in (base, head):
            content = snapshot["source_bytes"]
            key = (
                "bucket",
                "source/" + snapshot["source_revision"],
                snapshot["source_revision"],
                hashlib.sha256(content).hexdigest(),
            )
            snapshot["source_bytes"] = {
                ("bucket", "unrelated", "v0", "a" * 64): b"unrelated bytes",
                key: content,
            }
            snapshot["source_window_truncated"] = True
            for row in snapshot["records"]:
                for ref in row["evidence_refs"]:
                    ref.update(dict(zip(("bucket", "object_key", "version_id", "sha256"), key)))
    diff = f"diff --git a/{path} b/{path}\n--- a/{path}\n+++ b/{path}\n{hunk}"
    changes = resolve_diff_changes(diff, base, head)
    assert len(changes) == 1
    assert recommend_impact(changes, base, head)["truncated"] is paged
    assert [record["record_id"] for record in changes[0]["base_symbols"]] == ["function-id"]
    assert [record["record_id"] for record in changes[0]["head_symbols"]] == ["function-id"]
    assert changes[0]["base_lines"] == changes[0]["head_lines"] == ([2] if path.endswith(".py") else [1])


def publication_with_callers(path, content, revision, names, calls):
    source = content.encode()
    records = [{"record_id": "file-id", "kind": "entity",
                "payload": {"type": "file", "file": path},
                "evidence_refs": [{"start": 0, "end": len(source), "version_id": revision}]}]
    for name in names:
        start = source.index(name.encode())
        records.append({
            "record_id": name, "kind": "entity",
            "native_ref": {"tenant_id": "tenant-one", "product_id": "product-one",
                           "source_id": "asset-one", "native_id": name, "native_revision": revision},
            "payload": {"type": "symbol", "file": path, "name": name},
            "evidence_refs": [{"start": start, "end": start + len(name), "version_id": revision}],
        })
    for caller, callee in calls:
        start = source.index(callee.encode(), source.index(caller.encode()) + len(caller))
        records.append({
            "record_id": f"edge-{caller}-{callee}", "kind": "edge",
            "from_id": caller, "to_id": callee, "relation_type": "calls",
            "evidence_refs": [{"start": start, "end": start + len(callee), "version_id": revision}],
        })
    return {"source_revision": revision, "source_bytes": source, "records": records}


@pytest.mark.parametrize("path,old,hunk", [
    ("src/service.py", "def first():\n    return 1\ndef second():\n    return 3\n"
     "def caller():\n    return first() + second()\n",
     "@@ -2 +2 @@\n-    return 1\n+    return 2\n"
     "@@ -4 +4 @@\n-    return 3\n+    return 4\n"),
    ("src/service.ts", "function first() { return 1; }\nfunction second() { return 3; }\n"
     "function caller() { return first() + second(); }\n",
     "@@ -1,2 +1,2 @@\n-function first() { return 1; }\n-function second() { return 3; }\n"
     "+function first() { return 2; }\n+function second() { return 4; }\n"),
])
@pytest.mark.parametrize("renamed", [False, True])
def test_independent_function_edits_keep_each_root_and_recorded_caller(path, old, hunk, renamed):
    new_path = path.replace("service", "renamed") if renamed else path
    new = old.replace("return 1", "return 2").replace("return 3", "return 4")
    names, calls = ("first", "second", "caller"), (("caller", "first"), ("caller", "second"))
    base = publication_with_callers(path, old, "base-commit", names, calls)
    head = publication_with_callers(new_path, new, "head-commit", names, calls)
    changes = resolve_diff_changes(f"diff --git a/{path} b/{new_path}\n{hunk}", base, head)
    result = recommend_impact(changes, base, head)
    assert [item["name"] for item in result["changed_entities"]] == ["first", "second"]
    assert [item["name"] for item in result["affected"]] == ["caller"]
    assert all(item["source_revision"] == "head-commit" and item["file"] == new_path
               for item in result["changed_entities"] + result["affected"])
    assert result["affected"][0]["edge_id"] in {"edge-caller-first", "edge-caller-second"}
    assert result["affected"][0]["edge_evidence_refs"]
    assert [item["status"] for item in result["changes"]] == ["renamed" if renamed else "mapped"]
    assert result["omissions"] == []
    assert result["coverage"]["unresolved_changes"] == 0


@pytest.mark.parametrize("versioned_symbols", [False, True])
def test_deleted_and_modified_functions_keep_pinned_roots_and_callers(versioned_symbols):
    path = "tests/test_service.py"
    old = ("def removed():\n    return 1\ndef kept():\n    return 2\n"
           "def removed_caller():\n    return removed()\n"
           "def kept_caller():\n    return kept()\n"
           "def shared_caller():\n    return removed() + kept()\n")
    new = old.split("def kept():", 1)[1].replace("return 2", "return 3")
    new = "def kept():" + new
    names = ("removed", "kept", "removed_caller", "kept_caller", "shared_caller")
    calls = (("removed_caller", "removed"), ("kept_caller", "kept"),
             ("shared_caller", "removed"), ("shared_caller", "kept"))
    base = publication_with_callers(path, old, "base-commit", names, calls)
    head = publication_with_callers(path, new, "head-commit", names[1:],
                                    tuple(call for call in calls if call[1] == "kept"))
    if versioned_symbols:
        for snapshot in (base, head):
            revision = snapshot["source_revision"]
            for record in snapshot["records"]:
                if record.get("payload", {}).get("type") == "symbol":
                    name = record["payload"]["name"]
                    record["record_id"] = f"{revision}:{name}"
                    record["native_ref"]["native_id"] = record["record_id"]
                    record["payload"]["symbol"] = f"scip-python python fixture {revision} {path}/{name}()."
                elif record["kind"] == "edge":
                    record["from_id"] = f"{revision}:{record['from_id']}"
                    record["to_id"] = f"{revision}:{record['to_id']}"
    diff = (f"diff --git a/{path} b/{path}\n@@ -1,4 +1,2 @@\n"
            "-def removed():\n-    return 1\n def kept():\n-    return 2\n+    return 3\n")
    result = recommend_impact(resolve_diff_changes(diff, base, head), base, head)
    assert {(item["name"], item["source_revision"]) for item in result["changed_entities"]} == {
        ("kept", "head-commit"), ("removed", "base-commit"),
    }
    expected_callers = {("kept_caller", "head-commit"), ("removed_caller", "base-commit"),
                        ("shared_caller", "head-commit"), ("shared_caller", "base-commit")}
    assert {(item["name"], item["source_revision"]) for item in result["affected"]} == expected_callers
    assert {(item["name"], item["source_revision"]) for item in result["candidate_tests"]} == expected_callers
    for item in result["changed_entities"] + result["affected"] + result["candidate_tests"]:
        assert item["native_ref"]["native_revision"] == item["source_revision"]
        assert all(ref["version_id"] == item["source_revision"] for ref in item["evidence_refs"])
    for item in result["affected"]:
        callee = "kept" if item["source_revision"] == "head-commit" else "removed"
        assert item["edge_id"] == f"edge-{item['name']}-{callee}"
        assert all(ref["version_id"] == item["source_revision"] for ref in item["edge_evidence_refs"])
    assert {(item["file"], item["source_revision"]) for item in result["components"]} == {
        (path, "head-commit"), (path, "base-commit"),
    }
    assert result["omissions"] == [{
        "old_path": path, "new_path": path, "base_lines": [1, 2], "head_lines": [],
        "base_revision": "base-commit", "head_revision": "head-commit",
        "status": "deleted", "reason": "historical_dependents_only",
    }]
    assert result["coverage"]["unresolved_changes"] == 1
    assert result["coverage"]["test_coverage"] == "incomplete"
    limited = recommend_impact(resolve_diff_changes(diff, base, head), base, head, max_nodes=1)
    assert limited["truncated"]
    assert all(len(limited[group]) <= 1 for group in (
        "changed_entities", "affected", "candidate_tests", "components", "changes", "omissions"))


def test_mixed_global_and_body_edit_retains_impact_and_unindexed_lines():
    path = "src/service.py"
    old = "VALUE = 1\ndef serve():\n    return 1\ndef caller():\n    return serve()\n"
    new = old.replace("VALUE = 1", "VALUE = 2").replace("return 1", "return 2")
    names, calls = ("serve", "caller"), (("caller", "serve"),)
    base = publication_with_callers(path, old, "base-commit", names, calls)
    head = publication_with_callers(path, new, "head-commit", names, calls)
    diff = (f"diff --git a/{path} b/{path}\n@@ -1,3 +1,3 @@\n"
            "-VALUE = 1\n+VALUE = 2\n def serve():\n-    return 1\n+    return 2\n")
    result = recommend_impact(resolve_diff_changes(diff, base, head), base, head)
    assert [item["name"] for item in result["changed_entities"]] == ["serve"]
    assert [item["name"] for item in result["affected"]] == ["caller"]
    assert result["omissions"] == [{
        "old_path": path, "new_path": path, "base_lines": [1], "head_lines": [1],
        "base_revision": "base-commit", "head_revision": "head-commit",
        "status": "unresolved", "reason": "unindexed_region",
    }]
    assert result["coverage"]["unresolved_changes"] == 1
    assert result["changes"][0]["status"] == "mapped"
    assert result["changes"][0]["base_lines"] == result["changes"][0]["head_lines"] == [3]


def test_overlapping_mapping_does_not_hide_an_independent_edit():
    path = "src/service.py"
    old = ("def outer():\n    def nested():\n        return 1\n    return nested()\n"
           "def serve():\n    return 3\ndef caller():\n    return serve()\n")
    new = old.replace("return 1", "return 2").replace("return 3", "return 4")
    names, calls = ("outer", "nested", "serve", "caller"), (("caller", "serve"),)
    base = publication_with_callers(path, old, "base-commit", names, calls)
    head = publication_with_callers(path, new, "head-commit", names, calls)
    diff = (f"diff --git a/{path} b/{path}\n@@ -3 +3 @@\n-        return 1\n+        return 2\n"
            "@@ -6 +6 @@\n-    return 3\n+    return 4\n")
    result = recommend_impact(resolve_diff_changes(diff, base, head), base, head)
    assert [item["name"] for item in result["changed_entities"]] == ["serve"]
    assert [item["name"] for item in result["affected"]] == ["caller"]
    assert result["omissions"] == [{
        "old_path": path, "new_path": path, "base_lines": [3], "head_lines": [3],
        "base_revision": "base-commit", "head_revision": "head-commit",
        "status": "ambiguous", "reason": "multiple_enclosing_symbols",
    }]
    assert result["coverage"]["unresolved_changes"] == 1


def test_unresolved_changes_and_incomplete_coverage():
    base = publication("src/service.py", "def serve():\n    return 1\n", "base-commit")
    head = publication("src/service.py", "def serve():\n    return 2\n", "head-commit")
    with pytest.raises(ValueError, match="Incomplete diff hunk"):
        resolve_diff_changes("diff --git a/src/service.py b/src/service.py\n@@ -1,2 +1,2 @@\n-    return 1\n", base, head)
    with pytest.raises(ValueError, match="does not match indexed revision"):
        resolve_diff_changes("diff --git a/src/service.py b/src/service.py\n@@ -2 +2 @@\n-    return 9\n+    return 2\n", base, head)


def _assert_diff_byte_boundary_and_traversal_bounds():
    base = publication("src/service.py", "def serve():\n    return 1\n", "base-commit")
    head = publication("src/service.py", "def serve():\n    return 2\n", "head-commit")
    hunk = ("diff --git a/src/service.py b/src/service.py\n"
            "@@ -2 +2 @@\n-    return 1\n+    return 2\n")
    filler = "index " + "a" * (32768 - len(hunk.encode()) - len("index \n")) + "\n"
    maximum = "diff --git a/src/service.py b/src/service.py\n" + filler + hunk.split("\n", 1)[1]
    assert len(maximum.encode()) == 32768
    resolved = resolve_diff_changes(maximum, base, head)
    for snapshot in (base, head):
        for record in snapshot["records"]:
            record["native_ref"] = {"tenant_id": "tenant-one", "product_id": "product-one",
                                    "source_id": "asset-one", "native_id": record["record_id"],
                                    "native_revision": snapshot["source_revision"]}
    limited = recommend_impact(resolved, base, head, max_nodes=1, max_depth=0)
    assert len(limited["changed_entities"]) == 1
    assert limited["coverage"]["test_coverage"] == "incomplete"
    with pytest.raises(ValueError, match="32 KiB"):
        resolve_diff_changes(maximum + "x", base, head)
    with pytest.raises(ValueError, match="traversal bounds"):
        recommend_impact(resolved, base, head, max_nodes=201)


def test_diff_byte_boundary_and_traversal_bounds():
    _assert_diff_byte_boundary_and_traversal_bounds()


@pytest.mark.parametrize("kind,status,reason", [
    ("deleted", "deleted", "historical_dependents_only"),
    ("renamed", "renamed", "matched_indexed_symbols"),
    ("unsupported_rename", "unresolved", "unsupported_rename"),
    ("ambiguous", "ambiguous", "multiple_enclosing_symbols"),
    ("unindexed_region", "unresolved", "unindexed_region"),
    ("unindexed_file", "unresolved", "unindexed_file"),
])
def test_scoped_diff_reports_coverage_gaps(kind, status, reason):
    old = "def serve():\n    return 1\n"
    new = "def serve():\n    return 2\n"
    old_path, new_path = "src/service.py", "src/service.py"
    if kind in {"renamed", "unsupported_rename"}:
        new_path = "src/renamed.py"
    if kind == "unsupported_rename":
        new = "def render():\n    return 2\n"
    if kind == "ambiguous":
        old = "def serve():\n    def nested():\n        return 1\n    return nested()\n"
        new = old.replace("return 1", "return 2")
    if kind == "unindexed_region":
        old = "VALUE = 1\ndef serve():\n    return VALUE\n"
        new = old.replace("VALUE = 1", "VALUE = 2")
    base = publication(old_path, old, "base-commit")
    head = publication(new_path, new, "head-commit")
    if kind == "ambiguous":
        for snapshot in (base, head):
            start = snapshot["source_bytes"].index(b"nested")
            snapshot["records"].append({
                "record_id": "nested-id", "kind": "entity", "payload": {
                    "type": "symbol", "file": old_path, "name": "nested"},
                "evidence_refs": [{"start": start, "end": start + 6,
                                   "version_id": snapshot["source_revision"]}],
            })
    if kind == "deleted":
        head["records"] = []
        new_path = old_path
        new = ""
    if kind == "unindexed_file":
        base["records"] = head["records"] = []
    for snapshot in (base, head):
        for record in snapshot["records"]:
            record["native_ref"] = {"tenant_id": "tenant-one", "product_id": "product-one",
                                    "source_id": "asset-one", "native_id": record["record_id"],
                                    "native_revision": snapshot["source_revision"]}
    if kind == "ambiguous":
        hunk = "@@ -3 +3 @@\n-        return 1\n+        return 2\n"
    elif kind == "unindexed_region":
        hunk = "@@ -1 +1 @@\n-VALUE = 1\n+VALUE = 2\n"
    elif kind == "deleted":
        hunk = "@@ -1,2 +0,0 @@\n-def serve():\n-    return 1\n"
    else:
        hunk = "@@ -2 +2 @@\n-    return 1\n+    return 2\n"
    diff = f"diff --git a/{old_path} b/{new_path}\n{hunk}"
    changes = resolve_diff_changes(diff, base, head)
    assert [(change["status"], change["reason"]) for change in changes] == [(status, reason)]
    result = recommend_impact(changes, base, head)
    assert result["changes"][0]["base_revision"] == "base-commit"
    assert result["changes"][0]["head_revision"] == "head-commit"
    assert result["changes"][0]["status"] == status
    if kind == "renamed":
        assert result["omissions"] == []
        assert [item["file"] for item in result["changed_entities"]] == [new_path]
    else:
        assert result["omissions"][0]["reason"] == reason
        assert result["coverage"]["unresolved_changes"] == 1
        if kind == "deleted":
            assert result["changed_entities"][0]["source_revision"] == "base-commit"
        else:
            assert result["affected"] == result["candidate_tests"] == []


def _assert_recorded_callers_and_heuristic_tests_are_separate():
    path = "src/service.py"
    old = "def serve():\n    return 1\n"
    new = "def serve():\n    return 2\n"
    base, head = publication(path, old, "base-commit"), publication(path, new, "head-commit")
    diff = (f"diff --git a/{path} b/{path}\n@@ -1,2 +1,2 @@\n def serve():\n"
            "-    return 1\n+    return 2\n")
    for snapshot in (base, head):
        revision = snapshot["source_revision"]
        origin = {"tenant_id": "tenant-one", "product_id": "product-one",
                  "source_id": "asset-one", "native_revision": revision}
        for record in snapshot["records"]:
            record["native_ref"] = {**origin, "native_id": record["record_id"]}
        offset = len(snapshot["source_bytes"])
        for file_path, symbol_id, symbol in (
            ("src/route.py", "route-id", b"route"),
            ("tests/test_route.py", "test-route-id", b"test_route"),
            ("tests/test_service.py", "test-service-id", b"test_service"),
        ):
            body = b"def " + symbol + b"():\n    pass\n"
            file_id = f"file-{symbol_id}"
            snapshot["records"].extend([
                {"kind": "entity", "record_id": file_id, "native_ref": {**origin, "native_id": file_id},
                 "payload": {"type": "file", "file": file_path},
                 "evidence_refs": [{"start": offset, "end": offset + len(body), "version_id": revision}]},
                {"kind": "entity", "record_id": symbol_id, "native_ref": {**origin, "native_id": symbol_id},
                 "payload": {"type": "symbol", "file": file_path, "name": symbol.decode()},
                 "evidence_refs": [{"start": offset + 4, "end": offset + 4 + len(symbol), "version_id": revision}]},
            ])
            offset += len(body)
            snapshot["source_bytes"] += body
        for caller, callee, span in (("route-id", "function-id", 7), ("test-route-id", "route-id", 39)):
            snapshot["records"].append({
                "kind": "edge", "record_id": f"edge-{caller}", "from_id": caller,
                "to_id": callee, "relation_type": "calls",
                "evidence_refs": [{"start": span, "end": span + 5, "version_id": revision}],
            })
    changes = resolve_diff_changes(diff, base, head)
    result = recommend_impact(changes, base, head)
    assert [(item["name"], item["source_revision"]) for item in result["changed_entities"]] == [
        ("serve", "head-commit")]
    assert {(item["file"], item["source_id"]) for item in result["components"]} == {
        ("src/service.py", "asset-one"), ("src/route.py", "asset-one"),
        ("tests/test_route.py", "asset-one")}
    assert [(item["record_id"], item["distance"], item["edge_id"])
            for item in result["affected"]] == [
                ("route-id", 1, "edge-route-id"), ("test-route-id", 2, "edge-test-route-id")]
    assert {(item["file"], item["reason"]) for item in result["candidate_tests"]} == {
        ("tests/test_route.py", "direct_call"), ("tests/test_service.py", "filename_heuristic")}
    assert all(item["advisory"] and item["source_revision"] == "head-commit"
               and item["evidence_refs"] for item in result["candidate_tests"])
    assert result["affected"][0]["edge_evidence_refs"] == [
        {"start": 7, "end": 12, "version_id": "head-commit"}]
    assert result["coverage"]["test_coverage"] == "incomplete"


def test_recorded_callers_and_heuristic_tests_are_separate():
    _assert_recorded_callers_and_heuristic_tests_are_separate()


@pytest.mark.asyncio
async def test_bounds_legacy_and_advisory_only(monkeypatch, tmp_path):
    """Stable SCN-04 entry point, including the bounds split into focused tests."""
    from unittest.mock import AsyncMock

    from starlette.requests import Request
    from starlette.responses import JSONResponse

    from door.acl import SearchHit

    def forbidden_effect(*args, **kwargs):
        raise AssertionError("Impact recommendations must not execute commands")

    monkeypatch.setattr("subprocess.Popen", forbidden_effect)
    monkeypatch.setattr("os.system", forbidden_effect)
    monkeypatch.chdir(tmp_path)
    _assert_diff_byte_boundary_and_traversal_bounds()
    _assert_recorded_callers_and_heuristic_tests_are_separate()
    assert list(tmp_path.iterdir()) == []

    # Qualified diff support must preserve the existing target-based response.
    backend = AsyncMock(return_value=[SearchHit("org/repo", {
        "repo_id": "org/repo", "file": "caller.py", "source": "code-index-fallback",
    })])
    monkeypatch.setattr(server, "impact", backend)
    monkeypatch.setattr(server.state, "s3_client", object())
    monkeypatch.setattr(server.config, "s3_bucket", "isolated-impact-fixture")
    monkeypatch.setattr(server, "_authorized_structural_request",
                        lambda target, caller: (target, "owned-index/"))
    monkeypatch.setattr(server, "_apply_acl", lambda hits, caller: hits)
    legacy = await server._handle_impact({"target": "org/repo::serve"}, None)
    assert legacy["verdict"] == "contained"
    assert legacy["target"] == "org/repo::serve"
    assert legacy["blast_radius"] == 1
    assert legacy["affected"] == [backend.return_value[0].data]
    assert backend.await_args.args == ("org/repo::serve",)
    assert backend.await_args.kwargs["cross_repo"] is False

    # Exercise the actual HTTP middleware's MCP envelope guard. The transport
    # authentication fixture is separate from these boundary assertions.
    packet = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {
        "name": "impact", "arguments": {"product_id": "product-one", "diff": "diff"}}}
    encoded = json.dumps(packet).encode()
    maximum = encoded + b" " * (65535 - len(encoded))
    next_handler = AsyncMock(return_value=JSONResponse({"reached_mcp": True}))

    async def request(body):
        async def receive():
            return {"type": "http.request", "body": body, "more_body": False}
        return Request({"type": "http", "method": "POST", "path": "/mcp/",
                        "headers": [], "query_string": b""}, receive)

    accepted = await server.authenticate_request(await request(maximum), next_handler)
    assert accepted.status_code == 200
    oversized = await server.authenticate_request(await request(maximum + b" "), next_handler)
    assert oversized.status_code == 422
    assert json.loads(oversized.body)["code"] == "invalid_mcp_envelope"
    assert next_handler.await_count == 1
    assert list(tmp_path.iterdir()) == []


def test_traversal_limits_never_turn_missing_callers_into_complete_coverage():
    base = publication("src/service.py", "def serve():\n    return 1\n", "base-commit")
    head = publication("src/service.py", "def serve():\n    return 2\n", "head-commit")
    result = recommend_impact([], base, head, max_nodes=1, max_depth=0)
    assert result["affected"] == []
    assert result["coverage"] == {"dynamic_calls": "unknown", "test_coverage": "incomplete",
                                  "unresolved_changes": 0}
    with pytest.raises(ValueError, match="traversal bounds"):
        recommend_impact([], base, head, max_depth=9)


async def _exercise_product_diff(tmp_path, monkeypatch, signed_identity, *, foreign):
    product = "00000000-0000-0000-0000-000000000011"
    asset = "00000000-0000-0000-0000-000000000021"
    binding = "00000000-0000-0000-0000-000000000031"
    old_attempt = "00000000-0000-0000-0000-000000000041"
    head_attempt = "00000000-0000-0000-0000-000000000042"
    (tmp_path / "src").mkdir()
    files = []
    objects = {}
    for revision, attempt, value in (("base-commit", old_attempt, "1"),
                                     ("head-commit", head_attempt, "2")):
        (tmp_path / "src/a.py").write_text(f"import os\n\ndef f():\n    return g()\n\ndef g():\n    return {value}\n")
        bundle, records = records_for(tmp_path, fixture_index(tmp_path, revision),
                                      tenant="tenant-one", product=product, asset=asset, revision=revision)
        test_body = b"def test_a():\n    assert True\n"
        artifact = scoped_artifact("tenant-one", product, asset, attempt, revision, "a" * 64, bundle + test_body)
        objects[(artifact["bucket"], artifact["object_key"], artifact["version_id"])] = bundle + test_body
        test_id = f"tenant-one:{product}:{asset}:file:test-a"
        records.append({"record_id": test_id, "kind": "entity", "native_ref": {
            "tenant_id": "tenant-one", "product_id": product, "source_id": asset,
            "native_id": test_id, "native_revision": revision},
            "payload": {"type": "file", "file": "tests/test_a.py"},
            "evidence_refs": [{"start": len(bundle), "end": len(bundle + test_body)}],
            "origin": "extracted", "coverage": {"dynamic_calls": "unknown"},
            "from_id": None, "to_id": None, "relation_type": None})
        if foreign:
            foreign_asset = "00000000-0000-0000-0000-000000000022"
            _, other_records = records_for(tmp_path, fixture_index(tmp_path, revision),
                                           tenant="tenant-two", product="product-two",
                                           asset=foreign_asset, revision=revision)
            other_caller = next(record for record in other_records
                                if record["payload"].get("type") == "symbol"
                                and record["payload"].get("name") == "f")
            local_callee = next(record for record in records
                                if record["payload"].get("type") == "symbol"
                                and record["payload"].get("name") == "g")
            local_call = next(record for record in records if record["kind"] == "edge")
            other_caller["evidence_refs"] = next(record["evidence_refs"] for record in records
                                                  if record["payload"].get("name") == "f")
            records.extend([other_caller, {**local_call,
                            "record_id": f"foreign-edge-{revision}",
                            "native_ref": other_caller["native_ref"],
                            "from_id": other_caller["record_id"], "to_id": local_callee["record_id"]}])
        for record in records:
            record["evidence_refs"] = [{**evidence, **artifact} for evidence in record["evidence_refs"]]
            files.append({"id": revision, "source_revision": revision, "source_hash": "a" * 64,
                          "producer_version": "scip-v1", "configuration_revision": 1,
                          "binding_generation": 1, "artifact_manifest": [artifact],
                          "artifact_attempt": attempt, **record})

    class Pool:
        def getconn(self):
            return self

        def putconn(self, connection):
            assert connection is self

        def cursor(self):
            return self

        def __enter__(self):
            return self

        def __exit__(self, *_):
            pass

        def execute(self, query, parameters):
            if "SELECT id::text, ingestion_attempt_id::text" in query:
                self.rows = ([(asset, head_attempt)] if parameters == ("tenant-one", product, binding)
                             else [])
                return
            assert "p.source_revision=%s" in query and "asset.ingestion_attempt_id=p.attempt_id" not in query
            assert parameters[:3] == ("tenant-one", product, asset)
            columns = ("id", "source_revision", "source_hash", "producer_version", "configuration_revision",
                       "binding_generation", "artifact_manifest", "artifact_attempt", "record_id", "kind",
                       "native_ref", "payload", "evidence_refs", "origin", "coverage", "from_id", "to_id", "relation_type")
            self.description = [type("Column", (), {"name": name}) for name in columns]
            self.rows = [tuple(row[name] for name in columns) for row in files
                         if row["source_revision"] == parameters[3]]

        def fetchall(self):
            return self.rows

    class ACL:
        revoked = False

        def get_allowed_product_assets(self, principal, assets):
            return {asset: head_attempt} if (not self.revoked and principal.product_id == product
                                             and assets == {asset}) else {}

    acl = ACL()
    monkeypatch.setattr(server.state, "acl_store", acl)
    monkeypatch.setattr(server.state, "db_pool", Pool())
    monkeypatch.setattr(server.state, "s3_client", ScopedObjects(objects))
    monkeypatch.setattr(server.config, "s3_bucket", "fixture-bucket")
    principal = CallerPrincipal(owner_sub="member", tenant_id="tenant-one", product_id=product, run_bound=True)
    diff = ("diff --git a/src/a.py b/src/a.py\n@@ -6,2 +6,2 @@\n def g():\n"
            "-    return 1\n+    return 2\n")
    arguments = {"product_id": product, "source_binding_id": binding,
                 "base_revision": "base-commit", "head_revision": "head-commit", "diff": diff}
    result = await server._dispatch_tool("impact", arguments, {}, principal)
    assert "base_revision" in result, result
    assert result["base_revision"] == "base-commit" and result["head_revision"] == "head-commit"
    assert [entry["name"] for entry in result["changed_entities"]] == ["g"]
    assert [entry["name"] for entry in result["affected"]] == ["f"]
    assert result["affected"][0]["edge_evidence_refs"][0]["version_id"] == "head-commit"
    assert [(entry["file"], entry["reason"]) for entry in result["candidate_tests"]] == [
        ("tests/test_a.py", "filename_heuristic")]
    if foreign:
        assert result["omissions"][0]["reason"] == "excluded_cross_source_records"
        assert result["coverage"]["unresolved_changes"] == 1
        assert "tenant-two" not in json.dumps(result)
        assert "product-two" not in json.dumps(result)
    assert len(server.state.s3_client.requests) == 2
    body = json.dumps({"name": "impact", "arguments": arguments}).encode()
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=server.app), base_url="http://localhost") as client:
        response = await client.post("/call", content=body, headers={
            "x-adp-door-identity": token(signed_identity, path="/call", body=body, product_id=product,
                                         tenant_id="tenant-one"), "content-type": "application/json"})
    assert response.status_code == 200
    assert response.json() == result
    missing = {**arguments, "diff": ("diff --git a/src/missing.py b/src/missing.py\n"
                                      "@@ -1 +1 @@\n-def missing(): pass\n+def missing(): return 1\n")}
    missing_body = json.dumps({"name": "impact", "arguments": missing}).encode()
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=server.app), base_url="http://localhost") as client:
        response = await client.post("/call", content=missing_body, headers={
            "x-adp-door-identity": token(signed_identity, path="/call", body=missing_body, product_id=product,
                                         tenant_id="tenant-one"), "content-type": "application/json"})
    assert response.status_code == 200
    unknown = response.json()
    assert unknown["omissions"][0]["reason"] == "unindexed_file"
    assert unknown["changes"][0]["status"] == "unresolved"
    assert unknown["affected"] == unknown["candidate_tests"] == []
    assert unknown["coverage"]["test_coverage"] == "incomplete"
    if foreign:
        reads = len(server.state.s3_client.requests)
        other = CallerPrincipal(owner_sub="member", tenant_id="tenant-two", product_id=product, run_bound=True)
        denied = await server._dispatch_tool("impact", arguments, {}, other)
        assert denied["code"] == "product_structure_not_found"
        denied = await server._dispatch_tool("impact", {**arguments, "source_binding_id": (
            "00000000-0000-0000-0000-000000000032")}, {}, principal)
        assert denied["code"] == "product_structure_not_found"
        acl.revoked = True
        denied = await server._dispatch_tool("impact", arguments, {}, principal)
        assert denied["code"] == "product_structure_not_found"
        assert len(server.state.s3_client.requests) == reads


@pytest.mark.asyncio
@pytest.mark.door_auth
async def test_pinned_product_diff_uses_archive_and_current_authority(tmp_path, monkeypatch, identity):  # noqa: F811
    await _exercise_product_diff(tmp_path, monkeypatch, identity, foreign=False)


@pytest.mark.asyncio
@pytest.mark.door_auth
async def test_scope_and_false_cross_repo_edges(tmp_path, monkeypatch, identity):  # noqa: F811
    await _exercise_product_diff(tmp_path, monkeypatch, identity, foreign=True)
