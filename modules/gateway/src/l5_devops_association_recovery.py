"""Read-only rejection reconciliation; never renew consent or replay an update."""

import asyncio
import json
import re
from copy import deepcopy
from datetime import UTC, datetime, timedelta

from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError
from fastapi import HTTPException
from l5_services.devops.resource_scope import ResourceSelection, policy_digest
from l5_services.models.setup import BindingOperation, SetupWork
from sqlalchemy import select, update
from starlette.concurrency import run_in_threadpool

from src.l5_devops_workloads import target
from src.shared.models.vault import CredentialServiceDelegation


def unavailable(code="association_rejection_unverified", **detail):
    return HTTPException(409, detail={"code": code, **detail})


def aware(value):
    return value.replace(tzinfo=value.tzinfo or UTC)


def read_rejection(provider, selection, space_id, operation_id, start, end):
    """Require one positive exact denial and the unchanged prior association."""
    selection.fingerprint()
    prior = selection.replace_association
    if not prior:
        raise ValueError("An exact prior association is required")
    request = {
        "agentSpaceId": space_id,
        "associationId": prior["association_id"],
        "configuration": {"aws": {"accountId": selection.account_id, "accountType": "monitor", "assumableRoleArn": selection.role_arn}},
    }
    actor = f"arn:aws:sts::{selection.account_id}:assumed-role/{selection.setup_role_arn.rsplit('/', 1)[1]}/adp-l5-devops-worker-{operation_id[:8]}"
    config = Config(connect_timeout=2, read_timeout=3, retries={"total_max_attempts": 1})
    trail = provider.client("cloudtrail", region_name=selection.region, config=config)
    found, token, seen = {}, None, set()
    for _ in range(2):
        page = trail.lookup_events(
            LookupAttributes=[{"AttributeKey": "EventName", "AttributeValue": "UpdateAssociation"}],
            StartTime=start,
            EndTime=end,
            MaxResults=50,
            **({"NextToken": token} if token else {}),
        )
        if not isinstance(page.get("Events"), list):
            raise ValueError("Incomplete audit page")
        for item in page["Events"]:
            raw = item.get("CloudTrailEvent")
            if not isinstance(raw, str) or len(raw) > 65536:
                raise ValueError("Invalid audit event")
            event = json.loads(raw)
            identity = event.get("userIdentity") or {}
            parameters = event.get("requestParameters") or {}
            same_target = (parameters.get("agentSpaceId"), parameters.get("associationId")) == (space_id, prior["association_id"])
            if identity.get("arn") != actor and not same_target:
                continue
            issuer = (identity.get("sessionContext") or {}).get("sessionIssuer") or {}
            timestamp = datetime.fromisoformat(event["eventTime"].replace("Z", "+00:00"))
            response = event.get("responseElements")
            # DevOps CloudTrail includes the error message/CORS header on a
            # denial. No successful association response may accompany it.
            if response is not None and (
                not isinstance(response, dict)
                or set(response) - {"message", "Access-Control-Expose-Headers"}
                or not isinstance(response.get("message"), str)
            ):
                raise ValueError("Conflicting native response")
            if (
                event.get("eventName") != "UpdateAssociation"
                or event.get("eventSource") != "aidevops.amazonaws.com"
                or event.get("awsRegion") != selection.region
                or event.get("recipientAccountId") != selection.account_id
                or identity.get("arn") != actor
                or issuer.get("arn") != selection.setup_role_arn
                or event.get("errorCode") not in {"AccessDenied", "AccessDeniedException"}
                or parameters != request
                or timestamp.tzinfo is None
                or not start <= timestamp <= end
                or any(not isinstance(event.get(k), str) or not re.fullmatch(r"[A-Za-z0-9-]{1,128}", event[k]) for k in ("eventID", "requestID"))
            ):
                raise ValueError("Conflicting or incomplete association audit")
            receipt = {
                "event_id": event["eventID"],
                "request_id": event["requestID"],
                "event_time": timestamp.isoformat(),
                "event_sha256": policy_digest(event),
                "error_code": event["errorCode"],
                "principal_arn": actor,
            }
            if event["eventID"] in found and found[event["eventID"]] != receipt:
                raise ValueError("Changed audit event")
            found[event["eventID"]] = receipt
        token = page.get("NextToken")
        if not token:
            break
        if not isinstance(token, str) or token in seen:
            raise ValueError("Incomplete audit pagination")
        seen.add(token)
    else:
        raise ValueError("Audit exceeds bounded lookup")
    if len(found) != 1:
        raise ValueError("One explicit rejection is required")
    native = provider.client("devops-agent", region_name=selection.region, config=config)
    association = native.get_association(agentSpaceId=space_id, associationId=prior["association_id"]).get("association") or {}
    expected = {
        "agentSpaceId": space_id,
        "associationId": prior["association_id"],
        "serviceId": "aws",
        "status": "valid",
        "configuration": {"aws": {"accountId": selection.account_id, "accountType": "monitor", "assumableRoleArn": prior["role_arn"]}},
    }
    if any(association.get(k) != v for k, v in expected.items()):
        raise ValueError("Prior association changed")
    return {
        "version": 1,
        "kind": "independent_cloudtrail_update_rejection",
        "operation_id": operation_id,
        "scope_fingerprint": selection.fingerprint(),
        "request_sha256": policy_digest(request),
        "native_space_id": space_id,
        "association_readback": expected,
        "audit": next(iter(found.values())),
        "observed_at": datetime.now(UTC).isoformat(),
        "retry_authorized": False,
    }


