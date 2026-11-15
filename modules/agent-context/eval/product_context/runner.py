#!/usr/bin/env python3
"""Fail-closed Product Context evaluation. Reports are private, not publishable."""

from __future__ import annotations

import argparse
from copy import deepcopy
from datetime import UTC, datetime
import json
from pathlib import Path
import subprocess
import sys
import time
import xml.etree.ElementTree as ET

from oracles import digest, evidence_assertions, finalize, normalized, result
from engines import evaluate as evaluate_baselines
from targets import Target, Unavailable, unpack, write_private

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[3]
EVIDENCE = ["pinned_bytes", "expected_asset_once", "product_isolation", "source_revision",
            "citation_span", "expected_fact"]
SOURCES = json.loads((HERE / "sources.json").read_text())


def qualification_manifest():
    required = {"identity": ["owner_bound", "foreign_bound", "ordinary_users", "different_tenants"]}
    for name in SOURCES:
        for transport in ("api", "mcp", "ui"):
            required[f"{name}:{transport}"] = EVIDENCE + ["transport"]
        required[f"{name}:cli"] = ["transport", "asset_id", "source_digest", "indexed"]
        required[f"{name}:worker"] = ["complete", "verified_stages", "service_identity", "immutable_image"]
        required[f"{name}:denial"] = ["api_denied", "cli_denied", "mcp_denied"]
    required["fault_controls"] = ["wrong_product", "fabricated_citation", "stale_revision",
                                  "missing_assertion", "skipped_selector", "failed_cleanup",
                                  "missing_capability"]
    return required


def fault_controls(items, fixture, source, raw):
    checks = {}
    for fault in ("wrong_product", "fabricated_citation", "stale_revision"):
        altered = deepcopy(items)
        if fault == "wrong_product":
            altered[0]["asset"]["product_id"] = "00000000-0000-0000-0000-000000000000"
        elif fault == "fabricated_citation":
            altered[0]["excerpt"] = "This fabricated fact has no matching span in the independent pinned source."
        else:
            altered[0]["asset"]["source_ref"] = source["url"].replace(source["revision"], "0" * 40)
        checks[fault] = not all(evidence_assertions(altered, fixture, source, raw).values())
    required = {"control": ["fact", "scope"]}
    good = {"status": "passed", "assertions": {"owned": True}}
    checks["missing_assertion"] = not finalize(required, [result("control", {"fact": True})], good)["accepted"]
    checks["skipped_selector"] = not finalize(required, [result("control", {}, status="skipped")], good)["accepted"]
    checks["failed_cleanup"] = not finalize(required, [result("control", {"fact": True, "scope": True})],
                                          {"status": "failed", "assertions": {"owned": False}})["accepted"]
    checks["missing_capability"] = not finalize({**required, "future_capability": ["supported_fact"]},
                                                [result("control", {"fact": True, "scope": True}),
                                                 result("future_capability", {}, status="blocked")], good)["accepted"]
    return checks


def mcp_items(payload):
    items = []
    for hit in payload.get("results", []):
        excerpt = hit.get("chunk_text", "")
        # The native tool serializer may JSON-escape string contents once.
        try:
            excerpt = json.loads('"' + excerpt + '"')
        except ValueError:
            pass
        items.append({"asset": {"id": hit.get("asset_id"), "product_id": hit.get("product_id"),
                                "source_ref": hit.get("source_ref")}, "excerpt": excerpt})
    return items


def authenticate_target(target):
    owner = target.login("owner")
    foreign = target.login("nonmember")
    expected = target.config["expected_identities"]
    identity = {"owner_bound": all(owner.get(k) == v for k, v in expected["owner"].items()),
                "foreign_bound": all(foreign.get(k) == v for k, v in expected["nonmember"].items()),
                "ordinary_users": owner.get("is_admin") is False and foreign.get("is_admin") is False,
                "different_tenants": owner.get("org_id") != foreign.get("org_id")}
    if not all(identity.values()):
        raise Unavailable("fixture_identity_mismatch")
    for actor in ("owner", "nonmember"):
        target.clients(actor)
    return identity


