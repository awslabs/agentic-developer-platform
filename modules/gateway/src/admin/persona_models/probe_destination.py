"""Server-owned first-install identity for a dedicated platform probe destination."""

from __future__ import annotations

import asyncio
import json
import re
from datetime import datetime
from uuid import NAMESPACE_URL, uuid5

from src.admin.persona_models.catalogue import COMPATIBILITY_CLASS_CLAUDE, HARNESS_CONTRACT_REVISION
from src.admin.persona_models.request_shape_manifest import expected_request_shape
from src.internal.sts_assume_service import assume_role
from src.proxy.bedrock_signing import DestinationCredentials


def destination_identity(account: str, region: str, environment: str) -> tuple[str, str]:
    if not re.fullmatch(r"[0-9]{12}", account) or not re.fullmatch(r"[a-z0-9-]+", region):
        raise ValueError("Platform model account or region is not configured")
    if not re.fullmatch(r"[a-z][a-z0-9-]{0,31}", environment):
        raise ValueError("Invalid deployment environment")
    identifier = str(uuid5(NAMESPACE_URL, f"adp:platform-model-probe:{account}:{region}:{environment}"))
    return identifier, f"arn:aws:iam::{account}:role/ADP-Agent-{environment}-pmm-platform-probe"


def is_dedicated_probe_destination(destination) -> bool:
    """Match the server-owned identity independently of its qualification status."""
    if not destination.is_platform_registered or destination.owner_org_id is not None or destination.credential_id is not None:
        return False
    try:
        identifier, role = destination_identity(destination.account_id, destination.region, destination.label)
    except ValueError:
        return False
    return destination.id == identifier and destination.role_arn == role


def is_pending_probe_destination(destination) -> bool:
    """Only our exact server-owned row can bootstrap; ordinary routing stays closed."""
    return is_dedicated_probe_destination(destination) and not destination.routing_capable and destination.verified_at is None


def is_claude_probe_slot(slot) -> bool:
    """Recognize only the current, manifest-backed Claude SDK contract."""
    return (
        slot.compatibility_class == COMPATIBILITY_CLASS_CLAUDE
        and slot.harness_contract_revision == HARNESS_CONTRACT_REVISION
        and re.fullmatch(r"(?:us|global)\.anthropic\.claude-[a-z0-9.:-]+", slot.canonical_model_id) is not None
        and expected_request_shape(slot.canonical_model_id) is not None
        and expected_request_shape(slot.canonical_model_id) == slot.expected_request_shape_sha256
    )


def is_supervisor_probe_slot(slot) -> bool:
    """Recognize only the registered supervisor Messages contract, not SDK proof."""
    from src.admin.persona_models.catalogue import catalogue_lookup
    from src.tasks.personas import TASK_PERSONAS

    profile = TASK_PERSONAS["agent-task-flow-supervisor"]
    model = catalogue_lookup(slot.canonical_model_id)
    return (
        model is not None
        and model.lifecycle != "retired"
        and model.compatibility_class == COMPATIBILITY_CLASS_CLAUDE
        and re.fullmatch(r"(?:us|global)\.anthropic\.claude-[a-z0-9.:-]+", slot.canonical_model_id) is not None
        and slot.compatibility_class == profile.compatibility_class
        and slot.harness_contract_revision == profile.harness_contract_revision
        and slot.expected_request_shape_sha256 == profile.request_shape_sha256
    )


async def bootstrap_probe_credentials(destination, slot) -> DestinationCredentials:
    """One paid SDK slot may assume its dedicated role with model-only credentials.

    This does not mark the destination usable. Only the confirmed real model
    receipt completes qualification. There are no malformed provider calls.
    """
    if not is_dedicated_probe_destination(destination):
        raise ValueError("Pending destination requires a registered SDK probe")
    model, region, account = slot.canonical_model_id, slot.region, slot.account_id
    if region not in {"us-east-1", "us-east-2", "us-west-2"}:
        raise ValueError("Dedicated SDK destination requires a supported US source region")
    if model.startswith("openai.gpt-6-"):
        actions = "bedrock:InvokeModel"
        resources = [
            f"arn:aws:bedrock:{region}:{account}:project/default",
            f"arn:aws:bedrock:{region}:{account}:inference-profile/us.{model}",
            *(f"arn:aws:bedrock:{target}::foundation-model/{model}" for target in ("us-east-1", "us-east-2", "us-west-2")),
        ]
    elif is_claude_probe_slot(slot) or is_supervisor_probe_slot(slot):
        actions = ["bedrock:InvokeModel"] if is_supervisor_probe_slot(slot) else ["bedrock:InvokeModel", "bedrock:InvokeModelWithResponseStream"]
        prefix, foundation = model.split(".", 1)
        # Global inference profiles may route across commercial regions (including
        # a regionless foundation ARN). Only region varies: the exact model and
        # the source-account inference profile remain fixed by the SDK manifest.
        regions = ("*",) if prefix == "global" else ("us-east-1", "us-east-2", "us-west-2")
        resources = [
            f"arn:aws:bedrock:{region}:{account}:inference-profile/{model}",
            *(f"arn:aws:bedrock:{target}::foundation-model/{foundation}" for target in regions),
        ]
    else:
        raise ValueError("Pending destination requires a registered SDK probe")
    result = await asyncio.to_thread(
        assume_role,
        role_arn=destination.role_arn,
        external_id=f"adp-platform:{destination.id}",
        session_duration_seconds=900,
        default_region=region,
        user_id="model-invocability-probe",
        agent_id="persona-model-probe",
        task_id=slot.id,
        label="platform-model-probe",
        session_policy=json.dumps({"Version": "2012-10-17", "Statement": [{"Effect": "Allow", "Action": actions, "Resource": resources}]}),
    )
    return DestinationCredentials(
        access_key_id=result.access_key_id,
        secret_access_key=result.secret_access_key,
        session_token=result.session_token,
        expiration=datetime.fromisoformat(result.expiration.replace("Z", "+00:00")),
        region=result.region,
    )
