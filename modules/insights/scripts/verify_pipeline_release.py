"""Check privately captured pipeline-release observations against a provider oracle.

This module does not fetch sources, drive a browser, or perform live acceptance.
Those observations must be captured independently by the authorized live runner.
"""

import argparse
from collections import Counter
import json
import os
from pathlib import Path


ROW_FIELDS = (
    "provider", "native_id", "source_name", "url", "started_at", "finished_at",
    "duration_seconds", "status", "result", "original_status", "original_result",
)

SOURCE_REF = {field: str for field in ("tenant_id", "project_id", "source_connection_id",
                                     "record_type", "record_id", "record_revision")}
GITHUB_SOURCE_REF = {**SOURCE_REF, "run_id": str, "run_attempt": int}
ROW_SCHEMA = {"provider": str, "native_id": str, "source_ref": SOURCE_REF,
              "duration_seconds": (int, float, type(None))}
ROW_SCHEMA.update({field: (str, type(None)) for field in ROW_FIELDS if field not in ROW_SCHEMA})
RECEIPT_SCHEMA = {"content_digest": str, "batch_id": (str, type(None))}
COVERAGE_SOURCE = {"provider": str, "connection_id": str, "scope": str, "binding_id": str,
                   "binding_generation": int, "binding_revision": int, "input_receipts": [RECEIPT_SCHEMA]}
REFRESH_SCHEMA = {"state": str, "content_digest": (str, type(None)), "reason": (str, type(None))}
PAGE_SCHEMA = {"schema_version": str, "product_id": str, "project_id": str, "dataset_version": str,
               "as_of": str, "window": {"start": str, "end": str},
               "coverage": {"status": str, "reasons": [str], "sources": [COVERAGE_SOURCE],
                            "refresh": (REFRESH_SCHEMA, type(None))},
               "items": [ROW_SCHEMA], "next_cursor": (str, type(None))}
NULLABLE_FIELDS = set(ROW_FIELDS) - {"provider", "native_id"}


def _contract(value, schema, path, errors):
    if isinstance(schema, dict):
        if not isinstance(value, dict):
            errors.append(f"{path}: expected object")
            return
        if (path.endswith(".source_ref") and isinstance(value.get("record_id"), str)
                and value["record_id"].startswith("github:GithubRun:")):
            schema = GITHUB_SOURCE_REF
        for key in sorted(schema.keys() | value.keys()):
            if key not in schema or key not in value:
                errors.append(f"{path}.{key}: unexpected or missing field")
            else:
                _contract(value[key], schema[key], f"{path}.{key}", errors)
    elif isinstance(schema, list):
        if not isinstance(value, list):
            errors.append(f"{path}: expected array")
        else:
            for index, item in enumerate(value):
                _contract(item, schema[0], f"{path}[{index}]", errors)
    elif isinstance(schema, tuple) and isinstance(schema[0], dict):
        if value is not None:
            _contract(value, schema[0], path, errors)
    elif type(value) not in (schema if isinstance(schema, tuple) else (schema,)):
        errors.append(f"{path}: wrong type or nullability")


def _rows(rows):
    if not isinstance(rows, list):
        raise ValueError("rows must be a list")
    result = []
    for row in rows:
        if not isinstance(row, dict) or any(field not in row for field in ROW_FIELDS):
            raise ValueError("a pipeline row is missing required fields")
        source = row.get("source_ref")
        if not isinstance(source, dict) or any(field not in source for field in (
                "tenant_id", "project_id", "source_connection_id", "record_type", "record_id", "record_revision")):
            raise ValueError("a pipeline row is missing source lineage")
        if source["record_type"] != "cicd_pipelines" or source["record_id"] != row["native_id"]:
            raise ValueError("pipeline row does not match its source reference")
        if row["provider"] == "github":
            if (not row["native_id"].startswith("github:GithubRun:")
                    or not isinstance(source.get("run_id"), str) or not source["run_id"].isdecimal()
                    or type(source.get("run_attempt")) is not int or not 1 <= source["run_attempt"] <= 5
                    or row["native_id"].rsplit(":", 2)[-2:] != [source["run_id"], str(source["run_attempt"])]):
                raise ValueError("GitHub row does not match its attempt provenance")
        result.append(tuple(row[field] for field in ROW_FIELDS) + tuple(source[field] for field in (
            "tenant_id", "project_id", "source_connection_id", "record_type", "record_id", "record_revision")) +
            ((source["run_id"], source["run_attempt"]) if row["provider"] == "github" else ()))
    return Counter(result)