async def scope(backend, intent):
    service, configuration, version, binding = await target(backend, intent.product_id, intent.project_id, intent.request["binding_id"])
    operation = await backend.db.get(BindingOperation, (intent.tenant_id, intent.operation_id), populate_existing=True)
    consent = await backend.db.get(CredentialServiceDelegation, intent.authorization.get("delegation_id"), populate_existing=True)
    selected = ResourceSelection(**intent.request["resource_selection"])
    journal = (operation.readback_ref or {}).get("association_journal", {}) if operation else {}
    grant = consent.execution_scope if consent else {}
    if (
        intent.actor_id != backend.actor.user_id
        or intent.scope != binding.scope
        or intent.configuration_id != configuration.configuration_id
        or intent.request["configuration_revision"] != version.revision
        or intent.binding_generation != binding.generation
        or version.settings["devops"].get("paused")
        or binding.state != "blocked"
        or operation is None
        or operation.state != "blocked"
        or operation.action != "check"
        or operation.binding_id != binding.binding_id
        or operation.attempts != 1
        or operation.gaps != ["association_outcome_unknown"]
        or consent is None
        or consent.revoked_at is None
        or consent.revision != intent.authorization["delegation_revision"] + 1
        or grant.get("configuration_hash") != version.hash
        or grant.get("binding_generation") != binding.generation
        or grant.get("resource_selection") != intent.request["resource_selection"]
        or grant.get("purpose") != "devops_resource_verification"
        or grant.get("binding_id") != binding.binding_id
        or selected.connection_ref != {**binding.connection_ref, "record_type": "credential"}
        or binding.provider_identity != {"account_id": selected.account_id, "region": selected.region, "role_arn": selected.setup_role_arn}
        or journal.get("state") != "submission_started"
        or journal.get("operation") != "update_association"
        or journal.get("attempt_id") != intent.operation_id
        or journal.get("scope_fingerprint") != selected.fingerprint()
        or journal.get("previous_association") != selected.replace_association
        or journal.get("native_space_id") != binding.native_resource_ref["record_id"]
    ):
        raise unavailable("association_reconciliation_scope_changed")
    work = (
        await backend.db.scalars(
            select(SetupWork)
            .where(
                SetupWork.tenant_id == intent.tenant_id,
                SetupWork.operation_id == intent.operation_id,
            )
            .execution_options(populate_existing=True)
        )
    ).all()
    now = datetime.now(UTC)
    if len(work) != 1 or any(
        w.completed_at is None
        or w.blocked_at is not None
        or w.dispatch_owner
        or w.attempts != 1
        or w.fence != 1
        or w.generation != intent.binding_generation
        or w.lease_until is None
        or aware(w.lease_until) >= now
        for w in work
    ):
        raise unavailable("setup_attempt_in_progress")
    start, end = aware(work[0].due_at) - timedelta(seconds=30), aware(work[0].completed_at) + timedelta(seconds=30)
    if not now - timedelta(days=1) <= start < end <= now - timedelta(minutes=5) or end - start > timedelta(minutes=20):
        raise unavailable("association_audit_window_unavailable")
    return service, binding, operation, selected, start, end


