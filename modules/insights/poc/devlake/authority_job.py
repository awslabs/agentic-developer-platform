"""Request and retain the bound campaign job's native target authorization."""

import argparse
import hashlib
import json
import os
import re
import sys
from pathlib import Path
from urllib.parse import urlencode, urlsplit
from urllib.request import Request, build_opener
from urllib.error import HTTPError, URLError

from provider_profile_source import NoRedirect, private_json


WORKFLOW = "devlake-poc-qualify.yml"
CLOSURE_WORKFLOW = "insights-poc-finalize.yml"
AUDIENCE = "adp-operations-release-job-v1"
SHA = re.compile(r"[0-9a-f]{40}\Z")
DIGEST = re.compile(r"[0-9a-f]{64}\Z")
CORRELATION = re.compile(r"orch:[0-9a-f-]{36}\Z")
TARGET_FIELDS = ("connection_id", "resource_kind", "resource_id", "account_id", "region")


def _json_request(url, headers, body=None):
    try:
        with build_opener(NoRedirect()).open(Request(url, data=body, headers=headers), timeout=30) as response:
            if response.status != 200:
                raise ValueError("authority endpoint refused")
            raw = response.read(65537)
    except (HTTPError, URLError, TimeoutError, OSError) as error:
        raise ValueError("authority endpoint unavailable or refused") from error
    if len(raw) > 65536:
        raise ValueError("authority response exceeds limit")
    try:
        result = json.loads(raw)
    except (UnicodeError, json.JSONDecodeError) as error:
        raise ValueError("authority response is invalid") from error
    if not isinstance(result, dict):
        raise ValueError("authority response is invalid")
    return result


def _https_host(url, hosts):
    parsed = urlsplit(url) if isinstance(url, str) else None
    if (parsed is None or parsed.scheme != "https" or parsed.username or parsed.password or
            parsed.fragment or parsed.port not in (None, 443) or parsed.hostname not in hosts):
        raise ValueError("authority endpoint is not approved HTTPS")


def authority_source(phase):
    if phase == "pilot":
        return WORKFLOW, "authority", "devlake-authority"
    if phase == "closure":
        return CLOSURE_WORKFLOW, "closure-authority", "devlake-closure-authority"
    raise ValueError("unknown campaign authority phase")