def verify_product_journey(evidence):
    """Return product-stage assertions for independently captured observations.

    A fixture pass demonstrates only the checker's behavior, not a live journey.
    """
    oracle = evidence["provider_oracle"]
    if oracle.get("origin") != "independent_provider_read" or not oracle.get("source_revisions"):
        raise ValueError("independent provider oracle and source revisions are required")
    expected = _rows(oracle["expected_rows"])
    dataset = _rows(evidence["dataset_rows"])
    pages = evidence["api_pages"]
    if not isinstance(pages, list) or not pages:
        raise ValueError("at least one API page is required")
    errors = []
    _contract(pages, [PAGE_SCHEMA], "api_pages", errors)
    if errors:
        raise ValueError("; ".join(errors))
    request = evidence["request"]
    api_rows = []
    versions = set()
    for index, page in enumerate(pages):
        if (page.get("schema_version") != "pipeline-history/1.0" or
                page.get("product_id") != request["product_id"] or
                page.get("project_id") != request["project_id"] or
                page.get("window") != request["window"] or
                page.get("coverage", {}).get("status") != "complete" or
                page.get("coverage", {}).get("refresh") is not None and
                page["coverage"]["refresh"].get("state") != "published"):
            raise ValueError("API page does not match the published request")
        if index < len(pages) - 1 and not page.get("next_cursor"):
            raise ValueError("missing cursor before the final API page")
        versions.add(page["dataset_version"])
        api_rows.extend(page["items"])
    if pages[-1].get("next_cursor") is not None or len(versions) != 1:
        raise ValueError("API pages do not terminate on one dataset version")
    digest = evidence["job_receipt"]["content_digest"]
    selected = {(source["provider"], source["connection_id"])
                for source in pages[0]["coverage"]["sources"]}
    if (not digest or not 1 <= len(selected) <= 20
            or len(selected) != len(pages[0]["coverage"]["sources"])
            or any(source["provider"] not in ("gitlab", "jenkins", "github")
                   for source in pages[0]["coverage"]["sources"]) or not all(
            {(source["provider"], source["connection_id"]) for source in page["coverage"]["sources"]} == selected and
            all(any(receipt["content_digest"] == digest for receipt in source["input_receipts"])
                for source in page["coverage"]["sources"]) for page in pages)):
        raise ValueError("published job receipt is absent from the selected sources")
    browser = evidence["browser_observation"]
    if browser.get("refresh_clicked") is not True or browser.get("job_state") != "published":
        raise ValueError("browser refresh and published job observations are required")
    observed = {
        "dataset": dataset, "api": _rows(api_rows), "browser": _rows(browser["visible_rows"]),
    }
    return [{"check": name, "status": "pass" if rows == expected else "fail",
             "expected_count": sum(expected.values()), "observed_count": sum(rows.values())}
            for name, rows in observed.items()]


def verify_product_recovery(evidence):
    """Compare pinned before/replay/restart observations without triggering a restart."""
    recovery = evidence["recovery"]
    before = recovery["before"]
    baseline = _rows(before["rows"])
    fields = ("request_key", "job_id", "content_digest", "batch_id",
              "dataset_version", "snapshot_pointer")
    for field in fields:
        if not isinstance(before.get(field), str) or not before[field]:
            raise ValueError(f"missing pinned recovery field: {field}")
    checks = []
    for phase in ("replay", "after_restart"):
        observed = recovery[phase]
        observed_rows = _rows(observed["rows"])
        checks.append({"check": phase,
                       "status": "pass" if all(observed.get(field) == before[field] for field in fields)
                       and observed_rows == baseline else "fail",
                       "expected_count": sum(baseline.values()),
                       "observed_count": sum(observed_rows.values())})
    return checks


