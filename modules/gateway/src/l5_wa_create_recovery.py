"""Read positive native rejection evidence for one legacy Profile setup attempt."""

import asyncio
import hashlib
import json
import re
from datetime import UTC, datetime, timedelta

from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError
from fastapi import HTTPException
from l5_services.adapters.well_architected.binding import ProfileIdentitySelection
from l5_services.adapters.well_architected.create_recovery import (
    create_request,
    rejection_binding,
    validate_rejection,
)
from l5_services.models.configuration import ConfigurationVersion
from l5_services.models.setup import SetupWork
from l5_services.workers.bindings import SETUP_LEASE_SECONDS
from sqlalchemy import select
from starlette.concurrency import run_in_threadpool

from src.l5_backend_well_architected import WellArchitectedService
from src.l5_service_identity import worker_id
from src.shared.models.vault import UserCredential


def _unavailable(code="profile_create_rejection_unverified", *, identity=None, error=None):
    detail = {
        "code": code,
        "message": "The original Profile create remains unresolved. Retrying needs a verified denial "
        "from the selected connection's CloudTrail history.",
        "next_action": "Inspect the original operation's native and audit evidence. Missing, conflicting or "
        "incomplete observations cannot authorize a retry.",
    }
    if error is not None and identity is not None:
        action = {"LookupEvents": "cloudtrail:LookupEvents", "GetAgentProfile": "wellarchitected:GetAgentProfile"}.get(error.operation_name)
        provider_code = (error.response.get("Error") or {}).get("Code")
        request_id = (error.response.get("ResponseMetadata") or {}).get("RequestId")
        if action is not None and provider_code in {"AccessDenied", "AccessDeniedException"}:
            detail["required_access"] = {**identity, "action": action}
            detail["provider_error"] = {"code": provider_code}
            if isinstance(request_id, str) and re.fullmatch(r"[A-Za-z0-9-]{1,255}", request_id):
                detail["provider_error"]["request_id"] = request_id
            detail["next_action"] = (
                f"Restore {action} read access for the selected role in its selected Region, "
                "then reconcile this original operation. This route grants no permissions."
            )
    return HTTPException(409, detail=detail)


def read_rejection(provider, intent, selection, start, end):
    """Retain only one matching positive denial; incomplete audit is not absence."""
    expected = rejection_binding(intent, selection)
    request = create_request(selection, intent.operation_id)
    session_name = f"adp-{worker_id('well_architected')}-{intent.operation_id[:8]}"[:64]
    actor_arn = f"arn:aws:sts::{selection.account_id}:assumed-role/{selection.broker_role_arn.rsplit('/', 1)[1]}/{session_name}"
    native = provider.client(
        "wellarchitected", region_name=selection.region, config=Config(connect_timeout=2, read_timeout=3, retries={"total_max_attempts": 1})
    )
    try:
        existing = native.get_agent_profile(profileArn=expected["profile_arn"])
    except ClientError as error:
        if (error.response.get("Error") or {}).get("Code") != "ResourceNotFoundException":
            raise
    else:
        if not isinstance(existing, dict) or existing.get("arn") != expected["profile_arn"]:
            raise ValueError("Original Profile Get returned another identity")
        return None
    client = provider.client(
        "cloudtrail", region_name=selection.region, config=Config(connect_timeout=2, read_timeout=3, retries={"total_max_attempts": 1})
    )
    selected, token, seen = {}, None, set()
    for _ in range(2):
        page = client.lookup_events(
            LookupAttributes=[{"AttributeKey": "EventName", "AttributeValue": "CreateAgentProfile"}],
            StartTime=start,
            EndTime=end,
            MaxResults=50,
            **({"NextToken": token} if token else {}),
        )
        if not isinstance(page, dict) or not isinstance(page.get("Events"), list):
            raise ValueError("Create audit page is invalid")
        for item in page["Events"]:
            if not isinstance(item, dict):
                raise ValueError("Create audit event is invalid")
            raw = item.get("CloudTrailEvent")
            if not isinstance(raw, str) or len(raw) > 65536:
                raise ValueError("Create audit event is invalid")
            event = json.loads(raw)
            if not isinstance(event, dict):
                raise ValueError("Create audit event is invalid")
            actor = event.get("userIdentity") or {}
            resources = event.get("resources") or []
            if not isinstance(actor, dict) or not isinstance(resources, list):
                raise ValueError("Create audit event identity is invalid")
            matching_resource = any(isinstance(resource, dict) and resource.get("ARN") == expected["profile_arn"] for resource in resources)
            parameters = event.get("requestParameters")
            if not matching_resource and actor.get("arn") != actor_arn:
                continue
            if (
                not matching_resource
                and isinstance(parameters, dict)
                and isinstance(parameters.get("name"), str)
                and parameters["name"] != request["name"]
            ):
                continue
            context = actor.get("sessionContext") or {}
            if not isinstance(context, dict):
                raise ValueError("Create audit session is invalid")
            issuer = context.get("sessionIssuer") or {}
            timestamp = event.get("eventTime")
            if not isinstance(issuer, dict) or not isinstance(timestamp, str):
                raise ValueError("Create audit session or time is invalid")
            at = datetime.fromisoformat(timestamp.replace("Z", "+00:00"))
            if (
                not matching_resource
                or event.get("eventSource") != "wellarchitected.amazonaws.com"
                or event.get("eventName") != "CreateAgentProfile"
                or event.get("recipientAccountId") != selection.account_id
                or event.get("awsRegion") != selection.region
                or actor.get("arn") != actor_arn
                or issuer.get("arn") != selection.broker_role_arn
                or event.get("errorCode") not in {"AccessDenied", "AccessDeniedException"}
                or event.get("responseElements") is not None
                or at.tzinfo is None
                or not start <= at <= end
                or event.get("requestParameters") not in (None, request)
            ):
                raise ValueError("Original Create has conflicting or incomplete audit evidence")
            receipt = {
                "binding": expected,
                "proof": {
                    "source": "independent_cloudtrail_read",
                    "provider_request_id": event.get("requestID"),
                    "error_code": event["errorCode"],
                    "event_id": event.get("eventID"),
                    "event_sha256": hashlib.sha256(json.dumps(event, sort_keys=True, separators=(",", ":")).encode()).hexdigest(),
                    "event_time": at.isoformat(),
                    "observed_at": datetime.now(UTC).isoformat(),
                },
            }
            validate_rejection(receipt, expected)
            previous = selected.get(event["eventID"])
            if previous is not None and previous["proof"]["event_sha256"] != receipt["proof"]["event_sha256"]:
                raise ValueError("Original Create audit identity changed")
            selected[event["eventID"]] = receipt
        token = page.get("NextToken")
        if not token:
            break
        if not isinstance(token, str) or token in seen:
            raise ValueError("Create audit pagination is incomplete")
        seen.add(token)
    else:
        raise ValueError("Create audit exceeds its bounded lookup")
    if len(selected) != 1:
        raise ValueError("Original Create does not have one independently verified rejection")
    return next(iter(selected.values()))


