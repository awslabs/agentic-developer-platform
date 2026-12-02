#!/usr/bin/env python3
"""Preview/apply a stopped-publication audit; no Task/provider write or retry."""

import argparse
import asyncio
import json
import os
import sys
from pathlib import Path

import boto3

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


def reviewed_contract(name):
    if name == "historical":
        from src.agentauth.task_publication_evidence import HistoricalPublicationEvidence
        from src.agentauth.task_publication_recovery import reconcile_publication

        return HistoricalPublicationEvidence, reconcile_publication
    if name == "ref-create-403":
        from src.agentauth.task_publication_refusal_evidence import RefCreationRefusalEvidence
        from src.agentauth.task_publication_refusal_recovery import reconcile_publication

        return RefCreationRefusalEvidence, reconcile_publication
    raise ValueError("An explicit reviewed publication contract is required")


async def run(config, args, aws):
    from fastapi import Request
    from l5_services.continuum_attempts import has_effect_intent, resolve_row
    from l5_services.security_remediation import selection

    from src.auth.dependencies import get_current_user
    from src.l5_integration import GatewayConfigurationBackend, l5_actor
    from src.l5_security_remediation import stopped_publication_visibility
    from src.shared.database import get_session_factory
    from src.tasks.dynamo_read_store import DynamoTaskReadStore
    from src.tasks.store import TaskStore

    evidence_type, reconcile_publication = reviewed_contract(getattr(args, "contract", "historical"))

    # Authenticate an actual current owner credential through the same public
    # dependency. Maintenance never creates an identity from request labels.
    token = Path(config["owner_token_file"]).read_text().strip()
    request = Request(
        {
            "type": "http",
            "method": "GET",
            "path": "/maintenance/stopped-publication",
            "headers": [],
            "scheme": "https",
            "server": ("localhost", 443),
            "query_string": b"",
        }
    )
    actor = await get_current_user(request, authorization="Bearer " + token)
    if actor.account_type != "human":
        raise ValueError("A current authenticated human Product owner is required")
    repository = TaskStore(
        table_name=config["requests_table"], authority_table_name=config["authority_table"], dynamodb_client=aws.client("dynamodb")
    )
    artifacts = DynamoTaskReadStore(repository, s3_client=aws.client("s3"), artifact_bucket=config["artifact_bucket"])
    evidence = evidence_type(aws=aws, artifacts=artifacts, **{key: config[key] for key in PROVENANCE})
    async with get_session_factory()() as db:
        # Public L5 routes resolve login subjects to the current workspace user.
        # Use that same resolver; a signed subject is not necessarily users.id.
        actor = await l5_actor(db=db, actor=actor)
        backend = GatewayConfigurationBackend(db, actor)
        store = await backend.result_store(config["product_id"], config["project_id"], "security")
        _, run_record, _ = await selection(store, config["result_id"], config["artifact_id"])
        root, attempt, children = await resolve_row(
            db, (actor.org_id, config["result_id"], config["artifact_id"]), actor.user_id, attempt_id=config["attempt_id"]
        )
        if (
            attempt is not (children[-1] if children else root)
            or attempt.receipt.get("task_id") != config["task_id"]
            or has_effect_intent(attempt.receipt)
        ):
            raise ValueError("Exact latest native repair without downstream effect intent is required")
        task_request = attempt.receipt["task_request"]

        async def visibility(basis):
            # Revalidate the real credential as well as current Product, policy,
            # connection and provider authority on every maintenance observation.
            current = await get_current_user(request, authorization="Bearer " + token)
            current = await l5_actor(db=db, actor=current)
            if current.user_id != actor.user_id or current.org_id != actor.org_id or current.account_type != "human":
                raise ValueError("Current owner authentication changed")
            return await stopped_publication_visibility(current, run_record, config["task_id"], task_request, basis, db=db)

        return await reconcile_publication(
            repository,
            evidence=evidence,
            visibility=visibility,
            **{key: config[key] for key in ("task_id", "validation_table", "reason")},
            apply=args.apply,
            expected_snapshot=args.expected_snapshot,
        )


PROVENANCE = ("account", "region", "log_group", "gateway_request_id", "worker_namespace", "gateway_namespace", "worker_image", "gateway_image")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--request", required=True, help="Private exact native/account/owner/historical image bindings")
    parser.add_argument("--output", required=True, help="New private preview or audit receipt file")
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--expected-snapshot")
    parser.add_argument("--contract", choices=("historical", "ref-create-403"), default="historical", help="Reviewed evidence contract")
    args = parser.parse_args()
    config = json.loads(Path(args.request).read_text())
    required = {
        "requests_table",
        "authority_table",
        "validation_table",
        "artifact_bucket",
        "task_id",
        "reason",
        "owner_token_file",
        "product_id",
        "project_id",
        "result_id",
        "artifact_id",
        "attempt_id",
        *PROVENANCE,
    }
    if set(config) != required or args.apply and not args.expected_snapshot:
        parser.error("Exact request fields and an expected apply snapshot are required")
    aws = boto3.Session(region_name=config["region"])
    if aws.client("sts").get_caller_identity()["Account"] != config["account"]:
        raise ValueError("AWS account differs from selected target")
    # Existing authority readers must use the very same selected native tables.
    for name, key in (
        ("WEBHOOK_EVENTS_TABLE", "requests_table"),
        ("AGENT_AUTHORITY_TABLE", "authority_table"),
        ("ADP_VALIDATION_TABLE", "validation_table"),
        ("AWS_REGION", "region"),
    ):
        if os.environ.get(name) not in (None, config[key]):
            raise ValueError("Selected deployment environment differs: " + name)
        os.environ[name] = config[key]
    fd = os.open(args.output, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as output:
        result = asyncio.run(run(config, args, aws))
        json.dump(result, output, indent=2, sort_keys=True)
    print(json.dumps({key: result[key] for key in ("status", "snapshot", "classification", "task_resumed", "tool_output_available")}))


if __name__ == "__main__":
    try:
        main()
    except Exception as error:
        print(json.dumps({"error": type(error).__name__, **({"detail": str(error)} if isinstance(error, ValueError) else {})}), file=sys.stderr)
        raise SystemExit(1) from None
