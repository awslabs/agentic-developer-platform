"""Conservative qualification of one pinned Well-Architected Agent Start intent."""

from dataclasses import dataclass
from datetime import UTC, datetime

from l5_services.adapters.protocol import AdapterOutcome
from botocore.exceptions import BotoCoreError, ClientError


@dataclass(frozen=True)
class PreparedGeneration:
    tenant_id: str
    project_id: str
    profile_arn: str
    name: str
    creator: str
    model_hash: str
    request_hash: str
    created_after: datetime
    created_before: datetime
    scope: dict
    additional_context: dict

    def __post_init__(self):
        if (not all((self.tenant_id, self.project_id, self.profile_arn, self.name,
                     self.creator, self.model_hash, self.request_hash,
                     self.scope, self.additional_context))
                or self.created_after.tzinfo is None or self.created_before.tzinfo is None
                or self.created_after > self.created_before):
            raise ValueError("complete pinned generation identity required")


def _matches_identity(item, prepared):
    created_at = item.get("createdAt")
    return (item.get("profileArn") == prepared.profile_arn
            and item.get("name") == prepared.name
            and item.get("createdBy") == prepared.creator
            and isinstance(created_at, datetime) and created_at.tzinfo is not None
            and prepared.created_after.astimezone(UTC) <= created_at.astimezone(UTC)
            <= prepared.created_before.astimezone(UTC))


def _native(prepared, generation_id):
    return {"tenant_id": prepared.tenant_id, "project_id": prepared.project_id,
            "profile_arn": prepared.profile_arn, "generation_id": generation_id}


def start_generation(client, prepared):
    """Submit one pre-admitted intent; caller persists intent before this call."""
    if client.meta.config.retries.get("total_max_attempts") != 1:
        raise ValueError("non-idempotent Start requires disabled SDK retries")
    response = client.start_agent_recommendation_generation(
        profileArn=prepared.profile_arn, types=["ARCHITECTURE"], name=prepared.name,
        additionalContext=prepared.additional_context, scope=prepared.scope,
    )
    if not response.get("id") or not _matches_identity(response, prepared):
        return AdapterOutcome("outcome_unknown")
    return AdapterOutcome("accepted", native_job_ref=_native(prepared, response["id"]))


def reconcile_generation(client, prepared, *, max_pages=20):
    """Read only: incomplete or ambiguous native results never authorize another Start."""
    token = None
    seen_tokens = set()
    candidates = []
    try:
        for _ in range(max_pages):
            request = {"profileArn": prepared.profile_arn, "recommendationType": "ARCHITECTURE"}
            if token:
                request["nextToken"] = token
            response = client.list_agent_recommendation_generations(**request)
            items = response["items"]
            if not isinstance(items, list):
                return AdapterOutcome("outcome_unknown")
            candidates.extend(item["id"] for item in items if item.get("name") == prepared.name
                              and item.get("profileArn") == prepared.profile_arn)
            token = response.get("nextToken")
            if not token:
                break
            if token in seen_tokens:
                return AdapterOutcome("outcome_unknown")
            seen_tokens.add(token)
        else:
            return AdapterOutcome("outcome_unknown")
        if len(candidates) != 1 or not candidates[0]:
            return AdapterOutcome("outcome_unknown")
        detail = client.get_agent_recommendation_generation(
            profileArn=prepared.profile_arn, generationId=candidates[0]
        )
    except (BotoCoreError, ClientError, ConnectionError, TimeoutError,
            KeyError, TypeError, ValueError, OSError, RuntimeError):
        return AdapterOutcome("outcome_unknown")
    if (not isinstance(detail, dict) or detail.get("id") != candidates[0] or not _matches_identity(detail, prepared)
            or detail.get("scope") != prepared.scope
            or detail.get("additionalContext") != prepared.additional_context):
        return AdapterOutcome("outcome_unknown")
    return AdapterOutcome("accepted", native_job_ref=_native(prepared, candidates[0]))


def cancel_generation():
    """The checked SDK model has no Stop operation; preserve native observation."""
    return AdapterOutcome("cancel_unsupported")
