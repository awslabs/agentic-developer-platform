"""Read separately approved reuse recommendations against the campaign evidence."""

import json
import re

import measurement_plan
import source_reader
from provider_profile_source import private_json
from verify_campaign import _pilot_pins, required_closure_criteria


OBSERVER = "independent-recommendation-review-source"
OPTIONS = {"connector_code", "normalized_model", "full_runtime"}
DIGEST = re.compile(r"[a-f0-9]{64}\Z")
SHA = re.compile(r"[a-f0-9]{40}\Z")


def _review(report, request):
    review = report["review"]
    if (not isinstance(review, dict) or set(review) != {"pull_number", "review_id", "revision"} or
            any(type(review[key]) is not int or review[key] < 1 for key in ("pull_number", "review_id")) or
            not isinstance(review["revision"], str) or not SHA.fullmatch(review["revision"])):
        raise ValueError("delegated recommendation review is unbound")
    base = f"repos/{source_reader.REPOSITORY}/pulls/{review['pull_number']}"
    try:
        pull = json.loads(request(base))
        approval = json.loads(request(f"{base}/reviews/{review['review_id']}"))
    except (TypeError, ValueError, UnicodeError) as error:
        raise ValueError("delegated recommendation review is unavailable") from error
    _checked_review(report, {"pull": pull, "approval": approval})
    receipt = {"pull": {"number": pull["number"],
                        "base": {"repo": {"full_name": pull["base"]["repo"]["full_name"]}},
                        "head": {"sha": pull.get("head", {}).get("sha")},
                        "user": {"login": pull.get("user", {}).get("login")}},
               "approval": {key: approval.get(key) for key in ("id", "state", "commit_id", "body")}}
    receipt["approval"]["user"] = {"login": approval.get("user", {}).get("login")}
    _checked_review(report, receipt)
    return receipt


def _checked_review(report, review_receipt):
    review = report["review"]
    if (not isinstance(review, dict) or set(review) != {"pull_number", "review_id", "revision"} or
            type(review.get("pull_number")) is not int or review["pull_number"] < 1 or
            type(review.get("review_id")) is not int or review["review_id"] < 1 or
            not isinstance(review.get("revision"), str) or not SHA.fullmatch(review["revision"])):
        raise ValueError("delegated recommendation review is unbound")
    if not isinstance(review_receipt, dict):
        raise ValueError("independent recommendation review is missing")
    pull = review_receipt.get("pull")
    approval = review_receipt.get("approval")
    if (not isinstance(pull, dict) or not isinstance(approval, dict) or
            not isinstance(pull.get("base"), dict) or not isinstance(pull["base"].get("repo"), dict) or
            not isinstance(pull.get("head"), dict) or
            not isinstance(pull.get("user"), dict) or
            not isinstance(approval.get("user"), dict) or
            pull.get("number") != review["pull_number"] or
            pull.get("base", {}).get("repo", {}).get("full_name") != source_reader.REPOSITORY or
            pull.get("head", {}).get("sha") != review["revision"] or
            approval.get("commit_id") != review["revision"] or approval.get("state") != "APPROVED" or
            approval.get("id") != review["review_id"] or
            not isinstance(pull["user"].get("login"), str) or not pull["user"]["login"] or
            not isinstance(approval["user"].get("login"), str) or not approval["user"]["login"] or
            approval["user"]["login"] == pull["user"]["login"] or
            approval.get("body") != "sha256:" + measurement_plan.digest(report)):
        raise ValueError("independent review does not approve the pinned recommendations")


def validate(report, manifest, plan, review):
    required = set(required_closure_criteria(plan)) - {"S08-AC-01", "S08-AC-02"}
    selected = manifest.get("evaluation_contract")
    if (not isinstance(report, dict) or set(report) != {
            "source_revision", "evaluation_contract_sha256", "criteria", "decisions", "gaps",
            "build_cost_ref", "customization_cost_ref", "review"} or
            not isinstance(selected, dict) or
            report["source_revision"] != manifest.get("source_revision") or
            report["evaluation_contract_sha256"] != selected.get("document_sha256") or
            not isinstance(report["evaluation_contract_sha256"], str) or
            not DIGEST.fullmatch(report["evaluation_contract_sha256"]) or
            not isinstance(report["criteria"], dict) or set(report["criteria"]) != required or
            any(not isinstance(value, dict) or set(value) != {"outcome", "evidence_ref"} or
                value["outcome"] not in ("pass", "fail", "skipped", "not-run") or
                value["evidence_ref"] != manifest.get("criteria", {}).get(key, {}).get("ref")
                for key, value in report["criteria"].items()) or
            not isinstance(report["decisions"], dict) or set(report["decisions"]) != OPTIONS or
            not isinstance(report["gaps"], dict) or len(report["gaps"]) > 49 or
            any(not isinstance(value, dict) or set(value) != {
                "destination", "owner", "effort_ref", "upstream_strategy"} or
                any(not isinstance(item, str) or not item.strip() for item in value.values())
                for value in report["gaps"].values()) or
            any(not isinstance(report[key], str) or not report[key].strip()
                for key in ("build_cost_ref", "customization_cost_ref"))):
        raise ValueError("recommendations omit the accepted rubric or complete criterion evidence")
    for decision in report["decisions"].values():
        if (not isinstance(decision, dict) or set(decision) != {
                "recommendation", "benefit_ref", "cost_ref", "gaps"} or
                decision["recommendation"] not in ("adopt", "adopt-with-gaps", "reject") or
                any(not isinstance(decision[field], str) or not decision[field].strip()
                    for field in ("benefit_ref", "cost_ref")) or
                not isinstance(decision["gaps"], list) or
                any(not isinstance(gap, str) or not gap for gap in decision["gaps"]) or
                len(set(decision["gaps"])) != len(decision["gaps"]) or
                not set(decision["gaps"]) <= set(report["gaps"])):
            raise ValueError("recommendation lacks measured costs or owned gap disposition")
    if set(report["gaps"]) != set().union(*(set(item["gaps"]) for item in report["decisions"].values())):
        raise ValueError("recommendation gaps lack a destination and owner")
    _checked_review(report, review)
    return measurement_plan.digest(report)


def observe(manifest, plan, config, request=source_reader._github):
    row = required_closure_criteria(plan)
    report = private_json(config["report"]) if isinstance(config, dict) and isinstance(
        config.get("report"), str) else None
    if not isinstance(report, dict):
        raise ValueError("private recommendation report is unavailable")
    review = _review(report, request)
    validate(report, manifest, plan, review)
    pins = _pilot_pins(manifest)
    return [{**pins, "criterion_id": criterion_id, "scenario_id": row[criterion_id]["scenario_id"],
             "observer": OBSERVER, "evidence_ref": row[criterion_id]["scenario_reference"],
             "outcome": "pass", "observations": {"recommendations": report, "review": review}}
            for criterion_id in ("S08-AC-01", "S08-AC-02")]


def validate_receipt(receipt, row, manifest, plan):
    details = receipt.get("observations") if isinstance(receipt, dict) else None
    if (receipt.get("observer") != OBSERVER or receipt.get("outcome") != "pass" or
            receipt.get("evidence_ref") != row["scenario_reference"] or
            not isinstance(details, dict) or set(details) != {"recommendations", "review"}):
        raise ValueError("S08 recommendation source is not independently reviewed")
    return validate(details["recommendations"], manifest, plan, details["review"])