def qualify(target, record):
    record("identity", authenticate_target(target))
    target.setup(SOURCES)
    for name, source in SOURCES.items():
        print("Observing owned fixture: " + name, flush=True)
        fixture = target.journal["products"][name]
        raw = (target.directory / (name + "-source.md")).read_bytes()
        state = target.wait_indexed(name)
        workers = target.worker(state)
        record(name + ":worker", {
            "complete": state.get("status") == "complete" and bool(state.get("run_id")),
            "verified_stages": {s["stage"] for s in state.get("stages", []) if s["status"] == "verified"}
                               >= {"fetch", "s3_upload", "embed_vectors"},
            "service_identity": all(w["service_account"] == target.config["worker_service_account"] for w in workers),
            "immutable_image": all(w["images"] and all("@sha256:" in image for image in w["images"]) for w in workers),
        }, evidence={"run_id": state.get("run_id"), "workers": workers})
        status, payload = target.search(name, source["query"])
        items = payload.get("items", []) if payload else []
        record(name + ":api", {**evidence_assertions(items, fixture, source, raw), "transport": status == 200})
        if name == "owner" and items:
            record("fault_controls", fault_controls(items, fixture, source, raw))
        rc, cli = target.cli_show(name)
        detail = cli.get("detail", {})
        record(name + ":cli", {"transport": rc == 0 and cli.get("status") == "ok",
                              "asset_id": detail.get("id") == fixture["asset"]["id"],
                              "source_digest": detail.get("source_ref_sha256") == digest(
                                  json.dumps(source["url"], sort_keys=True, separators=(",", ":")).encode()),
                              "indexed": detail.get("status") == "complete"})
        args = {"scope": "docs", "product_id": fixture["response"]["product_id"],
                "query": source["query"], "limit": 20}
        wrapper, receipt = target.mcp("knowledge___search", args)
        payload = unpack(receipt)
        record(name + ":mcp", {**evidence_assertions(mcp_items(payload), fixture, source, raw),
                              "transport": not wrapper.get("isError") and receipt.get("status") == "confirmed"},
               evidence={"execution_id": receipt.get("execution_id"), "usage": payload.get("embedding_usage")})
        ui = target.browser(name, source["query"])
        record(name + ":ui", {**evidence_assertions(ui["payload"].get("items", []), fixture, source, raw),
                             "transport": ui["status"] == 200
                             and ui["request"].get("product_id") == fixture["response"]["product_id"]
                             and any(normalized(source["fact"]) in normalized(t) for t in ui["visible"])})
        denied, _ = target.search(name, source["query"], actor="nonmember")
        rc, cli = target.cli_show(name, actor="nonmember")
        wrapper, receipt = target.mcp("knowledge___search", args, actor="nonmember")
        error_text = json.dumps(receipt)
        record(name + ":denial", {"api_denied": denied in (403, 404),
                                 "cli_denied": rc != 0 and cli.get("status") == "failed"
                                 and (cli.get("error", {}).get("code") in ("forbidden", "not_found", "http_403", "http_404")
                                      or any(f"HTTP {code} " in cli.get("error", {}).get("message", "") for code in (403, 404))),
                                 "mcp_denied": wrapper.get("isError") is True
                                 and ("403" in error_text or "404" in error_text)})


def selected_cases(wave):
    order = ["w1", "w2", "w3"]
    return [case for case in json.loads((HERE / "cases.json").read_text())["cases"]
            if order.index(case["wave"]) <= order.index(wave)]


def fixture_provenance(target):
    return {"run_id": target.journal["run_id"],
            "source_pins": target.journal["source_pins"],
            "products": {name: {"product_id": owned["response"]["product_id"],
                                 "asset_id": owned["asset"]["id"]}
                         for name, owned in target.journal["products"].items()}}


