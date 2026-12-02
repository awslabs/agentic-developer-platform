#!/usr/bin/env python3
"""Bind Context evaluation to protected Product fixtures; publish no credentials."""

import argparse
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import re
import subprocess
import sys

def verify_source(source, revision, *, reviewed=True):
    if not re.fullmatch(r"[0-9a-f]{40}", revision):
        raise ValueError("immutable_source_required")
    if reviewed:
        kind = subprocess.check_output(["git", "cat-file", "-t", revision], cwd=source, text=True).strip()
        if kind != "commit" or subprocess.run(["git", "merge-base", "--is-ancestor", revision,
                                                "origin/main"], cwd=source, check=False).returncode:
            raise ValueError("reviewed_main_source_required")
    else:
        actual = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=source, text=True).strip()
        if actual != revision:
            raise ValueError("evaluated_checkout_mismatch")


WAVE_REQUEST = "modules/agent-context/eval/product_context/wave-request.json"


def wave_request(source, revision):
    raw = subprocess.check_output(["git", "show", revision + ":" + WAVE_REQUEST], cwd=source)
    if len(raw) > 4096:
        raise ValueError("wave_request_too_large")
    request = json.loads(raw)
    if (not isinstance(request, dict) or set(request) != {"schema_version", "wave", "request_id"}
            or type(request["schema_version"]) is not int or request["schema_version"] != 1
            or request["wave"] not in ("w1", "w2")
            or not isinstance(request["request_id"], str)
            or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,79}", request["request_id"])):
        raise ValueError("invalid_wave_request")
    return request


def select_execution(source, environment):
    if environment.get("GITHUB_REF") != "refs/heads/main":
        raise ValueError("reviewed_main_event_required")
    revision = environment.get("GITHUB_SHA", "")
    if environment.get("GITHUB_WORKFLOW_SHA") != revision:
        raise ValueError("workflow_source_mismatch")
    verify_source(source, revision)
    verify_source(source, revision, reviewed=False)
    event = environment.get("GITHUB_EVENT_NAME")
    if event == "push":
        mode, wave = "integration", wave_request(source, revision)["wave"]
    elif event == "workflow_dispatch":
        if environment.get("PRODUCT_CONTEXT_REVISION") != revision:
            raise ValueError("workflow_source_mismatch")
        mode, wave = environment.get("PRODUCT_CONTEXT_MODE"), environment.get("PRODUCT_CONTEXT_WAVE")
        if mode not in ("qualify", "integration", "live") or wave not in ("w1", "w2", "w3"):
            raise ValueError("invalid_evaluation_selection")
    else:
        raise ValueError("unsupported_evaluation_event")
    return {"source_revision": revision, "mode": mode, "wave": wave}


def select_wave_run(runs, revision):
    candidates = [row for row in runs if row.get("headSha") == revision and row.get("event") == "push"]
    if not candidates:
        raise ValueError("exact_source_push_run_missing")
    return max(candidates, key=lambda row: row["databaseId"])