def verify_product_denial(evidence):
    """Check captured cross-scope, revoked and disabled readbacks for leaks."""
    scenarios = evidence["denial"]
    protected_marker = scenarios["protected_marker"]
    if not isinstance(protected_marker, str) or len(protected_marker) < 8:
        raise ValueError("a distinct protected marker is required")
    checks = []
    for scenario, layers in (("cross_project", ("source", "dataset", "api")),
                             ("revoked", ("source", "dataset", "api")),
                             ("feature_disabled", ("dataset", "api"))):
        observation = scenarios[scenario]
        for layer in layers:
            response = observation[layer]
            if not isinstance(response.get("body"), str) or not isinstance(response.get("items"), list):
                raise ValueError(f"{scenario} {layer} readback is missing")
            checks.append({"check": f"{scenario}.{layer}", "status": "pass" if
                           response.get("status_code") in (403, 404) and not response["items"] and
                           protected_marker not in response["body"] else "fail"})
        browser = observation["browser"]
        if not isinstance(browser.get("visible_rows"), list) or not isinstance(browser.get("text"), str):
            raise ValueError(f"{scenario} browser readback is missing")
        expected_state = "disabled" if scenario == "feature_disabled" else "unavailable"
        checks.append({"check": f"{scenario}.browser", "status": "pass" if
                       browser.get("state") == expected_state and browser.get("refresh_available") is False and
                       not browser["visible_rows"] and protected_marker not in browser["text"] else "fail"})
    return checks


def verify_product_contract(evidence):
    """Enumerate actual API shape errors and missing-source-field mismatches."""
    errors = []
    pages = evidence["api_pages"]
    _contract(pages, [PAGE_SCHEMA], "api_pages", errors)
    api_rows = []
    if isinstance(pages, list):
        for page in pages:
            if isinstance(page, dict) and isinstance(page.get("items"), list):
                api_rows.extend(row for row in page["items"] if isinstance(row, dict))
    missing = evidence["provider_oracle"]["missing_fields"]
    if not missing:
        errors.append("provider_oracle.missing_fields: no unavailable source fields checked")
    rendered = evidence["browser_observation"]["unavailable_fields"]
    for index, record in enumerate(missing):
        fields = record["fields"]
        if not fields or any(field not in NULLABLE_FIELDS for field in fields):
            errors.append(f"missing_fields[{index}]: invalid nullable field selection")
            continue
        matching = [row for row in api_rows
                    if row.get("provider") == record["provider"] and row.get("native_id") == record["native_id"]]
        for field in fields:
            if len(matching) != 1 or matching[0].get(field, object()) is not None:
                errors.append(f"missing_fields[{index}].{field}: API invented source value")
            if rendered.get(f"{record['provider']}:{record['native_id']}:{field}") != "Unavailable":
                errors.append(f"missing_fields[{index}].{field}: browser did not show Unavailable")
    return {"check": "api_browser_contract", "status": "fail" if errors else "pass", "errors": errors}


def verify_product_cleanup(evidence):
    """Reconcile run-owned resources against the initial private inventory."""
    inventory = evidence["cleanup"]
    retained = inventory["initial_retained"]
    owned = inventory["initial_owned"]
    final = inventory["final_resources"]
    exceptions = inventory["retained_owned_reasons"]
    if any(not isinstance(value, list) or len(value) != len(set(value)) or
           any(not isinstance(item, str) or not item for item in value)
           for value in (retained, owned, final)) or set(retained) & set(owned):
        raise ValueError("inventory requires distinct, named resources")
    if not isinstance(exceptions, dict) or any(not isinstance(reason, str) or not reason.strip()
                                            for reason in exceptions.values()):
        raise ValueError("retained owned resources require explicit reasons")
    expected = set(retained) | set(exceptions)
    errors = []
    if set(exceptions) - set(owned):
        errors.append("retention exception is not run-owned")
    if set(final) != expected:
        errors.append("final inventory does not match intended retained resources")
    if inventory["override_restored"] is not True:
        errors.append("temporary override was not restored")
    if inventory["final_feature_state"] not in ("enabled", "disabled"):
        errors.append("final feature state was not recorded")
    return {"check": "cleanup", "status": "fail" if errors else "pass", "errors": errors,
            "retained_count": len(final), "removed_owned_count": len(set(owned) - set(exceptions))}