def authorize(config, context, request=_json_request, *, phase="pilot"):
    workflow, _, _ = authority_source(phase)
    expected = ("GITHUB_SHA", "GITHUB_WORKFLOW_SHA", "GITHUB_RUN_ID", "GITHUB_RUN_ATTEMPT",
                "GITHUB_REPOSITORY", "ADP_CORRELATION", "ADP_SOURCE_REVISION",
                "ADP_DEFINITION_REVISION", "ADP_CONTRACT_DIGEST",
                "ACTIONS_ID_TOKEN_REQUEST_URL", "ACTIONS_ID_TOKEN_REQUEST_TOKEN")
    if any(not context.get(field) for field in expected):
        raise ValueError("bound campaign context or OIDC access is missing")
    if phase == "closure" and not str(context.get("GITHUB_WORKFLOW_REF", "")).startswith(
            "aws-e/adp/.github/workflows/" + workflow + "@refs/heads/"):
        raise ValueError("closure authority requires the bound finalizer workflow")
    if (not isinstance(config, dict) or not isinstance(config.get("allowed_hosts"), list) or
            not isinstance(config.get("oidc_hosts"), list) or
            not isinstance(config.get("target"), dict) or
            any(not config["target"].get(field) for field in TARGET_FIELDS) or
            not config.get("role_arn") or not config.get("mutation_role_arn") or
            any(not isinstance(config.get(field), str) or not SHA.fullmatch(config[field])
                for field in ("source_revision", "definition_revision"))):
        raise ValueError("protected authority configuration is incomplete")
    if (context["GITHUB_REPOSITORY"] != "aws-e/adp" or
            context["GITHUB_SHA"] != context["GITHUB_WORKFLOW_SHA"] or
            (config["source_revision"], config["definition_revision"]) !=
            (context["ADP_SOURCE_REVISION"], context["ADP_DEFINITION_REVISION"]) or
            not SHA.fullmatch(context["ADP_DEFINITION_REVISION"]) or
            not SHA.fullmatch(context["GITHUB_SHA"]) or
            not SHA.fullmatch(context["ADP_SOURCE_REVISION"]) or
            not CORRELATION.fullmatch(context["ADP_CORRELATION"]) or
            not DIGEST.fullmatch(context["ADP_CONTRACT_DIGEST"]) or
            not context["GITHUB_RUN_ID"].isdigit() or int(context["GITHUB_RUN_ID"]) < 1 or
            not re.fullmatch(r"[1-9][0-9]{0,18}", context["GITHUB_RUN_ATTEMPT"])):
        raise ValueError("campaign dispatch pins differ from native authority")
    endpoint = config.get("gateway_url")
    _https_host(endpoint, config["allowed_hosts"])
    if endpoint != "https://" + urlsplit(endpoint).netloc + "/api/orchestration/operations-release-job/target":
        raise ValueError("native target endpoint differs")
    oidc_url = context["ACTIONS_ID_TOKEN_REQUEST_URL"]
    _https_host(oidc_url, config["oidc_hosts"])
    separator = "&" if urlsplit(oidc_url).query else "?"
    oidc = request(oidc_url + separator + urlencode({"audience": AUDIENCE}),
                   {"Authorization": "Bearer " + context["ACTIONS_ID_TOKEN_REQUEST_TOKEN"]})
    token = oidc.get("value")
    if not isinstance(token, str) or not token or any(character.isspace() for character in token):
        raise ValueError("GitHub OIDC assertion is unavailable")
    body = {"correlation": context["ADP_CORRELATION"], "source_revision": context["ADP_SOURCE_REVISION"],
            "dispatch_revision": context["GITHUB_SHA"], "workflow": workflow,
            "role_arn": config["role_arn"], "mutation_role_arn": config["mutation_role_arn"],
            "contract_digest": context["ADP_CONTRACT_DIGEST"]}
    result = request(endpoint, {"Authorization": "Bearer " + token, "Content-Type": "application/json"},
                     json.dumps(body, sort_keys=True).encode())
    if (result.get("authorized") is not True or result.get("target") != config["target"] or
            result.get("source_revision") != body["source_revision"] or
            result.get("contract_digest") != body["contract_digest"] or
            str(result.get("run_id")) != context["GITHUB_RUN_ID"] or
            str(result.get("run_attempt")) != context["GITHUB_RUN_ATTEMPT"]):
        raise ValueError("native target response differs from bound campaign")
    return {"scope": "bound-campaign-target-authorization", "request": body,
            "response": result, "run_id": context["GITHUB_RUN_ID"],
            "run_attempt": context["GITHUB_RUN_ATTEMPT"]}


def public_receipt(result):
    return {"scope": result["scope"], "run_id": result["run_id"],
              "run_attempt": result["run_attempt"],
              "source_revision": result["request"]["source_revision"],
              "dispatch_revision": result["request"]["dispatch_revision"],
              "contract_digest": result["request"]["contract_digest"],
              "request_sha256": hashlib.sha256(json.dumps(result["request"], sort_keys=True).encode()).hexdigest(),
              "correlation_sha256": hashlib.sha256(result["request"]["correlation"].encode()).hexdigest(),
              "target_sha256": hashlib.sha256(json.dumps(result["response"]["target"], sort_keys=True).encode()).hexdigest(),
              "response_sha256": hashlib.sha256(json.dumps(result["response"], sort_keys=True).encode()).hexdigest()}


def main(argv=None):
    parser = argparse.ArgumentParser(description="Authorize the bound campaign workflow before the soak")
    parser.add_argument("--phase", choices=("pilot", "closure"), default="pilot")
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--public-output", type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        result = authorize(private_json(args.config), os.environ, phase=args.phase)
        with os.fdopen(os.open(args.output, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as output:
            json.dump(result, output, sort_keys=True)
        with os.fdopen(os.open(args.public_output, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as output:
            json.dump(public_receipt(result), output, sort_keys=True)
    except (ValueError, KeyError, TypeError, OSError):
        print("FAIL campaign authority: protected configuration, bound authorization or output unavailable",
              file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