def validate_baselines(report, *, require_enhanced=False):
    harness = Path(__file__).resolve().parents[1] / "eval/product_context"
    manifest = (harness / "baseline-tasks.json").read_bytes()
    tasks = json.loads(manifest)["cases"]
    sources = json.loads((harness / "sources.json").read_text())
    baseline = report.get("baselines") or {}
    rows = baseline.get("tasks") or []
    if (baseline.get("schema_version") != 1 or baseline.get("tasks_sha256") != hashlib.sha256(manifest).hexdigest()
            or baseline.get("complete") is not True or len(rows) != len(tasks)):
        return False
    for expected, row in zip(tasks, rows):
        direct, current, decision = (row.get("direct") or {}, row.get("current") or {},
                                     row.get("decision") or {})
        assertions = direct.get("assertions") or {}
        keys = {"fact", "citation_span"} | ({"edge_tokens"} if "edge" in expected["expected"] else set())
        citation = direct.get("citation") or {}
        registered = bool(expected.get("source_name"))
        source = sources[expected["source_name"]] if registered else expected.get("source", {})
        if (row.get("id") != expected["id"] or row.get("kind") != expected["kind"]
                or direct.get("status") != "passed" or set(assertions) != keys
                or not all(value is True for value in assertions.values())
                or citation.get("span") != expected["expected"]["span"]
                or (source.get("sha256") and citation.get("sha256") != source["sha256"])
                or (source.get("revision") and citation.get("revision") != source["revision"])):
            return False
        if registered:
            pins = {"source": source["url"], "revision": source["revision"], "sha256": source["sha256"]}
            if any((observation.get("citation") or {}).get(key) != value
                   for observation in (direct, current) for key, value in pins.items()):
                return False
        if current.get("status") not in (("passed", "failed") if registered else ("unavailable",)):
            return False
        chosen = "current_context" if current.get("status") == "passed" else "direct_repository_search"
        if (decision.get("engine") != chosen or decision.get("observation") !=
                ("current" if chosen == "current_context" else "direct")):
            return False
        current_assertions = current.get("assertions") or {}
        current_keys = {"pinned_bytes", "expected_asset_once", "product_isolation",
                        "source_revision", "citation_span", "expected_fact"}
        if chosen == "current_context" and (set(current_assertions) != current_keys or
                                            not all(value is True for value in current_assertions.values())):
            return False
        if (source.get("git_revision") == "evaluated_source" and
                citation.get("revision") != report.get("revisions", {}).get("source")):
            return False
        if require_enhanced:
            enhanced = row.get("enhanced") or {}
            if registered:
                fixture = (report.get("fixture") or {}).get("products", {}).get(expected["source_name"], {})
                enhanced_assertions = enhanced.get("assertions") or {}
                if (enhanced.get("status") != "passed"
                        or enhanced.get("transport") != "authenticated_product_explain"
                        or enhanced.get("source_id") != fixture.get("asset_id")
                        or enhanced.get("source_revision") != source["revision"]
                        or enhanced.get("source_sha256") != source["sha256"]
                        or set(enhanced_assertions) != {"transport", "pinned_bytes", "expected_source",
                                                        "product_isolation", "source_revision", "citation_span",
                                                        "expected_fact", "evidence_refs", "current_coverage"}
                        or not all(value is True for value in enhanced_assertions.values())
                        or enhanced.get("usage") is not None and not isinstance(enhanced["usage"], dict)):
                    return False
            elif (enhanced.get("status") != "unavailable" or
                  enhanced.get("reason") != "source_not_registered_in_enhanced_context" or
                  enhanced.get("usage") is not None):
                return False
    return True


def validate_fixture(report, journal):
    fixture = report.get("fixture") or {}
    products = journal.get("products") or {}
    source_file = Path(__file__).resolve().parents[1] / "eval/product_context/sources.json"
    expected = json.loads(source_file.read_text())
    pins = {name: {key: source[key] for key in ("url", "sha256", "revision")}
            for name, source in expected.items()}
    return (set(products) == set(pins) and journal.get("source_pins") == pins
            and report.get("fixture_run_id") == fixture.get("run_id") == journal.get("run_id")
            and fixture.get("source_pins") == journal.get("source_pins")
            and fixture.get("products") == {name: {"product_id": row["response"]["product_id"],
                                                   "asset_id": row["asset"]["id"]}
                                               for name, row in products.items() if "asset" in row and "response" in row}
            and all(row.get("cleaned") is True and "asset" in row and "response" in row
                    for row in products.values())
            and bool(journal.get("cleanup_attempts"))
            and journal["cleanup_attempts"][-1] == report.get("cleanup"))


def validate_report(report, mode, wave):
    """Use this workflow revision's manifest, never a supplied accepted flag."""
    harness = Path(__file__).resolve().parents[1] / "eval/product_context"
    sys.path.insert(0, str(harness))
    from oracles import finalize
    from runner import qualification_manifest, selected_cases

    required = (qualification_manifest() if mode == "qualify" else {
        case["id"]: ["selector_executed", "no_skip_or_failure", "process_succeeded"]
        for case in selected_cases(wave)})
    result = finalize(required, report.get("results", []), report.get("cleanup", {}))
    result["accepted"] = (result["accepted"] and report.get("mode") == mode
                          and report.get("wave") == wave
                          and report.get("required_case_ids") == list(required)
                          and report.get("required_assertions") == required
                          and not report.get("incomplete_reason")
                          and (mode == "qualify" or validate_baselines(report, require_enhanced=wave == "w3")))
    return result, required


def private_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as stream:
        json.dump(value, stream, indent=2)