CHECKS = {"AC-01": verify_product_journey, "AC-02": verify_product_recovery,
          "AC-03": verify_product_denial, "AC-04": verify_product_contract,
          "AC-05": verify_product_cleanup}
SCENARIOS = {"SCN-01": ("AC-01", "AC-04"), "SCN-02": ("AC-02", "AC-03"),
             "SCN-03": ("AC-05",)}


def report_product(evidence):
    """Summarize supplied observations; never attest that capture was live."""
    kind = evidence.get("evidence_kind")
    if kind not in ("fixture", "operator-captured"):
        raise ValueError("evidence_kind must be fixture or operator-captured")
    revisions = evidence.get("revisions", {})
    digests = evidence.get("artifact_digests", {})
    metadata_ready = (isinstance(revisions, dict) and
                      all(isinstance(revisions.get(key), str) and revisions[key]
                          for key in ("source", "image", "schema", "requirements")) and
                      isinstance(digests, dict) and bool(digests) and
                      all(isinstance(value, str) and value for value in digests.values()))
    criteria = {}
    for criterion, check in CHECKS.items():
        try:
            assertions = check(evidence)
            assertions = assertions if isinstance(assertions, list) else [assertions]
            state = "pass" if metadata_ready and all(item["status"] == "pass" for item in assertions) else "fail"
        except KeyError as error:
            assertions = [{"check": criterion, "status": "not-run", "reason": f"missing {error.args[0]}"}]
            state = "not-run"
        except (TypeError, ValueError) as error:
            assertions = [{"check": criterion, "status": "fail", "reason": str(error)}]
            state = "fail"
        criteria[criterion] = {"status": state, "assertions": assertions}
    if not metadata_ready:
        criteria["AC-05"]["status"] = "fail"
        criteria["AC-05"]["assertions"].append({"check": "revisions_and_digests", "status": "fail",
                                                 "reason": "source/image/schema/requirements revisions and artifact digests required"})
    scenarios = {scenario: "pass" if all(criteria[key]["status"] == "pass" for key in keys)
                 else "not-run" if any(criteria[key]["status"] == "not-run" for key in keys)
                 else "fail" for scenario, keys in SCENARIOS.items()}
    complete = all(item["status"] == "pass" for item in criteria.values())
    return {"schema_version": "pipeline-product-release-report/1.0", "stage": "product",
            "evidence_kind": kind, "status": ("fixture-pass" if kind == "fixture" else "supplied-evidence-pass")
            if complete else "incomplete", "live_accepted": False, "revisions": revisions,
            "artifact_digests": digests, "criteria": criteria, "scenarios": scenarios}


def main(argv=None):
    parser = argparse.ArgumentParser(description="Compare private Product pipeline-release observations")
    parser.add_argument("--stage", required=True, choices=("product",))
    parser.add_argument("--config", type=Path, required=True, help="private JSON observations outside the repository")
    parser.add_argument("--output", type=Path, required=True, help="private directory outside the repository")
    args = parser.parse_args(argv)
    repository = Path(__file__).resolve().parents[3]
    if args.config.resolve().is_relative_to(repository) or args.output.resolve().is_relative_to(repository):
        parser.error("private config and output must be outside the repository")
    with args.config.open(encoding="utf-8") as source:
        report = report_product(json.load(source))
    args.output.mkdir(mode=0o700, parents=True, exist_ok=True)
    destination = args.output / "pipeline-product-report.json"
    descriptor = os.open(destination, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8") as target:
        json.dump(report, target, indent=2, sort_keys=True)
        target.write("\n")
    return 0 if report["status"] in ("fixture-pass", "supplied-evidence-pass") else 1


if __name__ == "__main__":
    raise SystemExit(main())