def execute_case(case, directory, config, mode, fixture_directory=None):
    """Run the published exact selector. Missing, skipped or empty tests fail.

    Future cases must be implemented in the named tests. This adapter supplies
    real private target configuration; it never accepts a precomputed verdict.
    """
    selector = case["selector"]
    if not (ROOT / selector.split("::")[0]).is_file():
        return {}, "blocked", {"reason": "selector_not_implemented"}
    junit = (directory / (case["id"] + ".xml")).resolve()
    junit.unlink(missing_ok=True)  # A prior attempt is never this process's result.
    import os
    env = dict(os.environ, ADP_CONTEXT_TARGET_CONFIG=str(config.resolve()), ADP_CONTEXT_EVAL_MODE=mode)
    if fixture_directory is not None:
        env["ADP_CONTEXT_FIXTURE_JOURNAL"] = str((fixture_directory / "fixtures.json").resolve())
    filename, separator, test = selector.partition("::")
    if filename.startswith("modules/gateway/frontend/") and filename.endswith((".test.ts", ".test.tsx")):
        cwd = ROOT / "modules/gateway/frontend"
        command = [str(cwd / "node_modules/.bin/vitest"), "run", str((ROOT / filename).relative_to(cwd)),
                   "--reporter=junit", "--outputFile=" + str(junit)]
    else:
        module = "gateway" if filename.startswith("modules/gateway/") else "agent-context"
        cwd = ROOT / "modules" / module
        local_selector = str((ROOT / filename).relative_to(cwd)) + (separator + test if separator else "")
        # Keep each suite's tests package and application imports on the evaluated
        # checkout, including when the workflow itself runs from newer main.
        env["PYTHONPATH"] = os.pathsep.join(str(path) for path in (
            cwd, ROOT / "modules/gateway", ROOT / "modules/agent-context",
            ROOT / "modules/L5-services/src", ROOT / "libs/python/adp-common/src"))
        command = [sys.executable, "-m", "pytest", "-o", "addopts=", local_selector,
                   "--junitxml=" + str(junit), "-q"]
    with (directory / (case["id"] + ".log")).open("w") as log:
        proc = subprocess.run(command, cwd=cwd, env=env, stdout=log, stderr=log, timeout=900)
    tests = list(ET.parse(junit).iter("testcase")) if junit.exists() else []
    assertions = {"selector_executed": bool(tests),
                  "no_skip_or_failure": bool(tests) and all(not any(t.find(k) is not None for k in ("skipped", "failure", "error")) for t in tests),
                  "process_succeeded": proc.returncode == 0}
    return assertions, None, {"junit_sha256": digest(junit.read_bytes()) if junit.exists() else None}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mode", choices=("qualify", "integration", "live"), required=True)
    parser.add_argument("--wave", choices=("w1", "w2", "w3"), required=True)
    parser.add_argument("--target-config", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args(argv)
    args.output.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    directory = args.output.parent / args.output.stem
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    start = time.monotonic()
    required = (qualification_manifest() if args.mode == "qualify" else
                {c["id"]: ["selector_executed", "no_skip_or_failure", "process_succeeded"] for c in selected_cases(args.wave)})
    report = {"schema_version": 1, "mode": args.mode, "wave": args.wave,
              "started_at": datetime.now(UTC).isoformat(), "required_case_ids": list(required),
              "required_assertions": required, "results": [],
              "revisions": {"source": subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip(),
                            "harness_sha256": digest(b"".join(p.read_bytes() for p in sorted(HERE.glob("*")) if p.is_file())),
                            "cases_sha256": digest((HERE / "cases.json").read_bytes())},
              "usage": {"usd": None, "settlement": "requires_authoritative_ledger"}}

    def record(key, assertions, *, status=None, evidence=None):
        report["results"].append(result(key, assertions, status=status, evidence=evidence))
        write_private(args.output, report)

    target = None
    cleanup = {"status": "failed", "assertions": {"cleanup_observed": False}}
    try:
        if args.mode == "qualify":
            target = Target(args.target_config, directory)
            qualify(target, record)
            report["fixture"] = fixture_provenance(target)
        else:
            target = Target(args.target_config, directory)
            report["fixture_identity"] = authenticate_target(target)
            target.setup(SOURCES)
            report["fixture"] = fixture_provenance(target)
            for case in selected_cases(args.wave):
                assertions, status, evidence = execute_case(case, directory, args.target_config, args.mode,
                                                            target.directory)
                record(case["id"], assertions, status=status, evidence=evidence)
            report["baselines"] = evaluate_baselines(target, include_enhanced=args.wave == "w3")
            if not report["baselines"]["complete"]:
                report["incomplete_reason"] = "pinned_baseline_incomplete"
    except Exception as exc:
        report["incomplete_reason"] = str(exc) if isinstance(exc, Unavailable) else type(exc).__name__
    finally:
        if target is not None:
            report["fixture_run_id"] = target.journal["run_id"]
            try:
                cleanup = target.cleanup()
            except Exception as exc:
                report["incomplete_reason"] = "cleanup_observer_failed:" + type(exc).__name__
        report["cleanup"] = cleanup
        report["elapsed_seconds"] = round(time.monotonic() - start, 3)
        report.update(finalize(required, report["results"], cleanup))
        if report.get("incomplete_reason"):
            report["accepted"] = False
        write_private(args.output, report)
    print(json.dumps({k: report[k] for k in ("accepted", "counts", "elapsed_seconds")}))
    return 0 if report["accepted"] else 1


if __name__ == "__main__":
    sys.exit(main())