async def historical_rejection(backend, store, intent, verified):
    """Use existing owner authority, never caller-supplied provider evidence."""
    operation = await store.operation(intent.operation_id)
    if (
        intent.service_id != "well_architected"
        or intent.request.get("action") != "create"
        or operation.state not in {"running", "outcome_unknown"}
        or operation.readback_ref is not None
        or operation.attempts != 1
        or operation.reconcile_checks != 0
    ):
        return None
    await store._pinned_intent(intent.operation_id, verified)
    work = (
        await backend.db.scalars(
            select(SetupWork)
            .where(
                SetupWork.tenant_id == intent.tenant_id,
                SetupWork.operation_id == intent.operation_id,
            )
            .limit(2)
        )
    ).all()
    now = datetime.now(UTC)
    if (
        len(work) != 1
        or work[0].generation != 1
        or work[0].fence != 1
        or work[0].lease_until is None
        or work[0].completed_at is not None
        or work[0].blocked_at is not None
    ):
        raise _unavailable()
    end = work[0].lease_until.replace(tzinfo=work[0].lease_until.tzinfo or UTC)
    if end > now:
        raise HTTPException(409, detail={"code": "setup_attempt_in_progress"})
    start = end - timedelta(seconds=SETUP_LEASE_SECONDS)
    version = await backend.db.get(ConfigurationVersion, (intent.tenant_id, intent.configuration_id, intent.request["configuration_revision"]))
    if version is None:
        raise _unavailable()
    review = version.settings["well_architected"]
    selection = ProfileIdentitySelection(
        intent.tenant_id,
        intent.product_id,
        intent.project_id,
        verified["account_id"],
        verified["region"],
        verified["role_arn"],
        review["execution_role_ref"]["record_id"],
        tuple(review["pillars"]),
    )
    expected = rejection_binding(intent, selection)
    policy = {
        "Version": "2012-10-17",
        "Statement": [
            {
                "Effect": "Allow",
                "Action": "cloudtrail:LookupEvents",
                "Resource": "*",
                "Condition": {
                    "StringEquals": {"aws:RequestedRegion": selection.region},
                    "DateLessThan": {"aws:CurrentTime": (now + timedelta(seconds=20)).isoformat()},
                },
            },
            {
                "Effect": "Allow",
                "Action": "wellarchitected:GetAgentProfile",
                "Resource": expected["profile_arn"],
                "Condition": {"DateLessThan": {"aws:CurrentTime": (now + timedelta(seconds=20)).isoformat()}},
            },
        ],
    }
    credential = await backend.db.get(UserCredential, verified["connection_ref"]["record_id"], populate_existing=True)
    try:
        async with asyncio.timeout(18):
            provider, identity = await WellArchitectedService(backend).selected_provider(
                credential,
                version.settings,
                session_policy=policy,
                audit_run_id=intent.operation_id,
            )
            if identity != expected["provider_identity"]:
                raise ValueError("Selected audit provider identity changed")
            return await run_in_threadpool(read_rejection, provider, intent, selection, start, end)
    except ClientError as error:
        denied = (error.response.get("Error") or {}).get("Code") in {"AccessDenied", "AccessDeniedException"}
        code = (
            ("profile_create_audit_access_denied" if error.operation_name == "LookupEvents" else "profile_create_native_read_denied")
            if denied
            else "profile_create_rejection_unverified"
        )
        raise _unavailable(code, identity=expected["provider_identity"], error=error) from None
    except (BotoCoreError, ValueError, KeyError, TypeError, TimeoutError, HTTPException):
        raise _unavailable() from None