def workflow_provenance(revision, environment):
    """Bind the evaluated checkout and exact Actions attempt for native readers.

    gateway_revision is the native envelope's legacy name for the evaluated
    Gateway source. Installed image evidence remains in the private live report.
    """
    if (not re.fullmatch(r"[0-9a-f]{40}", revision)
            or environment.get("GITHUB_WORKFLOW_SHA") != revision):
        raise ValueError("workflow_source_mismatch")
    ids = [environment.get(key, "") for key in ("GITHUB_RUN_ID", "GITHUB_RUN_ATTEMPT")]
    if any(not re.fullmatch(r"[1-9][0-9]*", value) for value in ids):
        raise ValueError("workflow_attempt_identity_required")
    return {"source_revision": revision, "definition_revision": revision,
            "gateway_revision": revision, "run_id": ids[0], "run_attempt": ids[1]}


def protected_s12_binding(binding, directory):
    if not isinstance(binding, dict):
        raise ValueError("invalid_s12_private_binding")
    config = json.loads(json.dumps(binding))
    prior = config.get("prior_l5")
    if prior is not None:
        if not isinstance(prior, dict) or not isinstance(prior.get("actor"), dict):
            raise ValueError("invalid_prior_actor_binding")
        actor = prior["actor"]
        token = actor.pop("access_token", None)
        if not isinstance(token, str) or not token or len(token) > 8192 or "token_file" in actor:
            raise ValueError("prior_owner_token_required")
        token_path = directory / "prior-owner-token"
        descriptor = os.open(token_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        with os.fdopen(descriptor, "w") as stream:
            stream.write(token)
        actor["token_file"] = str(token_path.resolve())
    return config


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("select", "preflight", "dispatch", "setup", "summarize"))
    parser.add_argument("--directory", type=Path, required=True)
    parser.add_argument("--source", type=Path, required=True)
    args = parser.parse_args()
    source = args.source.resolve()
    directory = args.directory.resolve()
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    if args.action == "select":
        selected = select_execution(source, os.environ)
        with open(os.environ["GITHUB_OUTPUT"], "a") as output:
            for key, value in selected.items():
                output.write(f"{key}={value}\n")
        return
    revision = os.environ["PRODUCT_CONTEXT_REVISION"]
    if args.action in ("preflight", "dispatch"):
        verify_source(source, revision)
        if args.action == "preflight":
            print("Immutable reviewed-main source verified without protected credentials.")
            return
        mode, wave = os.environ["PRODUCT_CONTEXT_MODE"], os.environ["PRODUCT_CONTEXT_WAVE"]
        if mode != "integration" or wave not in ("w1", "w2"):
            raise ValueError("unapproved_automatic_wave")
        if wave_request(source, revision)["wave"] != wave:
            raise ValueError("requested_wave_differs_from_source")
        listed = subprocess.run(["gh", "run", "list", "--workflow", "product-context-evaluation.yml",
                                 "--commit", revision, "--limit", "100", "--json",
                                 "databaseId,headSha,event,status,conclusion"], cwd=source,
                                check=True, capture_output=True, text=True)
        selected = select_wave_run(json.loads(listed.stdout), revision)
        if selected["status"] != "completed" or selected.get("conclusion") == "success":
            print("Exact-source wave run is active or successful; no duplicate created.")
        else:
            subprocess.run(["gh", "run", "rerun", str(selected["databaseId"]), "--failed"],
                           cwd=source, check=True, capture_output=True, text=True)
            print("Retrying the original exact-source push run; failed attempts retained.")
        return
    verify_source(source, revision, reviewed=False)
    if args.action == "setup":
        import boto3

        region = os.environ["PRODUCT_CONTEXT_REGION"]
        role = os.environ["PRODUCT_CONTEXT_CHECKS_ROLE"]
        account = boto3.client("sts", region_name=region).get_caller_identity()["Account"]
        if not re.fullmatch(r"arn:aws:iam::" + account + r":role/adp-[a-z0-9-]+-trusted-checks", role):
            raise ValueError("protected_checks_account_mismatch")
        path = source / "tests/e2e/new_ui/product_fixture_bootstrap.py"
        spec = importlib.util.spec_from_file_location("product_fixture_bootstrap", path)
        bootstrap = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(bootstrap)
        fixture = bootstrap.read_configuration(boto3.client("secretsmanager", region_name=region), "dev")
        bootstrap.validate_configuration(fixture, base_url=fixture["base_url"])
        eks = boto3.client("eks", region_name=region)
        cluster_name = os.environ["PRODUCT_CONTEXT_WORKER_CLUSTER"]
        cluster = eks.describe_cluster(name=cluster_name)["cluster"]
        if cluster["arn"].split(":")[4] != account or cluster["status"] != "ACTIVE":
            raise ValueError("context_cluster_binding_mismatch")
        kubeconfig = directory / "kubeconfig"
        subprocess.run(["aws", "eks", "update-kubeconfig", "--name", cluster_name, "--region", region,
                        "--kubeconfig", str(kubeconfig)], check=True, capture_output=True)
        kubeconfig.chmod(0o600)
        subprocess.run(["kubectl", "--kubeconfig", str(kubeconfig), "-n", "agent-context", "get",
                        "scaledjob", "ingestion-worker", "-o", "name"], check=True, capture_output=True)
        config = {
            "base_url": fixture["base_url"], "credentials": fixture["credentials"],
            "expected_identities": {
                "owner": {"user_id": fixture["owner_subject"], "org_id": fixture["tenant_id"]},
                "nonmember": {"user_id": fixture["nonmember_subject"], "org_id": fixture["nonmember_tenant_id"]},
            },
            "cli": str(source / "modules/gateway/cli/adp"),
            "playwright_module": str(directory / "browser/node_modules/playwright"),
            "kubeconfig": str(kubeconfig), "namespace": "agent-context",
            "worker_service_account": "agent-context-sa", "ingestion_timeout_seconds": 600,
        }
        if "s12" in fixture:
            config["s12"] = protected_s12_binding(fixture["s12"], directory)
        private_json(directory / "target.json", config)
        print("Protected ordinary fixture identities and worker target resolved.")
        return
    mode = os.environ["PRODUCT_CONTEXT_MODE"]
    wave = os.environ["PRODUCT_CONTEXT_WAVE"]
    expected_runs = 2 if mode == "qualify" else 1
    source_harness = source / "modules/agent-context/eval/product_context"
    expected_harness = hashlib.sha256(b"".join(
        path.read_bytes() for path in sorted(source_harness.glob("*")) if path.is_file())).hexdigest()
    reports = []
    for index in range(1, expected_runs + 1):
        report_path = directory / f"run-{index}.json"
        if not report_path.exists():
            continue
        raw = report_path.read_bytes()
        report = json.loads(raw)
        verdict, required = validate_report(report, mode, wave)
        journal_path = directory / f"run-{index}/fixtures.json"
        journal = json.loads(journal_path.read_text()) if journal_path.is_file() else {}
        verdict["accepted"] = (verdict["accepted"] and report.get("revisions", {}).get("source") == revision
                               and report.get("revisions", {}).get("harness_sha256") == expected_harness
                               and validate_fixture(report, journal))
        reports.append({
            "report_sha256": hashlib.sha256(raw).hexdigest(), "accepted": verdict["accepted"],
            "counts": verdict["counts"], "cleanup_status": report.get("cleanup", {}).get("status"),
            "harness_sha256": report.get("revisions", {}).get("harness_sha256"),
            "fixture_run_sha256": hashlib.sha256(str(report.get("fixture_run_id", "")).encode()).hexdigest(),
            "baselines": [{"id": row.get("id"), "direct_status": row.get("direct", {}).get("status"),
                           "current_status": row.get("current", {}).get("status"),
                           "selected": row.get("decision", {}).get("engine")}
                          for row in report.get("baselines", {}).get("tasks", [])],
            "results": [{"case_id": row["case_id"], "status": row["status"] if row.get("status") in
                         {"passed", "failed", "blocked", "skipped", "not_run"} else "failed",
                         "assertions": {key: row.get("assertions", {}).get(key) is True for key in required[row["case_id"]]}}
                        for row in report.get("results", []) if row.get("case_id") in required],
        })
    passed = (len(reports) == expected_runs and
              len({row["fixture_run_sha256"] for row in reports}) == expected_runs and
              all(r["accepted"] and r["cleanup_status"] == "passed" for r in reports))
    public = {"schema_version": 1, "mode": mode, "wave": wave, "accepted": passed,
              **workflow_provenance(revision, os.environ),
              "required_runs": expected_runs, "runs": reports}
    private_json(directory / "public/report.json", public)
    print(json.dumps({"accepted": passed, "observed_runs": len(reports), "required_runs": expected_runs}))
    if not passed:
        raise SystemExit(1)


if __name__ == "__main__":
    try:
        main()
    except Exception as error:
        # AWS exception strings and server responses must not expose private setup.
        print("Context CI setup/report failed: " + type(error).__name__, file=sys.stderr)
        raise SystemExit(1) from None