async def reconcile(backend, intent, product_id, project_id, reason, key):
    if (intent.product_id, intent.project_id, intent.actor_id) != (product_id, project_id, backend.actor.user_id):
        raise HTTPException(404, detail={"code": "not_found"})
    service, binding, operation, selection, start, end = await scope(backend, intent)
    if operation.reconcile_key:
        if operation.reconcile_key != key or operation.reconcile_reason != reason or not (operation.readback_ref or {}).get("association_rejection"):
            raise unavailable("idempotency_conflict")
        return operation
    original, revision = deepcopy(operation.readback_ref), operation.revision
    space_id = binding.native_resource_ref["record_id"]
    space = f"arn:aws:aidevops:{selection.region}:{selection.account_id}:agentspace/{space_id}"
    condition = {
        "StringEquals": {"aws:RequestedRegion": selection.region},
        "DateLessThan": {"aws:CurrentTime": (datetime.now(UTC) + timedelta(seconds=30)).isoformat()},
    }
    policy = {
        "Version": "2012-10-17",
        "Statement": [
            {"Effect": "Allow", "Action": "cloudtrail:LookupEvents", "Resource": "*", "Condition": condition},
            {
                "Effect": "Allow",
                "Action": "aidevops:GetAssociation",
                "Resource": [space, space + "/association/" + selection.replace_association["association_id"]],
                "Condition": condition,
            },
        ],
    }
    try:
        async with asyncio.timeout(25):
            provider = await service.selected_provider(
                binding, action_id=intent.operation_id, session_policy=json.dumps(policy, separators=(",", ":"))
            )
            proof = await run_in_threadpool(read_rejection, provider, selection, space_id, intent.operation_id, start, end)
    except ClientError as error:
        code = (error.response.get("Error") or {}).get("Code")
        action = {"LookupEvents": "cloudtrail:LookupEvents", "GetAssociation": "aidevops:GetAssociation"}.get(error.operation_name)
        if code in {"AccessDenied", "AccessDeniedException"} and action:
            raise unavailable("association_reconciliation_read_denied", required_access={**binding.provider_identity, "action": action}) from None
        raise unavailable() from None
    except (BotoCoreError, ValueError, KeyError, TypeError, AttributeError, TimeoutError):
        raise unavailable() from None
    # Recheck ownership, configuration, consent closure and work after provider
    # reads. Persist evidence only; retain the original uncertain journal/gap.
    await scope(backend, intent)
    changed = await backend.db.execute(
        update(BindingOperation)
        .where(
            BindingOperation.tenant_id == intent.tenant_id,
            BindingOperation.operation_id == intent.operation_id,
            BindingOperation.revision == revision,
            BindingOperation.state == "blocked",
            BindingOperation.readback_ref == original,
            BindingOperation.reconcile_key.is_(None),
        )
        .values(readback_ref={**original, "association_rejection": proof}, revision=revision + 1, reconcile_key=key, reconcile_reason=reason)
    )
    if changed.rowcount != 1:
        raise unavailable("association_reconciliation_scope_changed")
    await backend.db.commit()
    await backend.db.refresh(operation)
    return operation
