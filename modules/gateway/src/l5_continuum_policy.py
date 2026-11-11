"""Finite Continuum grants selected from a Product's pinned integration and run."""

import json
import re

from l5_services.adapters.security.continuum import source_prefix


def integration_policy(selected, identity, expires_at):
    reference = selected["integration_ref"]
    if not re.fullmatch(r"[a-z0-9]{1,64}", reference["record_id"]):
        raise ValueError("invalid Continuum integration identity")
    return {
        "Effect": "Allow",
        "Action": ["continuum:GetIntegration"],
        "Resource": f"arn:aws:continuum:{identity['region']}:{identity['account_id']}:integrations/{reference['record_id']}",
        "Condition": {"DateLessThan": {"aws:CurrentTime": expires_at.isoformat()}, "StringEquals": {"aws:RequestedRegion": identity["region"]}},
    }


def run_policy(run, expires_at, *, work_kind):
    identity, selected = run.admission["provider_identity"], run.admission["continuum"]
    condition = {"DateLessThan": {"aws:CurrentTime": expires_at.isoformat()}, "StringEquals": {"aws:RequestedRegion": identity["region"]}}
    regional = f"arn:aws:continuum:{identity['region']}:{identity['account_id']}"
    environment_id = (run.native_job_ref or {}).get("record_revision")
    if environment_id is not None and not re.fullmatch(r"[a-z0-9]{1,64}", environment_id):
        raise ValueError("invalid Continuum environment identity")
    resource = f"{regional}:environments/{environment_id or '*'}"
    actions = ["continuum:GetEnvironment", "continuum:GetCodeScan", "continuum:ListCodeScans"]
    if environment_id is not None and work_kind in {"poll", "collect", "cancel"}:
        actions += ["continuum:ListCodeFindings", "continuum:ListCodeIssues"]
    if work_kind == "collect" and environment_id is not None:
        actions += [
            "continuum:GetCodeFinding",
            "continuum:GetCodeIssue",
            "continuum:ListCodeIssueArtifacts",
            "continuum:GetCodeIssueArtifact",
        ]
    statements = [{"Effect": "Allow", "Action": actions, "Resource": [resource, f"{resource}/*"], "Condition": condition}]
    if work_kind in {"submit", "reconcile"} or work_kind == "cancel" and environment_id is None:
        statements.append(
            {
                "Effect": "Allow",
                "Action": ["continuum:ListEnvironments"] + (["continuum:CreateEnvironment"] if work_kind == "submit" else []),
                "Resource": "*",
                "Condition": condition,
            }
        )
    if work_kind == "submit":
        statements.append(integration_policy(selected, identity, expires_at))
    statements.extend(
        [
            {
                "Effect": "Allow",
                "Action": ["s3:GetObject", "s3:GetObjectVersion"] + (["s3:PutObject"] if work_kind == "submit" else []),
                "Resource": f"arn:aws:s3:::{selected['source_bucket']}/{source_prefix(run)}source.zip",
                "Condition": condition,
            },
            {
                "Effect": "Allow",
                "Action": ["s3:ListBucket"],
                "Resource": f"arn:aws:s3:::{selected['source_bucket']}",
                "Condition": {**condition, "StringEquals": {**condition["StringEquals"], "s3:prefix": source_prefix(run)}},
            },
        ]
    )
    return json.dumps({"Version": "2012-10-17", "Statement": statements}, separators=(",", ":"))
