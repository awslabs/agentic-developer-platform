"""Evidence-based direct/current baselines, without installing optional engines."""

from __future__ import annotations

import importlib.metadata
import importlib.util
import json
from pathlib import Path
import re
import subprocess
import time
from urllib.request import urlopen

from oracles import digest, evidence_assertions, normalized
from targets import Unavailable

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[3]
TASKS = HERE / "baseline-tasks.json"


def candidates():
    found = importlib.util.find_spec("tree_sitter") is not None
    try:
        metadata = importlib.metadata.metadata("tree-sitter") if found else None
    except importlib.metadata.PackageNotFoundError:
        found, metadata = False, None
    return [{"engine": "tree-sitter", "available": found,
             "version": metadata.get("Version") if metadata else None,
             "license": (metadata.get("License-Expression") or metadata.get("License")) if metadata else None,
             "decision": "not_selected", "reason": "not_required_by_existing_direct_or_current_paths"},
            *({"engine": name, "available": None, "version": None, "license": None,
             "decision": "not_selected", "reason": "not_probed_or_installed"}
              for name in ("OpenWiki", "Graphify", "Understand Anything"))]


def pinned_bytes(task, target, root):
    source = task.get("source")
    if task.get("source_name"):
        name = task["source_name"]
        source = target.journal["source_pins"][name]
        raw = (target.directory / (name + "-source.md")).read_bytes()
        if digest(raw) != source["sha256"]:
            raise Unavailable("baseline_source_digest_mismatch")
        return raw, source
    if "git_revision" in source:
        revision = (subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=root, text=True).strip()
                    if source["git_revision"] == "evaluated_source" else source["git_revision"])
        if not re.fullmatch(r"[0-9a-f]{40}", revision):
            raise Unavailable("baseline_revision_not_immutable")
        raw = subprocess.check_output(["git", "show", f"{revision}:{source['path']}"], cwd=root)
        return raw, {"revision": revision, "path": source["path"], "sha256": digest(raw)}
    if not re.fullmatch(r"[0-9a-f]{40}", source["revision"]) or source["revision"] not in source["url"]:
        raise Unavailable("baseline_revision_not_immutable")
    with urlopen(source["url"], timeout=30) as response:
        raw = response.read(65537)
    if len(raw) > 65536 or digest(raw) != source["sha256"]:
        raise Unavailable("baseline_source_digest_mismatch")
    return raw, source


def evaluate(target, tasks=None, *, root=ROOT):
    """Observe identical pinned tasks; absence of a registered asset is not success."""
    tasks = tasks if tasks is not None else json.loads(TASKS.read_text())["cases"]
    rows = []
    for task in tasks:
        started = time.monotonic()
        raw, source = pinned_bytes(task, target, root)
        text = normalized(raw.decode("utf-8"))
        expected = task["expected"]
        assertions = {"fact": normalized(expected["fact"]) in text,
                      "citation_span": normalized(expected["span"]) in text}
        if "edge" in expected:
            assertions["edge_tokens"] = all(normalized(token) in text for token in expected["edge"])
        direct = {"status": "passed" if all(assertions.values()) else "failed", "assertions": assertions,
                  "citation": {"source": source.get("url", source.get("path")),
                               "revision": source["revision"], "sha256": source["sha256"],
                               "span": expected["span"]},
                  "elapsed_seconds": round(time.monotonic() - started, 6),
                  "usage": {"model_tokens": 0, "usd": 0, "basis": "local_literal_search"}, "model": None}
        current = {"status": "unavailable", "reason": "source_not_registered_in_current_context",
                   "model": target.config.get("model_id"), "usage": None, "elapsed_seconds": None}
        name = task.get("source_name")
        if name and name in target.journal["products"]:
            started = time.monotonic()
            status, payload = target.search(name, expected["fact"])
            fixture = target.journal["products"][name]
            checks = evidence_assertions(payload.get("items", []) if payload else [], fixture,
                                         {**source, "fact": expected["fact"]}, raw)
            current = {"status": "passed" if status == 200 and all(checks.values()) else "failed",
                       "assertions": checks, "citation": direct["citation"],
                       "elapsed_seconds": round(time.monotonic() - started, 6),
                       "usage": payload.get("usage") if payload else None,
                       "model": target.config.get("model_id")}
        choice = ("current_context" if current["status"] == "passed" else
                  "direct_repository_search" if direct["status"] == "passed" else "none")
        rows.append({"id": task["id"], "kind": task["kind"], "direct": direct, "current": current,
                     "decision": {"engine": choice, "observation": ("current" if choice == "current_context" else "direct"),
                                  "reason": ("independent_current_evidence_passed" if choice == "current_context"
                                             else "current_evidence_unavailable_or_failed" if choice != "none"
                                             else "no_supported_baseline")}})
    return {"schema_version": 1, "tasks_sha256": digest(TASKS.read_bytes()),
            "tasks": rows, "candidates": candidates(),
            "complete": bool(rows) and all(row["direct"]["status"] == "passed" for row in rows),
            "qualification": "baseline_only; enhanced and unavailable current capabilities not certified"}
