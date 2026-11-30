"""Read-only supervisor prerequisites; never an admission or enrollment grant."""

import os
import re
from datetime import UTC, datetime

from starlette.concurrency import run_in_threadpool

from src.agentauth.bootstrap import BootstrapRefusedError
from src.agentauth.human_control import require_live_human_membership
from src.agentauth.task_service_policy import TASK_SCOPES, TaskServicePolicyError, TaskServicePolicyStore

from .policy_admission import load_in_force_policy
from .supervisor_contract import PERSONA, aware


def outcome(status, code=None, message=None):
    return dict(status=status, code=code, message=message)


def service_readiness(env=None):
    """Check the same configuration paths used by Task admission and workers.

    This intentionally does not probe models, reserve spend, expose secrets or
    assert live worker health. Real Task admission still checks current authority.
    """
    env = os.environ if env is None else env
    flags = (
        "FEATURE_ORCHESTRATION_ENGINE_ENABLED",
        "ADP_TASK_API_ADMISSION_ENABLED",
        "ADP_TASK_API_HUMAN_ENABLED",
        "ADP_TASK_API_WORKER_ENABLED",
        "ADP_TASK_API_RECOVERY_ENABLED",
    )
    if any(env.get(flag, "false").lower() != "true" for flag in flags):
        return outcome(
            "unavailable", "service_disabled", "The supervisor service is not enabled for this deployment. Contact your platform administrator."
        )
    if not (env.get("ADP_TASK_API_QUEUE_URL") or env.get("ADP_RUN_TASK_QUEUE_URL", "")).strip():
        return outcome("unavailable", "dispatch_unconfigured", "The supervisor service setup is incomplete. Contact your platform administrator.")
    if not all(
        any(role.strip() for role in env.get(name, "").split(","))
        for name in ("ADP_TASK_DISPATCH_PRODUCER_ROLES", "ADP_TASK_RECOVERY_PRODUCER_ROLES")
    ):
        return outcome("unavailable", "dispatch_unconfigured", "The supervisor service setup is incomplete. Contact your platform administrator.")
    # Runtime credentials require the explicit authority table and signing key.
    # Report settlement uses get_store(), which requires artifact storage even
    # when this particular check does not upload an artifact.
    if not all(env.get(name, "").strip() for name in ("AGENT_AUTHORITY_TABLE", "AGENT_RUN_CREDENTIAL_KEY")):
        return outcome("unavailable", "authority_unconfigured", "The supervisor service setup is incomplete. Contact your platform administrator.")
    if not env.get("TASK_ARTIFACT_BUCKET_NAME", "").strip():
        return outcome("unavailable", "storage_unconfigured", "The supervisor service setup is incomplete. Contact your platform administrator.")
    # Protected legacy workers use their normal workload verifier; Task-only
    # workers use the separately bound Task image and service account.
    protected = env.get("AGENT_AUTHORITY_ENABLED", "false").lower() == "true"
    prefix = "AGENT_WORKER" if protected else "ADP_TASK_WORKER"
    digests = list(filter(None, env.get(prefix + "_IMAGE_DIGESTS", "").split(",")))
    account = env.get(prefix + "_SERVICE_ACCOUNT", "agent-authority-worker-sa" if protected else "agent-scaledjob-sa")
    if not digests or any(not re.fullmatch(r"sha256:[0-9a-f]{64}", digest) for digest in digests) or not account.strip():
        return outcome("unavailable", "worker_unconfigured", "The supervisor service setup is incomplete. Contact your platform administrator.")
    return outcome("ready")


async def readiness(db, flow, supervisor):
    service = service_readiness()
    if service["status"] != "ready":
        return service
    try:
        await require_live_human_membership(db, user_id=supervisor.owner_id, tenant_id=flow.org_id)
    except BootstrapRefusedError:
        return outcome(
            "blocked",
            "owner_unavailable",
            "The supervisor's owner no longer has access to this organization. An authorized flow owner must enable supervision again.",
        )
    admission = await load_in_force_policy(db, org_id=flow.org_id, flow_id=flow.id)
    if admission.refusal or admission.policy is None:
        return outcome("blocked", "flow_approval_required", "Accept the flow's execution policy before supervisor checks can start.")
    if aware(admission.policy.expires_at) <= datetime.now(UTC):
        return outcome(
            "blocked", "flow_approval_expired", "The flow's execution approval has expired. Renew it before supervisor checks can continue."
        )
    try:
        policy = await run_in_threadpool(TaskServicePolicyStore().get, tenant_id=flow.org_id, canonical_principal_id="human:" + supervisor.owner_id)
    except TaskServicePolicyError:
        return outcome(
            "unavailable", "owner_access_unavailable", "Supervisor access could not be checked. Retry shortly or contact your platform administrator."
        )
    scopes = policy.get("task_scopes") if policy else None
    personas = policy.get("allowed_personas") if policy else None
    if (
        not policy
        or policy.get("status") != "active"
        or not isinstance(personas, list)
        or PERSONA not in personas
        or not isinstance(scopes, list)
        or "submit" not in scopes
        or any(not isinstance(scope, str) or scope not in TASK_SCOPES for scope in scopes)
    ):
        return outcome(
            "blocked",
            "owner_access_required",
            "Supervisor access is not enabled for this flow's owner. Ask an organization administrator to enable it.",
        )
    return outcome("ready")
