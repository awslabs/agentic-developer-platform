#!/usr/bin/env python3
"""Agent pod entrypoint: SQS envelope -> vault -> token mint -> clone -> agent exec -> PR.

KEDA's ScaledJob spawns this pod when queue depth >= 1 but does NOT inject
the message body as an env var — the pod receives its own message via the
SQS SDK. On success we DeleteMessage so KEDA sees queue drain. On failure
we leave the message invisible (visibility timeout returns it for retry;
DLQ kicks in after maxReceiveCount).

Performs a 12-step sequence to set up the environment and exec the agent.

Idempotency: uses envelope message_id to prevent duplicate comments/branches.
"""

from __future__ import annotations

import atexit
import json
import logging
import os
import re
import secrets
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from datetime import UTC, datetime
from pathlib import Path

import boto3

from lib.amendment_input import (
    AMENDMENT_BASE_PATH_ENV,
    AuthoringInputError,
    materialize_authoring_input,
)
from lib.abort_sentinel import (
    authorized_abort_reason,
    read_abort_sentinel,
    verify_abort_authorization,
)
from lib.authenticated_http import open_authenticated
from lib.bootstrap_logger import BootstrapLogger
from lib.check_run import create_check_run, update_check_run
from lib.correlation_marker import prepend_correlation_marker
from lib.correlation_store import channel_key, write_pointer
from lib.engine_registration import (
    AMENDMENT_BASE_HASH_ENV,
    AMENDMENT_BASE_VERSION_ENV,
    AMENDMENT_OUTPUT_PATH_ENV,
    AMENDMENT_REQUEST_ENV,
    AMENDMENT_REQUEST_TEXT_ENV,
    FLOW_ID_ENV,
    amendment_artifact_path,
    amendment_registration_note,
    EngineRegistrationError,
    required_draft_registration_note,
)
from lib.handoff_client import HANDOFF_EXPECT_ENV, HANDOFF_REQUIRED_ENV
from lib.handoff_client import handoff_note as delivery_handoff_note
from lib.pr_binding import BINDING_REQUIRED_ENV as PR_BINDING_REQUIRED_ENV
from lib.pr_binding import binding_note as pr_binding_note
from lib.pr_binding import handoff_pending as pr_handoff_pending, resume_handoff as resume_pr_handoff
from lib import run_report
from lib.invocation_completion import (
    InvocationCompletionError,
    is_delivery_completed,
    record_delivery_completed,
)
from lib.invocation_status import (
    clear_control_endpoint,
    register_control_endpoint,
)
from lib.invocation_status import update_status as update_invocation_status
from lib.gateway_credential_client import GatewayCredentialClient, GatewayCredentialError
from lib.github_token import mint_installation_token
from lib.provenance_client import post_provenance
from lib.status_gateway_client import authority_enabled
from lib.review_delivery import prepare_review_delivery
from lib.vault_client import VaultClient

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
logger = logging.getLogger(__name__)

WORK_DIR = Path("/work/repo")
PERSONAS_DIR = Path("/app/personas")
SKILLS_DIR = Path("/app/skills")
AGENT_BINARY = "/app/dist/agent-worker.js"
CODEX_REVIEWER_BINARY = "/app/codex-reviewer/dist/index.js"
CODEX_PERSONA_PREFIX = "agent-codex-"
SHARED_CODEX_PERSONAS = frozenset({"agent-codex-product", "agent-codex-pm", "agent-codex-intent-refinement"})
PERSONAS_NEEDING_AWS = frozenset({"operations", "agent-operations"})


def engine_operations_story(envelope: dict, environ: dict | None = None) -> bool:
    env = environ if environ is not None else os.environ
    graph = envelope.get("orchestration") or {}
    return (
        env.get("ADP_ENGINE_OPERATIONS_EXECUTOR", "").lower() in {"true", "1"}
        and envelope.get("persona") in {"operations", "agent-codex-operations"}
        and bool(graph.get("node_id"))
        and graph.get("executor_role") == "operate"
    )

def record_failed_operations_report(run_report, raw: str | None, *, persona: str, run_id: str) -> bool:
    """Attach a failed story's bounded report to its run before the terminal failure.

    Returns True when a valid report was recorded. Invalid or missing reports are
    skipped silently; the terminal failure is recorded by the caller either way.
    """
    if not raw:
        return False
    try:
        validated = validated_operations_report(raw, persona=persona, run_id=run_id)
        run_report.operations_report(validated)
    except (OSError, ValueError, TypeError, json.JSONDecodeError):
        return False
    except run_report.RunReportError as exc:
        logger.warning("Failed-story operations report deferred: %s", exc.code)
        return False
    logger.info("Operations report recorded for the failed attempt")
    return True


def operations_failure_details(result, *, aborted: bool) -> dict:
    """Terminal failure body for an operations story, in the gateway's accepted shape.

    Use the shared bounded failure contract, including versioned native model
    diagnostics. Arbitrary runtime report fields are not terminal failure fields.
    """
    from lib.codex_failure import failure_details

    returncode = int(getattr(result, "returncode", 0) or 0) if result is not None else 0
    if result is not None and (returncode != 0 or aborted):
        return failure_details(result, aborted=aborted)
    # The worker finished but produced no bounded, verified report.
    return {"category": "contract", "exit_code": 1}


def validated_operations_report(raw: str, *, persona: str, run_id: str) -> str:
    if len(raw.encode("utf-8")) > 24576:
        raise ValueError("operations report exceeds bound")
    report = json.loads(raw)
    if not isinstance(report, dict) or not isinstance(report.get("report"), str) or not 0 < len(report["report"].encode()) <= 12000:
        raise ValueError("operations report missing or exceeds bound")
    if persona == "agent-codex-operations" and report.get("run_id") != run_id:
        raise ValueError("operations report run mismatch")
    return report["report"]


# Retired ADP_BEDROCK_VIA values, mapped to the error shown when one is set.
#
# Issue #4747 (ruling 3 of #4692): `user` routed Bedrock through the customer's
# own assumed credentials, bypassing the gateway — so those calls were billed to
# the customer but written to no `usage_logs` row at all. Per-principal routing
# (#4742-#4746) replaces it with a mapping that reaches the same account *with*
# metering, so the mode is retired rather than migrated.
#
# This is a rejection guard, NOT a routing branch: no path honors `user` as a
# mode. It fails loudly on purpose. Falling through to the trailing `else` would
# silently run the agent on pod IRSA — i.e. platform-billed Bedrock for someone
# who explicitly asked to be billed on their own account. A silent billing
# switch is exactly what the ruling forbids, so an unroutable pod must die
# before it spends anything rather than spend it against the wrong account.
RETIRED_BEDROCK_VIA = {
    "user": (
        "ADP_BEDROCK_VIA=user is retired (issue #4747, ruling 3 of #4692). It billed "
        "Bedrock to the customer's account while writing no usage row, so platform "
        "metering could not see the spend. To route a principal's Bedrock calls to "
        "their own AWS account with metering intact, create a per-principal Bedrock "
        "account mapping (Settings -> Credentials, or the admin Bedrock routing "
        "surface) and leave ADP_BEDROCK_VIA=gateway."
    ),
}

# Exit code by which the Node worker asks for the SQS message to be RETRIED rather
# than acked. Step 13 below deletes the message on every other terminal exit, so a
# plain non-zero exit would destroy the task instead of retrying it.
#
# Issue #4369: the worker's auth watchdog uses this when GitHub 401s survive a
# forced token refresh — the run cannot make progress, but the task is untouched
# and a fresh pod (with a fresh installation token) will succeed. Leaving the
# message alone lets its visibility timeout lapse so SQS redelivers, bounded by the
# queue's maxReceiveCount before it lands in the DLQ. Keep in sync with
# EXIT_RETRYABLE in agent/src/agent-worker.ts.
AGENT_EXIT_RETRYABLE = 75

# Bounds on the aborted run's queue acknowledgement (#3963). Three attempts with a
# linear backoff, so the whole sequence is ~3s — long enough to ride out a
# transient SQS error, short enough to stay well inside the visibility timeout.
# Unbounded retry here would hold the FIFO group for the pod's whole lifetime, and
# the fallback if all attempts fail is sound: the row is already terminal, so the
# redelivery is refused rather than re-executed.
ABORT_ACK_ATTEMPTS = 3
ABORT_ACK_BACKOFF_SECONDS = 1.0

# Bounds on the aborted run's terminal status write (#3963 review finding 3). The
# same shape and the same reasoning as the acknowledgement bounds above, because the
# two writes are the two halves of a reported abort and failing either one has a
# consequence an operator sees: a missing row leaves the dashboard stale and leaves
# the legacy completion guard with nothing to refuse a redelivery with. Bounded for
# the same reason too — the retries run before the DeleteMessage that actually
# prevents the rerun, so a long sequence here would delay the thing that matters
# most. ~3s + ~3s stays well inside the visibility timeout.
ABORT_TERMINAL_WRITE_ATTEMPTS = 3
ABORT_TERMINAL_WRITE_BACKOFF_SECONDS = 1.0

# Personas whose branch-bootstrap logic should NEVER delete an existing remote
# branch. AIDLC runs multiple sequential stages on the same issue/branch, each
# committing artifacts (problem-frame.md, requirements, design, stories, delivery
# plan) without opening a PR until the final stage. The stale-branch reset
# (case (a) in Step 6b) would destroy prior stage commits. These personas always
# fetch + extend instead. Issue #3430.
PERSONAS_EXTENDING_BRANCH = frozenset({"aidlc"})

# Personas whose finish path registers an authored loop proposal with the
# orchestration engine (issue #4528). Only the authoring persona composes a
# proposal, so only it has one to register; every other persona's finish path is
# byte-identical to before. A frozenset rather than an `== "aidlc"` check for the
# same reason as the set above — the gate is a list of personas, and the next one
# added should not require finding this branch.
PERSONAS_REGISTERING_DRAFTS = frozenset({"aidlc"})

# STS session tag values must match [\p{L}\p{Z}\p{N}_.:/=+\-@]*. The natural
# task ID shape `<owner>/<repo>#<issue>` contains '#' which fails validation.
# Replace any character outside the allowed set with '_'.
_STS_TAG_FORBIDDEN = re.compile(r"[^A-Za-z0-9_.:/=+\-@]")


def persona_runtime(persona: str) -> str:
    """Select the model runtime from the trusted persona name only."""
    if persona.startswith(CODEX_PERSONA_PREFIX) and len(persona) > len(CODEX_PERSONA_PREFIX):
        return "codex"
    return "claude"


def worker_command(persona: str, *, operations_story: bool = False) -> list[str]:
    """Return the packaged adapter command for a persona.

    New Codex personas extend this one allow-list without changing the queue
    contract, KEDA resources, or container image.
    """
    if persona_runtime(persona) == "claude":
        if persona == "operations" and operations_story:
            return ["node", "/app/dist/operations-story-entry.js"]
        return ["node", AGENT_BINARY]
    if persona == "agent-codex-reviewer":
        return ["node", CODEX_REVIEWER_BINARY, "--embedded"]
    if persona == "agent-codex-operations" and operations_story:
        return ["node", "/app/codex-harness/dist/github-entry.mjs", "--embedded"]
    if persona in {"agent-codex-developer", "agent-codex-architect"}:
        return ["node", "/app/codex-reviewer/dist/developer-entry.js", "--embedded"]
    if persona in SHARED_CODEX_PERSONAS:
        return ["node", "/app/codex-harness/dist/github-entry.mjs", "--embedded"]
    raise ValueError(f"Codex persona is not packaged yet: {persona}")


def _sanitize_for_sts_tag(value: str) -> str:
    return _STS_TAG_FORBIDDEN.sub("_", value)


# --- Issue #4272: GitHub-token gatekeeper kill-switch ---------------------------
# Mirrors the ADP_PAT_EXECUTION_ENABLED precedent below: default off = today's
# behavior byte-for-byte. When on, the platform GitHub App private key is never
# read in this pod at all — the gateway mints on our behalf, both for the
# bootstrap token and for every in-run refresh — and GH_APP_PRIVATE_KEY is not
# exported to the agent subprocess.
ADP_GH_TOKEN_BROKER_ENV = "ADP_GH_TOKEN_BROKER_ENABLED"


def _gh_token_broker_enabled(environ: dict | None = None) -> bool:
    """Return True when the GitHub-token gatekeeper is enabled (issue #4272)."""
    env = environ if environ is not None else os.environ
    return env.get("ADP_AGENT_AUTHORITY_ENABLED") == "true" or env.get(
        ADP_GH_TOKEN_BROKER_ENV, ""
    ).lower() in ("1", "true", "yes")


# --- Issue #5223: mediated GitHub operations -----------------------------------
# The gatekeeper above still hands this pod a real installation token. That token
# carries `contents: write`, which on GitHub also authorizes
# `PUT /repos/{o}/{r}/pulls/{n}/merge` and cannot be narrowed to one branch — so a
# run whose accepted policy keeps merge human-only cannot be given one, and the
# work used to be refused outright rather than the gate weakened.
#
# When mediation is on, the agent subprocess performs GitHub writes by asking the
# gateway to perform a typed operation (lib/mediated_github.py). No merge-capable
# token reaches the agent, so the human gate survives while the work proceeds.
#
# Default off: the gateway cohort carrying the endpoint must be deployed before any
# worker depends on it existing.
ADP_MEDIATED_GITHUB_ENV = "ADP_MEDIATED_GITHUB_ENABLED"


def _mediated_github_enabled(environ: dict | None = None) -> bool:
    """Return True when the mediated-operations feature is switched on (#5223).

    This is the FEATURE flag, not the per-run decision. It is a pod-level env var, so
    it answers the same for every run in a deployment. Use `_mediated_run` in
    :func:`main` to decide how a particular run behaves; a site that consults this
    directly will treat PAT and non-protected runs as mediated.
    """
    env = environ if environ is not None else os.environ
    return env.get(ADP_MEDIATED_GITHUB_ENV, "").lower() in ("1", "true", "yes")


def _protected_worker(environ: dict | None = None) -> bool:
    """Return True when this run carries protected-worker authority (#5223).

    Mediation is a policy-bearing path: the gateway refuses every mediated operation
    for a run with no accepted policy in force, and refuses it *opaquely* — every
    authorization failure returns the same `404`, deliberately, so the worker cannot
    tell "no policy exists" from "this run's authority was revoked". That means the
    worker cannot decide to fall back on being refused; inferring "no policy, use a
    token" from a 404 would hand a token to a run whose authority was withdrawn,
    which is precisely the outcome mediation exists to prevent.

    So the decision has to be made BEFORE the first call, from something local. This
    is that signal, and it is a necessary condition rather than a full policy check:
    the protected-worker cohort is the only one that carries the run credential and
    workload token every mediated request must present, and `authorize_worker_credential`
    can still refuse an individual run inside it. A run without this authority could
    not authenticate a mediated request at all, so treating it as mediated only
    converts a working token run into a bootstrap failure.
    """
    env = environ if environ is not None else os.environ
    return env.get("ADP_AGENT_AUTHORITY_ENABLED") == "true"


# Every variable that would let the agent subprocess, or a tool it runs, reach
# GitHub with the run's own installation token. Removed together: leaving any one
# behind reintroduces the merge capability mediation exists to withhold.
#
# GH_APP_ID and GH_APP_INSTALLATION_ID are deliberately NOT here — both are public
# identifiers, not credentials, and the bot commit identity is built from the app
# id. Nothing can mint a token from them without the private key, which broker
# mode already withholds.
_MEDIATED_WITHHELD_TOKEN_VARS = (
    "GITHUB_TOKEN",
    "GH_TOKEN",
    "GH_APP_TOKEN",
    "GH_APP_PRIVATE_KEY",
    "GH_APP_KEY",
)

# The token file `git-askpass-helper` and `gh-wrapper` read (#1469). Both resolve it
# as `${ADP_TOKEN_FILE:-/tmp/.adp-gh-token}` — a DEFAULT, not a required variable —
# so unsetting `ADP_TOKEN_FILE` does not stop either from finding the file. The path
# is duplicated here rather than imported because the authority is those two shell
# scripts; if their default moves, this tuple must move with it.
MEDIATED_TOKEN_FILE_PATHS = ("/tmp/.adp-gh-token",)



def _write_pat_token_file(token: str, path: str = "/tmp/.adp-gh-token") -> None:
    """Publish a private token without opening an attacker-precreated file.

    Exclusive random temporary creation avoids following a predictable symlink
    or retaining the permissions of an existing file. Atomic replace replaces
    the destination directory entry, including a symlink, without following it.
    """
    destination = Path(path)
    fd, temporary = tempfile.mkstemp(prefix=".adp-gh-token-", dir=destination.parent)
    try:
        with os.fdopen(fd, "wb") as output:
            output.write(token.encode())
        os.replace(temporary, destination)
    finally:
        Path(temporary).unlink(missing_ok=True)


def _remove_token_file() -> None:
    """Delete the on-disk token, so the shell helpers have nothing to fall back to.

    `gh-wrapper` reads the token file and exports `GH_TOKEN` for the real `gh` it
    execs, unconditionally and before looking at anything else. An agent whose
    environment we stripped would therefore still get an authenticated `gh` — and
    `gh pr merge` with it — straight from the file. Env-scoped withholding is not a
    control while the bytes remain at the path the helpers default to.

    Best-effort by design: in brokered mediation the TS TokenManager never starts,
    so usually there is no file to remove, and a missing file is the expected case
    rather than an error.
    """
    for path in MEDIATED_TOKEN_FILE_PATHS:
        try:
            Path(path).unlink(missing_ok=True)
        except OSError as exc:  # pragma: no cover - unreadable /tmp is not recoverable here
            logger.warning("Could not remove the mediated token file %s: %s", path, exc)


def _withhold_write_token(agent_env: dict) -> None:
    """Keep the run's installation token out of the agent subprocess (#5223).

    Mediation's guarantee is that no merge-capable credential is reachable from the
    agent. That guarantee is only worth anything if the token is actually absent
    from the environment the agent process runs in — an agent that can read
    `$GH_TOKEN` can merge its own PR regardless of what the gateway would have
    refused, and a prompt-injected one can exfiltrate it.

    `GIT_ASKPASS` and `ADP_TOKEN_FILE` go too: the askpass helper falls back to
    `$GITHUB_TOKEN` and otherwise reads a token file the TokenManager refreshes, so
    leaving either in place would let `git push` authenticate with exactly the
    credential being withheld — silently, and outside mediation.

    The env is necessary but not sufficient: both helpers default the token-file path
    when `ADP_TOKEN_FILE` is unset, so the file itself is removed too — see
    :func:`_remove_token_file`.
    """
    for var in _MEDIATED_WITHHELD_TOKEN_VARS:
        agent_env.pop(var, None)
    # Leaving these would let git authenticate straight past mediation.
    agent_env.pop("GIT_ASKPASS", None)
    agent_env.pop("ADP_TOKEN_FILE", None)
    # No refresh loop: there is no token in this env for it to refresh, and a
    # TokenManager that woke up would put one back.
    #
    # Popping this variable is NOT sufficient on its own, and the TS side must not
    # rely on it being the only switch: `githubTokenBroker.isBrokerEnabled` also
    # returns true for `ADP_AGENT_AUTHORITY_ENABLED=true`, which the policy-bearing
    # cohort mediation serves always carries and which this function must leave in
    # place (the whole authority transport — run credential, workload token, status
    # reporting — keys off it). The durable guard is `isMediatedRun` in
    # `agent/src/mediated-github-config.ts`, checked at every mint and at the single
    # `publishToken` write; `ADP_TOKEN_MODE`/`ADP_MEDIATED_GITHUB_ENABLED` below are
    # what it reads.
    agent_env.pop(ADP_GH_TOKEN_BROKER_ENV, None)
    agent_env["ADP_TOKEN_MODE"] = "mediated"
    agent_env[ADP_MEDIATED_GITHUB_ENV] = "true"
    # Unsetting the variable is not enough: the helpers default the path.
    _remove_token_file()


def _broker_installation_token(
    *,
    installation_id: int,
    repo_owner: str,
    repo_name: str,
    cred_client: GatewayCredentialClient | None = None,
) -> tuple[str, str, str]:
    """Mint this run's GitHub token through the gateway gatekeeper.

    Issue #4272. Replaces the in-pod ``mint_installation_token`` (and the vault
    read that fed it) so the platform App private key never enters this process.

    Deliberately has NO local-mint fallback: falling back would keep the key in
    pod memory and quietly undo the whole change. A gatekeeper outage is a loud
    bootstrap failure, which the caller surfaces via _fail_bootstrap_status.

    Returns:
        ``(token, app_id, expires_at)``. The App ID is public (not a credential) and comes
        back from the gateway because the caller still needs it for the bot commit
        identity and for the GH_APP_ID the JS TokenManager gates on — both of
        which used to be read from the vault alongside the private key.

    Raises:
        RuntimeError: if the gateway is not configured for this pod.
        GatewayCredentialError: if the gatekeeper call fails.
    """
    client = cred_client or GatewayCredentialClient()
    if not client.is_configured:
        raise RuntimeError(
            f"{ADP_GH_TOKEN_BROKER_ENV} is on but the gateway is not reachable from this pod "
            "(neither ADP_GATEWAY_ENDPOINT nor VAULT_GATEWAY_URL+VAULT_INTERNAL_API_KEY is set). "
            "Refusing to fall back to an in-pod mint."
        )

    result = client.github_installation_token(
        installation_id=int(installation_id),
        repo_owner=repo_owner,
        repo_name=repo_name,
        purpose="bootstrap GitHub token for agent run",
    )
    expires_at = result.get("expires_at", "")
    try:
        expiry = datetime.fromisoformat(expires_at.replace("Z", "+00:00"))
        if expiry.tzinfo is None or expiry <= datetime.now(UTC):
            raise ValueError("expired token")
        if not result.get("token") or not result.get("app_id"):
            raise ValueError("missing token or app ID")
    except (ValueError, TypeError, AttributeError):
        raise RuntimeError("GitHub broker returned an unusable token or expiry") from None
    _remember_broker_token_repositories(result.get("repositories"), f"{repo_owner}/{repo_name}")
    return result["token"], str(result["app_id"]), expires_at


# Issue #9550: the repositories the gateway minted the run's token for. The run's
# own repository is always present; more entries only when the gateway proved the
# run's repository is a source of exactly one Product that binds others in the same
# installation. Exported to the agent as ``TARGET_REPOS`` so the hosted AIDLC emit
# step can file stories in their own repositories.
_BROKER_TOKEN_REPOSITORIES: list[str] = []
_REPOSITORY_FULL_NAME = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")


def _remember_broker_token_repositories(listed: object, primary: str) -> None:
    repositories = [primary]
    if isinstance(listed, list):
        for item in listed:
            if isinstance(item, str) and _REPOSITORY_FULL_NAME.fullmatch(item) and item not in repositories:
                repositories.append(item)
    _BROKER_TOKEN_REPOSITORIES[:] = repositories


def broker_token_repositories(primary: str) -> list[str]:
    """Repositories the current GitHub token reaches; ``[primary]`` when not brokered."""
    if _BROKER_TOKEN_REPOSITORIES and _BROKER_TOKEN_REPOSITORIES[0] == primary:
        return list(_BROKER_TOKEN_REPOSITORIES)
    return [primary]


class PatResolutionResult:
    """Result of _resolve_execution_token() — PAT mode or App fallback."""

    __slots__ = ("token_mode", "token", "github_login", "warning")

    def __init__(
        self,
        token_mode: str = "app",
        token: str | None = None,
        github_login: str = "",
        warning: str | None = None,
    ):
        self.token_mode = token_mode
        self.token = token
        self.github_login = github_login
        self.warning = warning


def _resolve_execution_token(
    *,
    envelope: dict,
    environ: dict,
    cred_client: GatewayCredentialClient | None = None,
    bootstrap_log: "BootstrapLogger | None" = None,
) -> PatResolutionResult:
    """Decide PAT vs App token mode and resolve PAT if needed.

    Extracted from the inline entrypoint logic for testability (issue #3385).

    Args:
        envelope: Parsed SQS envelope dict.
        environ: Environment dict (usually os.environ).
        cred_client: Optional GatewayCredentialClient instance (created if None).
        bootstrap_log: Optional bootstrap logger (steps logged if provided).

    Returns:
        PatResolutionResult with token_mode, resolved token (if PAT), and login.

    Raises:
        RuntimeError: If PAT resolution or validation fails (no App fallback).
    """
    pat_execution_enabled = environ.get("ADP_PAT_EXECUTION_ENABLED", "").lower() in (
        "1",
        "true",
        "yes",
    )
    token_source = envelope.get("token_source")

    # Not enabled or not PAT → App path
    if not (pat_execution_enabled and token_source == "pat"):
        warning = None
        if token_source == "pat" and not pat_execution_enabled:
            warning = (
                "token_source=pat requested but ADP_PAT_EXECUTION_ENABLED "
                "not set — falling back to App token path"
            )
            logger.warning("%s (message_id=%s)", warning, envelope.get("message_id"))
        return PatResolutionResult(token_mode="app", warning=warning)

    # PAT resolution (C1)
    if bootstrap_log:
        bootstrap_log.step_start(2, "pat_resolve", mode="explicit")

    if cred_client is None:
        cred_client = GatewayCredentialClient()

    actor = envelope.get("actor", {})
    actor_user_id = envelope.get("user_id") or actor.get("user_id", "")
    persona = envelope.get("persona", "")
    message_id = envelope.get("message_id", "")
    source_ref = envelope.get("source_ref", {})
    repo = source_ref.get("repo", "")
    issue = source_ref.get("issue", "")

    try:
        result = cred_client.raw_read(
            user_id=actor_user_id,
            agent_id=persona,
            task_id=message_id or f"{repo}/{issue}",
            service="github",
            label="github-pat",
            purpose="entrypoint: PAT resolution for execution token",
        )
        pat_token = result["value"]
    except GatewayCredentialError as exc:
        if bootstrap_log:
            bootstrap_log.step_error(2, "pat_resolve", exc)
            bootstrap_log.close()
        raise RuntimeError(
            f"PAT mode requested (token_source=pat) but credential resolution failed: {exc}"
        ) from exc

    if bootstrap_log:
        bootstrap_log.step_success(2, "pat_resolve")

    # PAT zero-token guard (C4) — validate before clone
    if bootstrap_log:
        bootstrap_log.step_start(3, "pat_validate")

    try:
        req = urllib.request.Request(
            "https://api.github.com/user",
            headers={
                "Authorization": f"Bearer {pat_token}",
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": "2022-11-28",
            },
        )
        with open_authenticated(req, timeout=15) as resp:
            user_data = json.loads(resp.read().decode("utf-8"))
            github_login = user_data.get("login", "")
    except urllib.error.HTTPError as exc:
        if exc.code == 401:
            err = RuntimeError(
                "PAT validation failed: token is expired or revoked. "
                "Please register a new PAT in Settings > Credentials."
            )
        elif exc.code == 403:
            err = RuntimeError(
                "PAT validation failed: token lacks required permissions. "
                "Ensure the PAT has Contents, Issues, and Pull Requests "
                "scopes."
            )
        else:
            err = RuntimeError(f"PAT validation failed: HTTP {exc.code}")
        if bootstrap_log:
            bootstrap_log.step_error(3, "pat_validate", err)
            bootstrap_log.close()
        raise err from exc
    except Exception as exc:
        err = RuntimeError(f"PAT validation failed: {exc}")
        if bootstrap_log:
            bootstrap_log.step_error(3, "pat_validate", err)
            bootstrap_log.close()
        raise err from exc

    if bootstrap_log:
        bootstrap_log.step_success(3, "pat_validate", github_login=github_login)

    return PatResolutionResult(token_mode="pat", token=pat_token, github_login=github_login)


def envelope_provider(envelope: dict) -> str:
    """Resolve qualified flow sources and legacy webhook provider markers."""
    source_provider = envelope["source_ref"].get("provider")
    payload_provider = (envelope.get("payload") or {}).get("provider")
    if source_provider and payload_provider and source_provider != payload_provider:
        raise ValueError("Envelope provider markers disagree")
    provider = source_provider or payload_provider or "github"
    if provider not in {"github", "gitlab"}:
        raise ValueError("Unsupported envelope provider")
    return provider


def parse_envelope(raw: str) -> dict:
    """Step 1: Parse SQS envelope and extract required fields."""
    env = json.loads(raw)
    required = ("tenant_id", "persona", "source_ref")
    for key in required:
        if key not in env:
            raise ValueError(f"Envelope missing required field: {key}")
    src = env["source_ref"]
    if not isinstance(src, dict):
        raise ValueError("source_ref must be an object")
    provider = envelope_provider(env)
    required_source = ("repo", "issue") if provider == "gitlab" else ("installation_id", "repo", "issue")
    for key in required_source:
        if key not in src:
            raise ValueError(f"source_ref missing required field: {key}")
    if provider == "gitlab" and env.get("channel") == "orchestration":
        # Engine assignments carry the accepted immutable project identity.
        # Native legacy mentions still use their deployment-bound session path.
        if src.get("provider") != "gitlab":
            raise ValueError("GitLab flow requires a qualified source_ref provider")
        for key in ("instance", "repo"):
            if not isinstance(src.get(key), str) or not src[key].strip():
                raise ValueError(f"GitLab source_ref requires {key}")
        for key in ("provider_repository_id", "issue"):
            if type(src.get(key)) is not int or src[key] < 1:
                raise ValueError(f"GitLab source_ref requires a positive {key}")
    return env


def run_cmd(args: list[str], **kwargs) -> subprocess.CompletedProcess:
    """Run a shell command, raising on failure."""
    return subprocess.run(
        args, check=True, capture_output=True, text=True, **kwargs
    )  # nosemgrep: dangerous-subprocess-use-audit


def task_queue_enabled() -> bool:
    """Use pod-bound queue delivery without changing legacy runtime authority."""
    return authority_enabled() or os.environ.get("ADP_TASK_API_WORKER_ENABLED", "").lower() in {"true", "1", "yes"}


def _receive_one_message(queue_url: str, region: str):
    """Block for up to 20s waiting for one SQS message.

    Returns (body, receipt_handle) or (None, None) if the queue is empty
    after the long-poll window. FIFO queues require MessageGroupId-aware
    receive semantics; for single-message-at-a-time processing the defaults
    are fine.
    """
    if task_queue_enabled():
        from lib.task_gateway_client import own_task

        body = own_task()
        return body, "run-bound-task" if body is not None else None
    sqs = boto3.client("sqs", region_name=region)
    resp = sqs.receive_message(
        QueueUrl=queue_url,
        MaxNumberOfMessages=1,
        WaitTimeSeconds=20,
        AttributeNames=["All"],
        MessageAttributeNames=["All"],
    )
    messages = resp.get("Messages", [])
    if not messages:
        return None, None
    msg = messages[0]
    return msg["Body"], msg["ReceiptHandle"]


def _delete_message(queue_url: str, region: str, receipt_handle: str) -> None:
    """Ack-by-delete so the message doesn't come back after visibility timeout."""
    if task_queue_enabled():
        from lib.task_gateway_client import acknowledge_task

        acknowledge_task()
        return
    boto3.client("sqs", region_name=region).delete_message(
        QueueUrl=queue_url,
        ReceiptHandle=receipt_handle,
    )


# ---------------------------------------------------------------------------
# SQS visibility heartbeat — keeps long-running agent messages in-flight
# without requiring the base visibility_timeout to match max run time.
# ---------------------------------------------------------------------------

# Defaults: extend visibility by 300s every 120s. Missing ~2 consecutive
# heartbeats frees the message (safety margin = 300 - 120 = 180s).
HEARTBEAT_INTERVAL = int(os.environ.get("HEARTBEAT_INTERVAL", "120"))
HEARTBEAT_EXTEND = int(os.environ.get("HEARTBEAT_EXTEND", "300"))
TASK_HEARTBEAT_INTERVAL = 30


class VisibilityHeartbeat:
    """Daemon thread that periodically extends SQS message visibility.

    Ensures a healthy, long-running worker keeps its message in-flight
    indefinitely while a dead worker's message frees in ~5 minutes (the base
    visibility timeout) because the heartbeat stops.

    Usage:
        hb = VisibilityHeartbeat(queue_url, region, receipt_handle)
        hb.start()
        # ... run agent ...
        hb.stop()  # blocks until thread exits
    """

    def __init__(
        self,
        queue_url: str,
        region: str,
        receipt_handle: str,
        *,
        interval: float | None = None,
    ) -> None:
        self._queue_url = queue_url
        self._region = region
        self._receipt_handle = receipt_handle
        self._interval = HEARTBEAT_INTERVAL if interval is None else interval
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._extensions = 0
        self._consecutive_failures = 0

    def start(self) -> None:
        """Start the heartbeat daemon thread."""
        self._thread = threading.Thread(
            target=self._run, name="sqs-visibility-heartbeat", daemon=True
        )
        self._thread.start()
        logger.info(
            "Heartbeat started (interval=%ds, extend=%ds)",
            self._interval,
            HEARTBEAT_EXTEND,
        )

    def stop(self) -> None:
        """Signal the heartbeat to stop and wait for it to exit.

        Must be called BEFORE _delete_message to avoid racing the receipt
        handle invalidation.
        """
        self._stop_event.set()
        if self._thread is not None:
            self._thread.join(timeout=self._interval + 5)
        logger.info("Heartbeat stopped (total extensions=%d)", self._extensions)

    def _run(self) -> None:
        """Heartbeat loop: sleep for interval, then extend visibility."""
        # Create a per-thread SQS client (boto3 clients are not thread-safe).
        try:
            if task_queue_enabled():
                from lib.task_gateway_client import heartbeat_task

                extend = heartbeat_task
            else:
                sqs = boto3.client("sqs", region_name=self._region)

                def extend():
                    return sqs.change_message_visibility(
                        QueueUrl=self._queue_url,
                        ReceiptHandle=self._receipt_handle,
                        VisibilityTimeout=HEARTBEAT_EXTEND,
                    )
        except Exception as exc:
            logger.warning("Heartbeat: failed to create SQS client: %s", exc)
            return
        while not self._stop_event.wait(timeout=self._interval):
            try:
                extend()
                self._extensions += 1
                self._consecutive_failures = 0
                logger.debug("Heartbeat extended visibility (extensions=%d)", self._extensions)
            except Exception as exc:
                self._consecutive_failures += 1
                if self._consecutive_failures >= 3:
                    logger.warning(
                        "Heartbeat: %d consecutive failures (latest: %s). "
                        "Message may become visible for redelivery.",
                        self._consecutive_failures,
                        exc,
                    )
                else:
                    logger.debug("Heartbeat extension failed (will retry): %s", exc)


def _invocation_identity_decides_replay(envelope: dict) -> bool:
    """Whether this run's replay verdict comes from its protected invocation.

    True when the run reached here through protected dispatch, which is the only
    mechanism that can answer "is this delivery a replay?" about *this
    invocation* rather than about the issue. `bootstrap_run_identity` has already
    exchanged the pod's Kubernetes proof and the full envelope digest for a
    credential at that point; the gateway admits the invocation only if its
    dispatch record is still `pending`, the attempt matches and no other pod is
    bound to it, and it holds the transactional work claim for
    (tenant, repository, issue). A replay of a completed execution cannot pass
    that bind — so by the time control reaches the guard, replay is already
    refused and a merged PR on the branch adds nothing.

    Conditions mirror `bootstrap_run_identity`'s own (issue #5127): the
    envelope's `work_claim_required`, the `ADP_WORK_CLAIMS_ENABLED` deployment
    setting, or agent authority being on. Read here rather than threaded back
    from that call because it returns None when authority is off, and a bare
    None cannot distinguish "authority off" from "claims not required".

    False means this deployment has NOT enabled protected dispatch, and the
    legacy branch-history guard below stays in force for it, byte for byte.
    """
    return (
        envelope.get("work_claim_required") is True
        or os.environ.get("ADP_WORK_CLAIMS_ENABLED", "false").lower() == "true"
        or authority_enabled()
        or run_report.enabled()
    )


def _is_already_completed(repo: str, issue: int, token: str) -> bool:
    """Check if the agent branch for this issue already has a merged PR.

    Returns True if the issue has a merged PR from the agent branch
    (agent/issue-NNN), indicating a prior run already completed successfully.
    This is the idempotency guard for SQS redelivery (issue #1864).

    **Legacy path only.** A merged PR on `agent/issue-N` proves that *somebody*
    finished *something* on this issue once — not that *this* invocation already
    ran. So it cannot tell a genuinely fresh authorized run (the reviewer after
    the developer, a repair after review findings) from a stale redelivery, and
    once any PR for an issue merged it refuses every later run on that issue
    (issue #5335). Under protected dispatch the invocation's own admission
    answers the question precisely, so this is consulted only when
    `_invocation_identity_decides_replay` is False. Kept, rather than removed,
    so a deployment that has not enabled claims keeps its current behaviour.

    Fail-open: returns False on any error (so the run proceeds normally).
    """
    branch_name = f"agent/issue-{issue}"
    try:
        result = subprocess.run(
            [
                "gh",
                "pr",
                "list",
                "--repo",
                repo,
                "--head",
                branch_name,
                "--state",
                "merged",
                "--json",
                "number",
                "--jq",
                ".[0].number // empty",
            ],
            capture_output=True,
            text=True,
            check=False,
            env={**os.environ, "GH_TOKEN": token},
        )
        if result.returncode == 0 and result.stdout.strip():
            logger.info(
                "Idempotency check: found merged PR #%s on branch %s",
                result.stdout.strip(),
                branch_name,
            )
            return True
    except Exception as exc:
        logger.warning("Idempotency check failed (proceeding with run): %s", exc)
    return False


def _mediated_already_completed() -> bool:
    """The idempotency guard, answered through mediation instead of a token (#5223).

    `_is_already_completed` runs `gh pr list` under the run's installation token,
    which is precisely the credential a mediated run does not have. The protected
    read returns this assignment's own pull request, so the same question is
    answered without one.

    It is also the stronger check. `gh pr list --head agent/issue-N` matches on a
    branch NAME, and a branch name is not ours to control: anyone who can fork the
    repository can push `agent/issue-N` to their fork and open a PR into `main`,
    which would make this guard skip a run that never happened. The gateway decides
    ownership on the immutable head repository id instead, so a fork's identically
    named branch cannot present itself as this run's completed work.

    Fail-open, matching the token path's contract: a guard that cannot reach the
    gateway must let the run proceed. The cost of proceeding is a duplicate run; the
    cost of failing closed is silently dropping real work.
    """
    try:
        from lib import mediated_github

        result = mediated_github.read_repository()
    except Exception as exc:
        logger.warning("Mediated idempotency check failed (proceeding with run): %s", exc)
        return False

    # The route answers `{"repository": {...}, "branch": ..., "idempotency_key": ...}`,
    # so the pull request is nested one level down. Reading it off the top level
    # always found nothing, which made this guard silently answer "not completed"
    # for every run — the failure mode is a duplicate run, which is quiet.
    if not isinstance(result, dict):
        return False
    repository = result.get("repository")
    if not isinstance(repository, dict):
        return False
    pull = repository.get("pull_request")
    if not isinstance(pull, dict):
        return False

    # GitHub's `state` is "open" or "closed" — never "merged". Merged-ness is a
    # SEPARATE boolean, which the gateway derives from `merged_at` and reports as
    # `merged`. Comparing state against "merged" could not ever be true, so the
    # guard could not fire even once the nesting was right. Both halves had to be
    # wrong for the symptom to be invisible.
    if pull.get("merged") is not True:
        return False
    logger.info(
        "Idempotency check (mediated): assignment's PR #%s is already merged",
        pull.get("number"),
    )
    return True


def _already_completed(repo: str, issue: int, token: str, *, mediated: bool) -> bool:
    """Dispatch the idempotency guard to whichever authority this run actually has."""
    if mediated:
        return _mediated_already_completed()
    return _is_already_completed(repo, issue, token)


def _read_run_reports(directory: str = "/tmp") -> tuple[str, str]:
    """Read GitHub's bounded display and the independent explanation archive.

    Older workers only wrote the GitHub display. Preserve it as a clearly
    labeled fallback; never describe that potentially clipped record as full.
    Each read is best-effort so one missing artifact cannot hide the other.
    """

    def read(name: str) -> str:
        try:
            with open(os.path.join(directory, name), "r", encoding="utf-8") as fh:
                return fh.read()
        except FileNotFoundError:
            return ""
        except Exception as exc:
            logger.warning("Could not read report %s (non-fatal): %s", name, exc)
            return ""

    github_text = read("adp-check-run-final.md")
    transcript_text = read("adp-run-transcript.md")
    if not transcript_text.strip():
        transcript_text = (
            (
                "_Archive source: GitHub display fallback. The independent explanation "
                "transcript was unavailable; this record may be truncated or incomplete._\n\n"
                + github_text
            )
            if github_text
            else ""
        )
    # The child writes this atomically after each observation. Preserve its last
    # checklist even when it exits before CheckRunStreamer can flush a transcript.
    # The invocation match prevents stale artifacts from crossing run boundaries.
    if not transcript_text.startswith("<!-- adp-run-record:v1 "):
        try:
            import base64
            with open(os.path.join(directory, "adp-run-record.json"), "rb") as fh:
                raw = fh.read(1024 * 1024 + 1)
            if len(raw) <= 1024 * 1024:
                record = json.loads(raw)
                invocation = os.environ.get("ADP_MESSAGE_ID")
                if (isinstance(record, dict) and record.get("version") == 1
                        and invocation and record.get("invocation_id") == invocation):
                    encoded = base64.b64encode(raw).decode("ascii")
                    transcript_text = (
                        f"<!-- adp-run-record:v1 {encoded} -->\n\n"
                        "## Partial run record\n\n"
                        "Recovered the last saved observations after the child exited. "
                        "The explanation transcript may be incomplete. "
                        "Checklist state is agent-reported, not proof of acceptance.\n\n"
                        + transcript_text
                    )
        except (OSError, ValueError, UnicodeError):
            pass  # A missing or malformed report cannot block terminal handling.
    return github_text, transcript_text


def _with_worker_exit_observation(transcript: str, returncode: int) -> str:
    """Retain the observed process exit without predicting the final delivery outcome."""
    if not transcript:
        return transcript
    return transcript + (
        "\n\n## Worker exit observation\n\n"
        f"Child process exit code: {returncode}. "
        "This records process exit only. Delivery validation and final invocation "
        "status are recorded separately by the platform.\n"
    )


def _upload_transcript_to_s3(
    final_text: str, repo: str, issue: int, message_id: str, arrived_at: str, persona: str
) -> str | None:
    """Upload the captured explanation transcript or labeled fallback (best-effort).

    Object key: {persona}/{org}/{repo_name}/issue-{issue}/{timestamp}-{run_id}.md

    Returns the S3 object key on success, None on skip/failure.

    Skips silently if AGENT_RUN_LOGS_BUCKET is unset (backward compat for
    un-applied accounts) or if final_text is empty. Failures are logged but
    NEVER affect pod exit code — same contract as check-run finalize.
    """
    from lib.status_gateway_client import authority_enabled, upload_transcript

    if authority_enabled():
        if not final_text:
            return None
        try:
            return upload_transcript(final_text)
        except Exception:
            logger.warning("Own-run transcript upload unavailable (non-fatal; maximum 8 MiB)")
            return None
    bucket = os.environ.get("AGENT_RUN_LOGS_BUCKET", "")
    if not bucket or not final_text:
        return None

    try:
        # Build the S3 object key: {org}/{repo}/issue-{N}/{timestamp}-{run_id}.md
        # arrived_at is ISO format (e.g. "2026-07-06T15:35:57Z"); convert to
        # compact UTC form for key prefix. Fall back to "unknown" on error.
        timestamp = arrived_at.replace("-", "").replace(":", "").replace(".", "")
        # Truncate to YYYYMMDDTHHMMSSz form (strip sub-seconds if present)
        if "T" in timestamp:
            timestamp = timestamp.split("Z")[0] + "Z"
        else:
            timestamp = "unknown"

        # run_id: use first 8 chars of message_id for disambiguation
        run_id = (message_id or "norunid")[:8]

        key = f"{persona}/{repo}/issue-{issue}/{timestamp}-{run_id}.md"

        s3 = boto3.client("s3", region_name=os.environ.get("AWS_REGION", "us-east-1"))
        s3.put_object(
            Bucket=bucket,
            Key=key,
            Body=final_text.encode("utf-8"),
            ContentType="text/markdown",
        )
        logger.info(
            "Transcript uploaded to s3://%s/%s (%d bytes)",
            bucket,
            key,
            len(final_text.encode("utf-8")),
        )
        return key
    except Exception as exc:
        logger.warning("Failed to upload transcript to S3 (non-fatal): %s", exc)
        return None


# ---------------------------------------------------------------------------
# GitLab Tier-A acknowledge path (Issue #3436)
# ---------------------------------------------------------------------------
# Minimal handler for GitLab-originated messages: posts an ack comment on the
# source issue, creates a branch, and deletes the SQS message. Full agent
# execution on GitLab repos (clone, code, MR) is deferred to Phase 1 (#3329).
# ---------------------------------------------------------------------------


def _run_gitlab_developer(envelope, queue_url, region, receipt_handle, task_heartbeat=None):
    """Native SDK execution, using the same authority/control/activity as GitHub."""
    import tempfile
    from lib.run_identity import bootstrap_run_identity
    from lib.status_gateway_client import post_self
    from lib.gitlab_checkout import prepare
    from lib.gitlab_result import published_result
    from lib.agent_process import run_agent
    from adp_trigger.transport_identity import preserve_worker_identity

    persona = envelope.get("persona")
    if not _protected_worker() or persona not in {"aidlc", "agent-codex-developer", "agent-codex-architect", "agent-codex-product", "agent-codex-intent-refinement", "agent-codex-reviewer", "agent-codex-pm", "agent-codex-operations"}:
        raise RuntimeError("GitLab execution requires a protected supported persona dispatch")
    message_id, arrived_at = envelope["message_id"], envelope["arrived_at"]
    tenant = envelope["tenant_id"]
    identity = bootstrap_run_identity(envelope)
    if identity is None:
        raise RuntimeError("GitLab run authority unavailable")
    os.environ.update(ADP_MESSAGE_ID=message_id, ADP_TENANT_ID=tenant, TENANT_ID=tenant,
                      ADP_CORRELATION_ID=envelope["correlation"].get("correlation_id", message_id), ADP_ROOT_HUMAN_ID=envelope["correlation"]["root_human_id"],
                      ADP_IS_HUMAN_ROOTED="true", ADP_CHAIN_DEPTH=str(envelope["correlation"].get("chain_depth", 0)))
    from lib import gitlab_flow_delivery
    flow_delivery = None
    proxy, registered = None, False
    defer_delivery, replayed = False, False
    host_environment = {}
    heartbeat = task_heartbeat or VisibilityHeartbeat(queue_url, region, receipt_handle)
    if task_heartbeat is None:
        heartbeat.start()
    status, summary, rc = "failed", "GitLab developer did not complete", 1
    try:
        flow_delivery = gitlab_flow_delivery.prepare(envelope)
        if flow_delivery is not None and run_report.enabled() and resume_pr_handoff():
            receipt = run_report.request().get("terminal_receipt") or {}
            if receipt.get("outcome") not in {"complete", "failed"}:
                raise run_report.RunReportError("terminal_report_unacknowledged")
            if not update_invocation_status(message_id, arrived_at, receipt["outcome"], summary="Engine delivery report recovered"):
                raise run_report.RunReportError("activity_report_unacknowledged")
            _delete_message(queue_url, region, receipt_handle)
            replayed = True
            return 0
        with tempfile.TemporaryDirectory(prefix="adp-gitlab-") as directory:
            session = post_self("/gitlab/session", {})
            env = prepare(session, envelope, WORK_DIR, directory)
            from lib.repository_context import repository_context_environment
            env.update(repository_context_environment(envelope))
            # Match GitHub's dispatch model for every native SDK child, including
            # reviewer repairs and AI-DLC stages, without changing the worker's defaults.
            for field in ("model_requested", "model_resolved"):
                name = f"ADP_{field.upper()}"
                if envelope.get(field):
                    env[name] = envelope[field]
                else:
                    env.pop(name, None)
            env["ANTHROPIC_MODEL"] = envelope.get("model_resolved") or env.get(
                "ANTHROPIC_MODEL", "global.anthropic.claude-sonnet-5"
            )
            session.pop("token", None)
            if flow_delivery is not None or persona == "aidlc":
                for name in ("ADP_REPOSITORY_PROVIDER", "ADP_GITLAB_INSTANCE", "ADP_GITLAB_PROJECT_ID", "ADP_GITLAB_TOKEN_FILE", "TARGET_REPO", "ISSUE_NUMBER"):
                    host_environment[name] = os.environ.get(name)
                    os.environ[name] = env[name]
                if flow_delivery is not None:
                    run_report.begin_delivery()
            preserve_worker_identity(env)
            # The run has no AWS deployment assignment. Retain only the dedicated
            # transport identity used by proxy/status, not AWS shell credentials.
            for key in ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN", "AWS_ROLE_ARN",
                        "AWS_WEB_IDENTITY_TOKEN_FILE", "AWS_PROFILE", "AWS_CONFIG_FILE", "AWS_SHARED_CREDENTIALS_FILE"):
                env.pop(key, None)
            if persona != "aidlc":
                _stage_personas_and_skills()
            if not update_invocation_status(message_id, arrived_at, "in_progress", run_id=os.environ.get("JOB_NAME", os.environ.get("HOSTNAME", ""))):
                raise RuntimeError("GitLab Activity start was not recorded")
            registered = _setup_agent_control(env, message_id, arrived_at)
            proxy = _start_sigv4_proxy(env, tenant)
            if proxy is None:
                raise RuntimeError("Model gateway proxy unavailable")
            if persona == "aidlc":
                # Match the existing Claude gateway transport; starting the proxy
                # alone does not configure the SDK's Bedrock client.
                env.update(CLAUDE_CODE_USE_BEDROCK="1", CLAUDE_CODE_SKIP_BEDROCK_AUTH="1",
                           CLAUDE_CODE_DISABLE_BEDROCK_CONTENT_TYPE_GUARD="1",
                           ANTHROPIC_BEDROCK_BASE_URL=f"http://127.0.0.1:{env.get('SIGV4_PROXY_PORT', '9090')}")
                env.pop("ANTHROPIC_BASE_URL", None)
            env["ADP_REQUIRE_IMPLEMENTATION_PROGRESS"] = "true" if persona == "agent-codex-developer" else "false"
            # Root authority is two hours; reserve time for publication and cleanup.
            env["CODEX_DEVELOPER_TURN_TIMEOUT_MS"] = str(100 * 60 * 1000)
            review_input = json.dumps({**envelope, **({"gitlab_review": session["review"]} if "review" in session else {})}).encode() if persona == "agent-codex-reviewer" else None
            from lib.task_board_reporter import TaskBoardReporter
            board_file = Path(directory) / "task-board.json"
            env["ADP_TASK_BOARD_SNAPSHOT_FILE"] = str(board_file)
            env["ADP_STORY_CHECKPOINT_FILE"] = str(board_file) + ".checkpoint"
            # Match the GitHub worker: streamed developer output is not captured,
            # so its native terminal error arrives through the private report.
            diagnostic_file = Path(directory) / "failure.json"
            env["ADP_FAILURE_REPORT_FILE"] = str(diagnostic_file)
            aidlc_link = None
            with TaskBoardReporter(board_file, message_id):
                if persona == "aidlc":
                    from lib.gitlab_aidlc import run as run_aidlc
                    from types import SimpleNamespace

                    def generate_stage(prompt):
                        output = Path(directory) / "aidlc-stage.json"
                        output.unlink(missing_ok=True)
                        stage_env = {**env, "ADP_AIDLC_STAGE_OUTPUT": str(output), "WORK_DIR": WORK_DIR}
                        stage_result = run_agent(["node", "/app/dist/gitlab-aidlc-entry.js"], cwd=WORK_DIR,
                                                 env=stage_env, timeout=100 * 60, input=json.dumps({"prompt": prompt}).encode())
                        if stage_result.returncode != 0 or not output.is_file() or output.stat().st_size > 256 * 1024:
                            raise RuntimeError("AI-DLC planning stage incomplete; retry on the intent issue")
                        return json.loads(output.read_text())

                    try:
                        aidlc_link = run_aidlc(WORK_DIR, env, generate_stage)
                    except Exception:
                        from lib.gitlab_aidlc import broker
                        try:
                            broker("note", key="failure:" + message_id, description=(
                                "AI-DLC could not complete this run. Saved planning artifacts and published issues are retained. "
                                "Retry the exact approve or revise command from the latest planning gate; "
                                "if no gate exists, mention `@agent-aidlc` again. See ADP Activity for the failure. "
                                "A failed run does not confirm delivery-flow registration."
                            ))
                        except Exception:
                            logger.warning("AI-DLC failure note could not be published")
                        raise
                    result = SimpleNamespace(returncode=0)
                else:
                    result = run_agent(worker_command(persona, operations_story=persona == "agent-codex-operations"), cwd=WORK_DIR, env=env, timeout=110 * 60, input=review_input,
                                       capture_output=persona == "agent-codex-reviewer")
            if persona != "agent-codex-reviewer" and result.returncode != 0 and diagnostic_file.is_file():
                with diagnostic_file.open() as diagnostic:
                    result.stdout = diagnostic.read(16 * 1024)
            _record_session_id(message_id, arrived_at)
            meta = _read_result_metadata() or {}
            _, transcript = _read_run_reports()
            key = _upload_transcript_to_s3(_with_worker_exit_observation(transcript, result.returncode),
                                          envelope["source_ref"]["repo"], envelope["source_ref"]["issue"],
                                          message_id, arrived_at, envelope["persona"])
            if key:
                update_invocation_status(message_id, arrived_at, "in_progress", transcript_key=key)
            link = aidlc_link or published_result(persona, meta, envelope, session["instance"])
            if result.returncode == 0 and flow_delivery is not None:
                output = result.stdout.decode() if isinstance(result.stdout, bytes) else result.stdout or ""
                summary = gitlab_flow_delivery.finish(envelope, flow_delivery, output=output, link=link, run=run_cmd, cwd=WORK_DIR)
                status, rc = "complete", 0
            elif result.returncode == 0 and link:
                status, summary, rc = "complete", f"{persona} completed. Result: {link}", 0
            else:
                summary = "GitLab persona stopped before a verified result; see transcript and issue update."
                if flow_delivery is not None and run_report.enabled():
                    from lib.codex_failure import failure_details
                    failure = failure_details(result, aborted=_resolve_abort_outcome(message_id, registered) is not None)
                    run_report.spool_undelivered_failure(failure=failure)
                    run_report.terminal("failed", failure=failure)
    except run_report.SupersededDelivery:
        _delete_message(queue_url, region, receipt_handle)
        replayed = True
        return 0
    except run_report.RunReportError as error:
        run_report.report_block(error.code)
        defer_delivery = True
    except Exception as error:
        # Keep HTTP/provider bodies and credential values out of worker logs.
        from lib.run_identity import RunIdentityError
        from lib.status_gateway_client import StatusGatewayError
        detail = str(error) if isinstance(error, (RuntimeError, RunIdentityError, StatusGatewayError)) or (persona == "aidlc" and isinstance(error, ValueError)) else type(error).__name__
        logger.error("GitLab developer failed: %s", detail)
        summary = f"GitLab developer failed: {detail}"
        if flow_delivery is not None and run_report.enabled():
            # An unknown publication or binding outcome must be reconciled from
            # its durable report, without launching another model on redelivery.
            run_report.report_block("gitlab_delivery_reconciliation_required")
            defer_delivery = True
    finally:
        if proxy is not None:
            _stop_sigv4_proxy(proxy)
        _teardown_agent_control(message_id, arrived_at, registered)
        heartbeat.stop()
        if replayed:
            identity.close()
        for name, previous in host_environment.items():
            if previous is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = previous
    if defer_delivery:
        identity.close()
        return AGENT_EXIT_RETRYABLE
    aborted = _resolve_abort_outcome(message_id, registered)
    if aborted is not None:
        status, summary, rc = "aborted", "GitLab developer aborted by its operator", 0
    recorded = update_invocation_status(message_id, arrived_at, status, summary=summary)
    if recorded:
        _delete_message(queue_url, region, receipt_handle)
    identity.close()
    return rc if recorded else 1


def _handle_gitlab_mention(
    envelope: dict,
    queue_url: str,
    region: str,
    receipt_handle: str,
) -> int:
    """Handle a GitLab-originated mention: ack comment + branch create + delete msg.

    Returns 0 on success, 1 on failure. Failures still delete the SQS message
    to prevent FIFO head-of-line blocking (same contract as the poison guard).
    """
    payload = envelope.get("payload", {})
    source = payload.get("source", {})
    project_id = source.get("project_id")
    issue_iid = source.get("issue_iid")
    # Security boundary: the webhook body and SQS envelope are untrusted. In
    # particular, project.web_url must never select the destination of a request
    # carrying the platform GitLab API token. GITLAB_URL is injected from the
    # deployment-owned /adp/<env>/gitlab/url SSM parameter.
    gitlab_url = os.environ.get("GITLAB_URL", "").strip()
    persona = envelope.get("persona", "developer")
    correlation = envelope.get("correlation", {})
    correlation_id = correlation.get("correlation_id", "")

    if not project_id or not issue_iid:
        logger.error(
            "GitLab path: missing required fields (project_id=%s, issue_iid=%s)",
            project_id,
            issue_iid,
        )
        _delete_message(queue_url, region, receipt_handle)
        return 1

    if not gitlab_url:
        logger.error("GitLab path: trusted GITLAB_URL is not configured")
        _delete_message(queue_url, region, receipt_handle)
        return 1

    # Resolve GitLab API token from Secrets Manager.
    # Single-tenant spike: token secret is adp/<env>/gitlab-api-token.
    # Phase 1 (#3329) will resolve per-tenant tokens.
    env_name = os.environ.get("ENVIRONMENT", os.environ.get("ENV", "dev"))
    secret_name = f"adp/{env_name}/gitlab-api-token"
    try:
        sm = boto3.client("secretsmanager", region_name=region)
        resp = sm.get_secret_value(SecretId=secret_name)
        api_token = resp["SecretString"]
    except Exception as exc:
        logger.error("GitLab path: failed to read API token from %s: %s", secret_name, exc)
        _delete_message(queue_url, region, receipt_handle)
        return 1

    # Strip trailing slash from URL for clean concatenation
    base_url = gitlab_url.rstrip("/")
    headers = {"PRIVATE-TOKEN": api_token, "Content-Type": "application/json"}

    # 1. Post acknowledge comment on the source issue
    ack_body = (
        f"🤖 **Agent `{persona}` acknowledged** this mention.\n\n"
        f"Correlation: `{correlation_id}`\n\n"
        f"_Processing — Tier A acknowledge only (Phase 0 spike)._"
    )
    notes_url = f"{base_url}/api/v4/projects/{project_id}/issues/{issue_iid}/notes"
    note_payload = json.dumps({"body": ack_body}).encode("utf-8")

    ack_failed = False
    try:
        req = urllib.request.Request(notes_url, data=note_payload, headers=headers, method="POST")
        with open_authenticated(req, timeout=15) as resp:
            logger.info(
                "GitLab ack comment posted: project=%s issue=%s status=%s",
                project_id,
                issue_iid,
                resp.status,
            )
    except Exception as exc:
        logger.error("GitLab path: failed to post ack comment: %s", exc)
        ack_failed = True

    # 2. Resolve default branch from project metadata
    default_branch = "main"  # fallback
    project_url = f"{base_url}/api/v4/projects/{project_id}"
    try:
        req = urllib.request.Request(project_url, headers=headers, method="GET")
        with open_authenticated(req, timeout=15) as resp:
            project_data = json.loads(resp.read().decode("utf-8"))
            default_branch = project_data.get("default_branch", "main") or "main"
            logger.info(
                "GitLab default branch resolved: project=%s branch=%s",
                project_id,
                default_branch,
            )
    except Exception as exc:
        logger.warning(
            "GitLab path: failed to resolve default branch, falling back to 'main': %s", exc
        )

    # 3. Create branch agent/issue-<iid> from default branch (idempotent)
    branch_name = f"agent/issue-{issue_iid}"
    branches_url = f"{base_url}/api/v4/projects/{project_id}/repository/branches"
    branch_payload = json.dumps({"branch": branch_name, "ref": default_branch}).encode("utf-8")

    try:
        req = urllib.request.Request(
            branches_url, data=branch_payload, headers=headers, method="POST"
        )
        with open_authenticated(req, timeout=15) as resp:
            logger.info("GitLab branch created: %s (status=%s)", branch_name, resp.status)
    except urllib.error.HTTPError as exc:
        if exc.code == 400:
            # Disambiguate: "already exists" is tolerable; other 400s are real errors
            error_body = ""
            try:
                error_body = exc.read().decode("utf-8", errors="replace")
            except Exception:
                pass
            if "already exists" in error_body.lower():
                logger.info("GitLab branch already exists: %s (400 tolerated)", branch_name)
            else:
                logger.error(
                    "GitLab path: branch create 400 — not 'already exists': %s body=%s",
                    branch_name,
                    error_body,
                )
                ack_failed = True
        else:
            logger.error("GitLab path: failed to create branch: %s (status=%s)", exc, exc.code)
    except Exception as exc:
        logger.error("GitLab path: failed to create branch: %s", exc)

    # 4. Delete the SQS message — always, to prevent FIFO jam
    try:
        _delete_message(queue_url, region, receipt_handle)
        logger.info("GitLab message deleted successfully")
    except Exception as exc:
        logger.error("GitLab path: failed to delete SQS message: %s", exc)
        return 1

    # Return 1 if the ack comment failed (the primary deliverable of Tier A);
    # the message is still deleted above to prevent FIFO jam.
    return 1 if ack_failed else 0


def _refuse_codex_pr_bootstrap(message_id, arrived_at, bootstrap_log, acknowledge):
    from lib.codex_pr_context import record_context_refusal

    failure = "PR review context verification failed before review execution."
    bootstrap_log.step_error(4, "pr_review_context", RuntimeError(failure))
    try:
        if authority_enabled():
            from lib.status_gateway_client import record_status

            record_context_refusal(record_status, acknowledge)
        else:
            _fail_bootstrap_status(message_id, arrived_at, failure)
    except Exception:
        # A lost/refused status or acknowledgement remains unresolved. No
        # terminal claim or delivery removal without the authenticated receipt.
        bootstrap_log.close()
        return AGENT_EXIT_RETRYABLE
    bootstrap_log.close()
    return 1


def _fail_bootstrap_status(message_id: str, arrived_at: str, error_message: str) -> None:
    """Mark the webhook-events row failed with a concrete reason. Issue #4030.

    Bootstrap failures used to write no status at all — the first status write
    was the ``in_progress`` transition at the END of bootstrap. So a pod that
    died fetching credentials or cloning left its row at ``webhook_received``,
    which Agent Activity excludes from its default view. The run was not shown
    as failed; it was not shown at all. Operators saw their `@agent-...` comment
    vanish into silence and had to trace Lambda → SQS → KEDA → pod logs by hand.

    Fail-soft by construction: ``update_status`` never raises, and we swallow
    anything it somehow lets through. Reporting a failure must never mask the
    original one, whose traceback is the thing worth propagating.
    """
    if not message_id or not arrived_at:
        # Pre-parse could not recover the row key (PK/SK) — nothing to update.
        logger.warning(
            "Cannot record bootstrap failure status (message_id=%r arrived_at=%r): %s",
            message_id,
            arrived_at,
            error_message,
        )
        return
    try:
        update_invocation_status(
            message_id,
            arrived_at,
            "failed",
            summary=error_message,
            error_message=error_message,
        )
    except Exception as exc:  # noqa: BLE001  # pragma: no cover - defensive
        # Intentionally blind: the caller is mid-failure and about to re-raise.
        # Any exception escaping here would replace a real, diagnosable bootstrap
        # traceback with a bookkeeping error.
        logger.warning("Failed to record bootstrap failure status (non-fatal): %s", exc)


def _load_door_api_key(region: str) -> None:
    """Retire broad transport credentials for every worker, including legacy runs."""
    for key in ("DOOR_API_KEY", "VAULT_INTERNAL_API_KEY", "BG_INTERNAL_API_KEY",
                "GATEWAY_INTERNAL_API_KEY", "ADP_DOOR_API_KEY_SECRET"):
        os.environ.pop(key, None)


def _describe_vault_fetch_failure(exc: Exception, secret_path: str) -> str:
    """Turn a vault_fetch exception into an operator-actionable reason. #4030.

    Discriminates on the botocore error *code*, not the exception class:
    ``VaultClient.get_secret`` does not wrap anything, so every failure arrives
    as a generic ``ClientError``. Catching them all as "secret missing" would
    send an operator to create a secret that already exists when the real
    problem is an IAM denial.
    """
    code = ""
    response = getattr(exc, "response", None)
    if isinstance(response, dict):
        code = (response.get("Error") or {}).get("Code", "")

    if code == "ResourceNotFoundException":
        return (
            f"tenant secret missing: {secret_path} — the tenant's GitHub App "
            f"credentials were never provisioned. Repair: aws secretsmanager "
            f"create-secret --name {secret_path} --secret-string "
            f'\'{{"app_id":"<id>","private_key":"<pem>"}}\''
        )
    if code in ("AccessDeniedException", "AccessDenied"):
        return (
            f"access denied reading tenant secret {secret_path} — the secret may "
            f"exist but the worker role cannot read it (check the ScaledJob role's "
            f"secretsmanager:GetSecretValue grant and the secret's KMS key policy)"
        )
    if code == "DecryptionFailure":
        return (
            f"cannot decrypt tenant secret {secret_path} — the worker role lacks "
            f"kms:Decrypt on the secret's KMS key"
        )
    detail = f"{code}: {exc}" if code else str(exc)
    return f"failed to read tenant secret {secret_path} — {detail}"


def _checkout_existing_work_branch(branch: str) -> None:
    """Extend a remote branch even when clone --depth only mapped main.

    A bare `fetch origin branch` otherwise updates FETCH_HEAD alone: checkout
    fails, and finalization later cannot push the missing local branch. Register
    the mapping before fetching so checkout also establishes a usable upstream.
    Never reset an existing local branch or discard its changes.
    """
    run_cmd(["git", "remote", "set-branches", "--add", "origin", branch], cwd=WORK_DIR)
    run_cmd(["git", "fetch", "origin", branch], cwd=WORK_DIR)
    run_cmd(["git", "checkout", branch], cwd=WORK_DIR)


def _export_authoring_assignment(envelope: dict) -> None:
    """Export this run's plan-amendment assignment and brief, or clear any stale one.

    Issue #4529. When the engine commissions a run to amend a plan (a verified human
    commented `replan:`), `authoring_dispatch._build_envelope` writes an `orchestration`
    block naming the flow and the request. Two things are exported from it:

    * **The assignment** — `flow_id` and `request_id`. These are the *authorization* for
      the amendment route, not parameters to it: the server refuses unless the presented
      `X-Agent-RunId` equals the `author_run_id` it bound to that request. The finish
      path reads them via `engine_registration.authoring_assignment`.
    * **The brief** — the human's request text, the base plan revision, and the path to
      write the authored amendment to. The assignment says *which* job this is; the brief
      says what the job *is*. Review of this story's first cut found the consequence of
      omitting it: the artifact path had a consumer and no producer, so a correctly
      summoned and correctly authorized author received two opaque identifiers and would
      have followed its ordinary planning instructions — opening a flow nobody asked for,
      stopping at a gate, filing nothing — while the request stayed recorded and owed.

    Everything comes from the dispatch envelope and nowhere else. Taking any of it from
    somewhere the model can reach (the issue body, a tool result, the repository) would
    hand the agent the ability to name its own assignment.

    Both-or-neither on the id pair, and absent for every other kind of run: a webhook
    trigger, a code-story dispatch and a new-flow authoring run carry no `request_id`,
    and their behaviour stays byte-identical to before this story.

    **The no-assignment branch DELETES rather than leaving alone.** "Was it in the
    environment already?" is not a question this process can answer safely — a value
    planted by an earlier step, a pod spec or a reused process would otherwise be
    inherited by a run that was never bound to it, and the registration client reads
    exactly these names with no envelope of its own to cross-check against. Deleting
    makes the envelope the only source in both directions. The brief is cleared on the
    same branch for a sharper reason: a stale *id* is checked by the server and refused,
    but a stale *instruction* ("amend this plan, here is what the human asked, write it
    here") is simply followed, by a run nobody asked to amend anything.

    Extracted from `main()` rather than inlined so the shape guards below are reachable
    by a direct test. `main()` crashes earlier on a truthy non-dict `payload` (a
    pre-existing defect on `origin/main` at its GitLab provider detection), so a
    whole-run probe cannot prove this function tolerates one.
    """
    os.environ.pop(AMENDMENT_BASE_PATH_ENV, None)
    orchestration_ctx = envelope.get("orchestration") or {}
    amend_flow_id = amend_request_id = ""
    if isinstance(orchestration_ctx, dict):
        amend_flow_id = str(orchestration_ctx.get("flow_id") or "").strip()
        amend_request_id = str(orchestration_ctx.get("request_id") or "").strip()

    if not (amend_flow_id and amend_request_id):
        # A node dispatch also has an `orchestration` block, with `node_id`/`attempt` and
        # no `request_id` — hence the pair test rather than a `flow_id` test, which would
        # export a flow for runs commissioned to amend nothing.
        for stale in (
            FLOW_ID_ENV,
            AMENDMENT_REQUEST_ENV,
            AMENDMENT_REQUEST_TEXT_ENV,
            AMENDMENT_BASE_VERSION_ENV,
            AMENDMENT_BASE_HASH_ENV,
            AMENDMENT_OUTPUT_PATH_ENV,
        ):
            os.environ.pop(stale, None)
        return

    os.environ[FLOW_ID_ENV] = amend_flow_id
    os.environ[AMENDMENT_REQUEST_ENV] = amend_request_id

    # `payload.replan_request` is the human's words as the server stored them, already
    # capped at `github_commands.REPLAN_TEXT_MAX_LEN` (2000) by the command parser. Not
    # re-capped here: one cap applied twice with different limits is how the two halves
    # of a contract drift apart.
    #
    # Each brief field is exported only when non-empty, so a field the server omitted is
    # absent rather than present-and-blank. The instructions branch on the output path's
    # presence, and a blank value would read as "write to nowhere". An empty `replan:` is
    # a legitimate request — the human asked for a re-plan without saying what to change
    # — and its absent text means the author works from the plan alone.
    payload = envelope.get("payload") or {}
    request_text = ""
    if isinstance(payload, dict):
        request_text = str(payload.get("replan_request") or "").strip()
    for env_name, raw in (
        (AMENDMENT_REQUEST_TEXT_ENV, request_text),
        # The base revision comes from the same server-written block as the ids: the
        # author amends what the human was looking at, not whatever a fresh read would
        # return now.
        (AMENDMENT_BASE_VERSION_ENV, orchestration_ctx.get("base_plan_version")),
        (AMENDMENT_BASE_HASH_ENV, orchestration_ctx.get("base_plan_hash")),
    ):
        value = str(raw).strip() if raw is not None else ""
        if value:
            os.environ[env_name] = value
        else:
            os.environ.pop(env_name, None)

    # Composed with the same helper `register_amendment_proposal` loads from, so the
    # instruction the author follows and the file the client opens cannot diverge.
    os.environ[AMENDMENT_OUTPUT_PATH_ENV] = str(amendment_artifact_path(WORK_DIR, amend_request_id))
    logger.info(
        "Authoring assignment: flow=%s request=%s base_version=%s",
        amend_flow_id,
        amend_request_id,
        os.environ.get(AMENDMENT_BASE_VERSION_ENV, "(absent)"),
    )


def _work_branch_is_disposable(branch: str) -> bool:
    """Prove that cleanup would discard only empty commits or review transcripts.

    Inspect every unmerged commit, not just the final diff: code subsequently
    reverted is still committed work. Incomplete history and read failures must
    preserve the branch. This deliberately does not use the PR-suppression
    helper below, whose shallow, net-diff test is insufficient for deletion.
    """
    try:
        if run_cmd(["git", "status", "--porcelain"], cwd=WORK_DIR).stdout.strip():
            return False
        head = run_cmd(["git", "rev-parse", "HEAD"], cwd=WORK_DIR).stdout.strip()
        remote = run_cmd(
            ["git", "rev-parse", f"refs/remotes/origin/{branch}"], cwd=WORK_DIR
        ).stdout.strip()
        if head != remote:
            return False  # Never reset an unpublished local checkpoint.
        fetch = ["git", "fetch"]
        if (
            run_cmd(["git", "rev-parse", "--is-shallow-repository"], cwd=WORK_DIR).stdout.strip()
            == "true"
        ):
            fetch.append("--unshallow")
        run_cmd([*fetch, "origin", "refs/heads/main:refs/remotes/origin/main"], cwd=WORK_DIR)
        if (
            run_cmd(["git", "rev-parse", "--is-shallow-repository"], cwd=WORK_DIR).stdout.strip()
            != "false"
        ):
            return False
        revision_range = f"origin/main..{head}"
        # Merges can carry conflict resolutions not represented by log's default
        # per-commit diff. Preserve them rather than guessing about disposability.
        if run_cmd(
            ["git", "rev-list", "--min-parents=2", revision_range], cwd=WORK_DIR
        ).stdout.strip():
            return False
        changed = run_cmd(
            ["git", "log", "--format=", "--name-only", "-z", revision_range], cwd=WORK_DIR
        ).stdout
        files = [path for path in changed.split("\0") if path]
        return all(path.startswith("data/code-review/") for path in files)
    except (subprocess.CalledProcessError, OSError):
        logger.warning("Could not prove branch %s disposable; preserving it", branch)
        return False


def _reuse_work_branch(branch: str, *, allow_cleanup: bool, persona: str, issue: int) -> None:
    """Adopt the existing head, or replace disposable work behind a recovery ref.

    A leased replacement avoids the delete/recreate gap and rejects any writer
    racing bootstrap. No empty WIP commit is added to an adopted head (#5381).
    """
    _checkout_existing_work_branch(branch)
    if not allow_cleanup or not _work_branch_is_disposable(branch):
        logger.info("Preserving existing work branch %s without a WIP push", branch)
        return
    old_sha = run_cmd(["git", "rev-parse", "HEAD"], cwd=WORK_DIR).stdout.strip()
    recovery_ref = f"refs/heads/recovery/{branch.replace('/', '-')}-{old_sha}"
    run_cmd(["git", "push", "origin", f"{old_sha}:{recovery_ref}"], cwd=WORK_DIR)
    saved = (
        run_cmd(["git", "ls-remote", "--exit-code", "--refs", "origin", recovery_ref], cwd=WORK_DIR)
        .stdout.strip()
        .split()
    )
    if saved != [old_sha, recovery_ref]:
        raise RuntimeError(f"Recovery ref for {branch} did not verify; refusing cleanup")
    run_cmd(["git", "reset", "--hard", "origin/main"], cwd=WORK_DIR)
    run_cmd(
        ["git", "commit", "--allow-empty", "-m", f"WIP: agent/{persona} starting #{issue}"],
        cwd=WORK_DIR,
    )
    run_cmd(
        [
            "git",
            "push",
            f"--force-with-lease=refs/heads/{branch}:{old_sha}",
            "origin",
            f"HEAD:refs/heads/{branch}",
        ],
        cwd=WORK_DIR,
    )
    logger.info("Reset disposable branch %s; prior work retained at %s", branch, recovery_ref)


def main() -> int:
    if task_queue_enabled():
        # Lease starts at task assignment, before clone/bootstrap/model startup.
        # Always stop it on early refusal as well as normal harness termination.
        heartbeat = VisibilityHeartbeat(
            "",
            os.environ.get("AWS_REGION", "us-east-1"),
            "",
            interval=TASK_HEARTBEAT_INTERVAL,
        )
        try:
            return _main(task_heartbeat=heartbeat)
        finally:
            heartbeat.stop()
    return _main()


def _main(*, task_heartbeat: VisibilityHeartbeat | None = None) -> int:
    queue_url = os.environ.get("QUEUE_URL")
    if not queue_url and task_heartbeat is None:
        logger.error("QUEUE_URL env var is not set")
        return 1
    region = os.environ.get("AWS_REGION", "us-east-1")

    raw_message, receipt_handle = _receive_one_message(queue_url, region)
    if raw_message is None:
        # KEDA spawned us speculatively but the queue drained before we could
        # receive. Exit clean (not an error — KEDA will handle scaling).
        logger.info("No message available after long-poll; exiting cleanly")
        return 0

    if task_heartbeat is not None:
        task_heartbeat.start()

    # --- Bootstrap Logger: initialized after first parse to get correlation_id ---
    # We do a lightweight pre-parse to extract correlation_id before the full
    # parse_envelope call, so the logger can key the stream by correlation_id.
    _pre = {}
    try:
        _pre = json.loads(raw_message) if isinstance(raw_message, str) else {}
    except (json.JSONDecodeError, TypeError):
        pass
    _corr_pre = (_pre.get("correlation") or {}).get("correlation_id", "")
    _msg_id_pre = _pre.get("message_id", "")
    # Issue #4030: the webhook-events row key (PK=message_id, SK=arrived_at) has
    # to come from the pre-parse too — a parse_envelope failure needs to mark the
    # row failed, and by definition cannot read the parsed envelope to do it.
    _arrived_at_pre = _pre.get("arrived_at", "")
    _env_name = os.environ.get("ENVIRONMENT", os.environ.get("ENV", "dev"))

    bootstrap_log = BootstrapLogger(
        environment=_env_name,
        correlation_id=_corr_pre,
        region=region,
        message_id=_msg_id_pre,
    )

    # Task API assignments share the protected queue but not the GitHub host
    # lifecycle. The gateway authenticated and bound this pod before returning
    # the body; branch here before parse_envelope, installation guards, token
    # minting, checkout, persona staging, or legacy finalization.
    from lib.task_dispatch import (
        TaskDispatchError,
        is_task_envelope,
        parse_task_envelope,
        reject_task_persona_on_legacy_path,
    )

    if is_task_envelope(_pre):
        bootstrap_log.step_start(1, "parse_task_envelope", message_id=_msg_id_pre)
        try:
            if not task_queue_enabled() or task_heartbeat is None:
                raise TaskDispatchError("task assignment requires authenticated acquisition")
            assignment = parse_task_envelope(_pre)
        except TaskDispatchError as exc:
            bootstrap_log.step_error(1, "parse_task_envelope", exc)
            bootstrap_log.close()
            logger.error("Task assignment refused: %s", exc)
            return AGENT_EXIT_RETRYABLE
        bootstrap_log.step_success(
            1,
            "parse_task_envelope",
            message_id=assignment.message_id,
            persona=assignment.persona,
        )
        bootstrap_log.close()
        from lib.task_flow import run_task_assignment

        return run_task_assignment(
            assignment,
            _pre,
            heartbeat=task_heartbeat,
            acknowledge=lambda: _delete_message(queue_url, region, receipt_handle),
        )

    # A task persona without the discriminator is malformed task work, not a
    # legacy persona. Refuse before parse_envelope can reach GitHub setup.
    try:
        reject_task_persona_on_legacy_path(_pre)
    except TaskDispatchError as exc:
        bootstrap_log.step_error(1, "parse_task_envelope", exc)
        bootstrap_log.close()
        logger.error("Task assignment refused: %s", exc)
        return AGENT_EXIT_RETRYABLE

    # Step 1: Parse envelope
    bootstrap_log.step_start(1, "parse_envelope", message_id=_msg_id_pre)
    try:
        envelope = parse_envelope(raw_message)
    except Exception as exc:
        bootstrap_log.step_error(1, "parse_envelope", exc)
        _fail_bootstrap_status(_msg_id_pre, _arrived_at_pre, f"malformed SQS envelope: {exc}")
        bootstrap_log.close()
        raise
    tenant_id = envelope["tenant_id"]
    persona = envelope["persona"]
    orchestration = envelope.get("orchestration")
    orchestration = orchestration if isinstance(orchestration, dict) else {}
    operations_story = engine_operations_story(envelope)
    if orchestration.get("executor_role") == "operate" and not operations_story:
        raise RuntimeError("Operations executor is unavailable")
    if operations_story and not _protected_worker():
        raise RuntimeError("Operations story requires protected worker identity")
    runtime = persona_runtime(persona)
    is_codex_review = persona == "agent-codex-reviewer"
    is_shared_codex = persona in SHARED_CODEX_PERSONAS
    is_codex_pr_review = is_codex_review and isinstance(
        (envelope.get("payload") or {}).get("pull_request"), dict
    )
    source = envelope["source_ref"]
    repo = source["repo"]
    issue = source["issue"]
    message_id = envelope.get("message_id", "")
    arrived_at = envelope.get("arrived_at", "")
    actor = envelope.get("actor", {})

    # GitLab flow assignments have an immutable project identity, not a
    # GitHub installation. Route them before reading GitHub-only fields.
    provider = envelope_provider(envelope)
    if provider == "gitlab":
        logger.info(
            "GitLab provider detected (message_id=%s, repo=%s, issue=%s). "
            "Routing to GitLab worker path.",
            message_id,
            repo,
            issue,
        )
        bootstrap_log.step_success(
            1, "parse_envelope", tenant_id=tenant_id, persona=persona, repo=repo, issue=issue
        )
        bootstrap_log.close()
        if envelope.get("product_id"):
            return _run_gitlab_developer(envelope, queue_url, region, receipt_handle, task_heartbeat)
        return _handle_gitlab_mention(envelope, queue_url, region, receipt_handle)

    installation_id = source["installation_id"]

    # Issue #2336: Defense-in-depth — if installation_id is 0/None/"0", the
    # token-mint will 404 deterministically. Delete the poison message to
    # prevent FIFO head-of-line blocking and exit cleanly. Only applies to
    # GitHub-path messages (GitLab is routed above).
    # A protected control evaluation has no GitHub installation. This marker
    # only defers the GitHub guard: bootstrap and evaluation_request below must
    # still authenticate the dispatch and verify its projected fixture identity
    # before any experiment runs or any repository credential is requested.
    control_evaluation_requested = authority_enabled() and isinstance(
        (envelope.get("payload") or {}).get("control_evaluation"), dict
    )
    if installation_id in (0, None, "0") and not control_evaluation_requested:
        logger.error(
            "FATAL: installation_id=%r is invalid (message_id=%s, repo=%s, issue=%s). "
            "Deleting poison message to prevent FIFO jam.",
            installation_id,
            message_id,
            repo,
            issue,
        )
        bootstrap_log.step_error(
            1, "parse_envelope", RuntimeError(f"invalid installation_id={installation_id}")
        )
        _fail_bootstrap_status(
            message_id,
            arrived_at,
            f"invalid installation_id={installation_id!r} in envelope — the GitHub App "
            "installation could not be resolved when the webhook was dispatched, so no "
            "token can be minted for this run",
        )
        bootstrap_log.close()
        try:
            _delete_message(queue_url, region, receipt_handle)
            logger.info("Poison message deleted (installation_id=0 guard)")
        except Exception as exc:
            logger.error("Failed to delete poison message: %s", exc)
        return 1

    # A redelivery with a durable candidate retries reporting only. Do this
    # before repository setup or the agent runtime can repeat delivered work.
    try:
        run_report.configure(envelope)
        if run_report.enabled() and resume_pr_handoff():
            receipt = run_report.request().get("terminal_receipt") or {}
            if receipt.get("outcome") not in {"complete", "failed"}:
                raise run_report.RunReportError("terminal_report_unacknowledged")
            update_invocation_status(message_id, arrived_at, receipt["outcome"], summary="Engine delivery report recovered")
            _delete_message(queue_url, region, receipt_handle)
            bootstrap_log.close()
            return 0
    except run_report.SupersededDelivery:
        # A recovered successor uses the same FIFO group. Keeping the retired
        # message here prevents that successor from ever reaching a worker.
        # Preserve the prior status, reports and spool; acknowledgement is not
        # successful story delivery and must not manufacture a terminal receipt.
        logger.info("Acknowledging server-retired engine delivery %s", message_id)
        bootstrap_log.close()
        _delete_message(queue_url, region, receipt_handle)
        return 0
    except run_report.RunReportError as exc:
        logger.warning("Engine report recovery deferred: %s", exc.code)
        run_report.report_block(exc.code)
        bootstrap_log.close()
        return AGENT_EXIT_RETRYABLE

    # AIDLC can merge an intermediate gate and continue on the same branch, and
    # a Codex issue review has no branch/PR terminal state. Legacy workers
    # therefore deduplicate these paths by exact delivery, not by branch.
    # Do this before credentials, repository work or any in_progress write that
    # could overwrite an older worker's completed status. Protected dispatch
    # already binds/retires attempts and must not fall back to direct table I/O.
    use_completion_receipt = (
        persona in PERSONAS_EXTENDING_BRANCH or (is_codex_review and not is_codex_pr_review)
    ) and not authority_enabled() and not run_report.enabled()
    if use_completion_receipt:
        try:
            already_completed = is_delivery_completed(envelope)
        except InvocationCompletionError as exc:
            logger.error("Delivery deferred: %s", exc)
            bootstrap_log.close()
            return AGENT_EXIT_RETRYABLE
        if already_completed:
            logger.info("Delivery %s was already completed; acknowledging redelivery", message_id)
            bootstrap_log.close()
            # Keep the existing outcome intact: a redelivery is not a new
            # invocation and must not overwrite complete with skipped.
            try:
                _delete_message(queue_url, region, receipt_handle)
            except Exception:
                logger.warning(
                    "Could not acknowledge completed AIDLC delivery; leaving it for retry"
                )
                return AGENT_EXIT_RETRYABLE
            return 0

    # Bind this pod to its protected invocation before any repository code,
    # hooks, SDK tools or repository-selected dependencies can execute (#5028).
    from lib.run_identity import bootstrap_run_identity

    run_identity = bootstrap_run_identity(envelope)

    # The operator's live SDK fixture uses the same acquired dispatch and
    # authenticated bootstrap, but needs no repository/GitHub credential. The
    # projected fixture nonce and protected envelope must agree before entering
    # this bounded handoff. Ordinary dispatches do not select this path.
    from lib.control_evaluation import evaluation_request, run_evaluation

    evaluation = evaluation_request(
        envelope, authenticated=run_identity is not None, env=dict(os.environ)
    )
    if evaluation is not None:
        bootstrap_log.step_success(1, "control_evaluation_authenticated")
        bootstrap_log.close()
        # Issue #5891 (LF-01): register the SAME production control channel an
        # ordinary run registers, before the evaluation's SDK process starts.
        # Before this, the fixture branch returned above `_setup_agent_control`
        # (line ~2816 in the ordinary path) entirely — no token was minted, no
        # listener address was written to the invocation row, so the gateway's
        # dashboard had nothing to reach. `control_env` carries the ADP_CONTROL_*
        # values `run_evaluation` places into the evaluation subprocess's own
        # environment; `os.environ` is left untouched, exactly as the ordinary
        # path leaves it for its own agent subprocess (#3960's separation between
        # this process's env and the child's).
        control_env: dict = {}
        registered_mode = evaluation.get("mode", "sdk") != "sdk"
        control_registered = (
            _setup_agent_control(control_env, message_id, arrived_at) if registered_mode else False
        )
        try:
            rc = run_evaluation(evaluation, envelope, start_proxy=_start_sigv4_proxy,
                                stop_proxy=_stop_sigv4_proxy, control_env=control_env)
        except Exception:
            logger.exception("Authenticated control evaluation failed")
            rc = 1
        finally:
            # Symmetric with the ordinary path: the credential must not outlive
            # the process it was minted for, whether the run succeeded or raised.
            _teardown_agent_control(message_id, arrived_at, control_registered)
        if task_heartbeat is not None:
            task_heartbeat.stop()
        abort_outcome = _resolve_abort_outcome(message_id, control_registered)
        if abort_outcome is not None:
            summary = "Run-bound live control evaluation aborted by an operator"
            persisted = _persist_abort_terminal_status(message_id, arrived_at, summary)
            return _finalize_abort_acknowledgement(
                queue_url=queue_url, region=region, receipt_handle=receipt_handle,
                exit_code=0, terminal_persisted=persisted, message_id=message_id,
                arrived_at=arrived_at, summary=summary,
            )
        recorded = update_invocation_status(
            message_id, arrived_at, "complete" if rc == 0 else "failed",
            summary="Run-bound live control evaluation finished",
        )
        if recorded:
            _delete_message(queue_url, region, receipt_handle)
        return rc if recorded else 1

    # Read correlation context from SQS envelope.
    # ENVELOPE CONTRACT: handler.py publishes correlation fields NESTED under
    # envelope["correlation"] (see handler.py:711-718). Do NOT read them top-level.
    corr_ctx = envelope.get("correlation", {}) or {}
    correlation_id = corr_ctx.get("correlation_id", "")
    root_human_id = corr_ctx.get("root_human_id", "")
    is_human_rooted = corr_ctx.get("is_human_rooted", False)

    # Expose correlation context as env vars for the Node agent runtime
    if correlation_id:
        os.environ["ADP_CORRELATION_ID"] = correlation_id
    if root_human_id:
        os.environ["ADP_ROOT_HUMAN_ID"] = root_human_id
    os.environ["ADP_IS_HUMAN_ROOTED"] = "true" if is_human_rooted else "false"

    # Issue #1460: Export the run's own message_id so outbound correlation writes
    # can record which run produced the action (parent edge for lineage).
    if message_id:
        os.environ["ADP_MESSAGE_ID"] = message_id

    # Issue #1696: Export chain depth so outbound markers carry it for cross-agent
    # lineage inheritance. Missing → treat as 0 (chain root / unknown depth).
    chain_depth = corr_ctx.get("chain_depth")
    if chain_depth is not None:
        os.environ["ADP_CHAIN_DEPTH"] = str(chain_depth)
    else:
        os.environ["ADP_CHAIN_DEPTH"] = "0"

    # Issue #1289: Expose personal-context identity for the Node agent runtime.
    # These env vars are read by the worker harness to set X-Owner-Sub and
    # X-Tenant-Id on Context MCP requests. Set from trusted dispatch metadata
    # only — never from agent/LLM input.
    cognito_sub = envelope.get("cognito_sub", "")
    if cognito_sub:
        os.environ["ADP_OWNER_SUB"] = cognito_sub
    # tenant_id is already extracted above; expose it under the personal-context
    # name so the harness doesn't need to know about TENANT_ID vs ADP_TENANT_ID.
    os.environ["ADP_TENANT_ID"] = tenant_id

    # Issue #5301: the engine marks a code-story dispatch as requiring its delivering
    # pull request to be registered. Read from the trusted dispatch envelope only, and
    # deliberately not defaulted on: a run that was never asked to bind (a webhook
    # trigger, or a legacy dispatch) must keep its existing behaviour exactly.
    if envelope.get("pr_binding_required") is True:
        os.environ[PR_BINDING_REQUIRED_ENV] = "true"

    # Issue #4529: export this run's authoring assignment and brief. See the helper.
    _export_authoring_assignment(envelope)
    try:
        base_path = materialize_authoring_input(envelope)
        if base_path is not None:
            os.environ[AMENDMENT_BASE_PATH_ENV] = base_path
    except AuthoringInputError as exc:
        bootstrap_log.step_error(1, "amendment_base_input", exc)
        _fail_bootstrap_status(message_id, arrived_at, str(exc))
        bootstrap_log.close()
        return 1

    # Issue #5144: the engine marks a dispatch whose delivery must produce a durable
    # continuation receipt before this run's exit counts for anything. Same shape and
    # same reasoning as the marker above: trusted dispatch envelope only, and never
    # defaulted on, so a webhook trigger or a legacy dispatch keeps its existing
    # behaviour exactly. The worker does not get to decide that it owes a handoff.
    if envelope.get("handoff_required") is True:
        os.environ[HANDOFF_REQUIRED_ENV] = "true"
        # The fences this dispatch was admitted under. The worker compares the
        # gateway's receipt against them so an acceptance for *some other* run — a
        # different cycle, a superseded ownership generation, another tenant's node —
        # cannot be reported as this run's handoff. Trusted dispatch envelope only,
        # exactly like the marker above; the worker never authors these, and the
        # gateway never reads authority back from them.
        expect = envelope.get("handoff_expect")
        if isinstance(expect, dict):
            os.environ[HANDOFF_EXPECT_ENV] = json.dumps(expect, sort_keys=True)

    review_delivery = prepare_review_delivery(envelope)
    from lib.review_cycle_input import prepare_cycle_input, checkout_cycle_input, prepare_review_history
    cycle_input = prepare_cycle_input(envelope)

    # Issue #1591: Expose GitHub login for knowledge-layer code-verb ACL.
    # Code verbs (search/understand/impact/browse) filter by X-GitHub-Login;
    # the Door's allowed_principals stores GitHub logins + team slugs.
    github_login = actor.get("github_login", "")
    if github_login:
        os.environ["ADP_GITHUB_LOGIN"] = github_login

    # Issue #4073 (finding #8): load the Door's shared secret so the Node runtime
    # can authenticate to context-mcp.
    #
    # The identity headers exported just above are exactly what an attacker would
    # forge, so the Door no longer trusts them on their own — every path except
    # /health requires this key. Without it the knowledge-layer MCP tools,
    # experience-save and recall-at-task-start all get 401.
    _load_door_api_key(region)

    repo_owner, repo_name = repo.split("/", 1)
    bootstrap_log.step_success(
        1,
        "parse_envelope",
        tenant_id=tenant_id,
        persona=persona,
        repo=repo,
        issue=issue,
    )
    logger.info(
        "Processing: tenant=%s persona=%s repo=%s issue=#%s correlation=%s",
        tenant_id,
        persona,
        repo,
        issue,
        correlation_id or "(none)",
    )

    # --- Issue #3385: PAT execution path (C1+C4) behind kill-switch ---
    # Gated on ADP_PAT_EXECUTION_ENABLED env var (default absent = dead code).
    # When enabled AND envelope token_source == "pat", resolve PAT from vault
    # and skip App token mint. Otherwise: existing App path, byte-identical.
    _pat_result = _resolve_execution_token(
        envelope=envelope,
        environ=dict(os.environ),
        bootstrap_log=bootstrap_log,
    )
    _token_mode = _pat_result.token_mode
    _pat_token = _pat_result.token
    _pat_github_login = _pat_result.github_login

    # Whether this run acquires and publishes everything through mediation. Decided
    # once, here, and consulted by every later step that would otherwise have used a
    # token — so the startup path cannot be half-mediated. PAT runs are excluded: an
    # explicitly accepted PAT is the user's own credential with its own accepted
    # scope, which #5223 leaves untouched.
    #
    # This is THE decision for the run. Every later site consults this variable; none
    # re-reads the raw flag. That mattered concretely: two sites downstream used to
    # re-read it, so a PAT run with the flag on globally had its token popped from the
    # agent env, `GIT_ASKPASS` unset, the on-disk token file DELETED and
    # `ADP_TOKEN_MODE` overwritten to "mediated" — the user's own credential
    # destroyed, while the agent was simultaneously told no credential exists. The
    # flag is a pod-level env var, so "globally on" is its normal deployed state and
    # that divergence was reachable in ordinary operation, not just in tests.
    if operations_story and _token_mode == "pat":
        raise RuntimeError("Operations story cannot use a personal GitHub credential")
    _mediated_run = (_mediated_github_enabled() or operations_story) and _token_mode != "pat" and _protected_worker()

    # Step 2: Fetch GitHub App credentials from vault (App path — skipped in PAT mode)
    if _mediated_run:
        # Issue #5223: mediated startup. This branch exists because the reverse —
        # minting first and withholding later — cannot work for the cohort mediation
        # is FOR. `runtime_policy.authorize_worker_credential` refuses
        # /internal/v1/github-installation-token for a develop assignment whose merge
        # gate is human-only, and refuses it for a grant shorter than the token's
        # one-hour floor. Both refusals are correct and must not be weakened. But
        # they land at step 2, before the clone and long before the agent env is
        # built, so the run used to die at bootstrap and the model never started —
        # the mediated publication path it would have used was never reached.
        #
        # So there is no token in this branch. Not "a token that is withheld later":
        # none is requested, none is minted, and nothing downstream may assume the
        # string is non-empty. `app_id` is a public identifier and is read from the
        # envelope's installation metadata for the local commit identity only; the
        # gateway signs published commits with its own App identity, so the value
        # here never determines what appears on a published commit.
        token = ""
        # The App id is a public identifier, not a credential, and nothing can be
        # minted from it without the private key. In the token paths it arrives as a
        # by-product of the mint; with no mint, it comes from the pod's own
        # environment, which is where the ScaledJob already publishes it.
        #
        # Empty is tolerated rather than fatal: its only use here is the local commit
        # identity's email, and published commits carry the gateway's App identity
        # regardless — so a missing value costs a cosmetic local address, not
        # correctness. Failing startup over it would be a worse outcome than the
        # generic address the materialization helper falls back to.
        app_id = os.environ.get("GH_APP_ID", "")
        private_key = ""
        token_expires_at = ""
        bootstrap_log.step_success(
            2,
            "mediated_no_token",
            installation_id=installation_id,
            repo=f"{repo_owner}/{repo_name}",
        )
        logger.info(
            "Mediated mode: no GitHub installation token is minted for this run; "
            "repository acquisition and publication go through the protected "
            "operation route"
        )
    elif _token_mode == "pat":
        # PAT resolved above; no vault fetch or token mint needed.
        # Set token variable for downstream use (clone, check-run, etc.)
        token = _pat_token
        app_id = ""
        private_key = ""
    elif _gh_token_broker_enabled():
        # Issue #4272: broker mode. Neither the vault read nor the mint happens
        # in this pod — the gateway holds the App private key and mints a token
        # scoped to this run's own org and repo. private_key stays empty so
        # nothing downstream can export or re-use it; the JS runtime re-mints
        # through the same gatekeeper (see token-refresh.ts broker mode).
        #
        # app_id comes back from the gatekeeper. It is a public identifier, not a
        # credential, and leaving it empty would break two things quietly: the bot
        # commit identity (step 6 builds `<app_id>+adp-agent[bot]@…`), and the
        # GH_APP_ID the JS TokenManager gates on — i.e. no refresh, 1-hour death.
        private_key = ""
        bootstrap_log.step_start(
            2,
            "broker_mint_token",
            installation_id=installation_id,
            repo=f"{repo_owner}/{repo_name}",
        )
        try:
            token, app_id, token_expires_at = _broker_installation_token(
                installation_id=installation_id,
                repo_owner=repo_owner,
                repo_name=repo_name,
            )
        except Exception as exc:
            # Loud failure, never silent drift onto a dying/absent token.
            bootstrap_log.step_error(2, "broker_mint_token", exc)
            _fail_bootstrap_status(
                message_id,
                arrived_at,
                f"the GitHub-token gatekeeper could not mint a token for "
                f"installation_id={installation_id} repo={repo_owner}/{repo_name} — the gateway "
                f"may be unreachable, or this run may not be bound to that installation. "
                f"No in-pod fallback exists by design ({ADP_GH_TOKEN_BROKER_ENV} is on): {exc}",
            )
            bootstrap_log.close()
            raise
        bootstrap_log.step_success(2, "broker_mint_token")
    else:
        _secret_rel_path = f"tenants/{tenant_id}/github-app"
        bootstrap_log.step_start(2, "vault_fetch", secret=_secret_rel_path)
        try:
            # Issue #4030: pass the pod's ENVIRONMENT through. VaultClient
            # defaults its prefix from ADP_ENV, which is set nowhere in the
            # ScaledJob pod spec — so it silently resolved adp/dev/... in every
            # environment. Benign in dev, wrong everywhere else, and it would
            # have made the repair hint below name a secret we never tried.
            vault = VaultClient(region=os.environ.get("AWS_REGION", "us-east-1"), env=_env_name)
            app_creds = vault.get_secret(_secret_rel_path)
            app_id = app_creds["app_id"]
            private_key = app_creds["private_key"]
        except Exception as exc:
            bootstrap_log.step_error(2, "vault_fetch", exc)
            _fail_bootstrap_status(
                message_id,
                arrived_at,
                _describe_vault_fetch_failure(exc, f"adp/{_env_name}/{_secret_rel_path}"),
            )
            bootstrap_log.close()
            raise
        bootstrap_log.step_success(2, "vault_fetch", app_id=app_id)

        # Step 3: Mint installation token
        bootstrap_log.step_start(3, "mint_token", app_id=app_id, installation_id=installation_id)
        try:
            token = mint_installation_token(str(app_id), private_key, installation_id)
        except Exception as exc:
            bootstrap_log.step_error(3, "mint_token", exc)
            _fail_bootstrap_status(
                message_id,
                arrived_at,
                f"could not mint a GitHub installation token for app_id={app_id} "
                f"installation_id={installation_id} — the App may be uninstalled, or its "
                f"stored credentials may not match the installation: {exc}",
            )
            bootstrap_log.close()
            raise
        bootstrap_log.step_success(3, "mint_token")

    # Step 3b: Idempotency guard — skip redelivered messages for completed work.
    # If the issue's agent branch already has a MERGED PR, a prior run completed
    # successfully and this message is a stale SQS redelivery (visibility timeout
    # expired before delete). Delete the message and exit cleanly.
    # This is the primary defense against issue #1864 (6h redelivery spawns
    # redundant runs on already-merged stories).
    #
    # Exempt PERSONAS_EXTENDING_BRANCH (aidlc): that workflow merges a PR at
    # every gate, not just at final completion (issue #39's PR #41 merged mid-
    # flow after the reverse-engineering gate; requirements-analysis and
    # delivery-planning were still pending). For those personas a merged PR on
    # the branch means "one gate landed," not "this issue is done" — so a new
    # comment answering the next gate's open questions must not be treated as
    # a stale redelivery of already-completed work.
    #
    # Issue #5335: skipped entirely under protected dispatch. The branch question
    # is about the ISSUE ("did anyone finish anything here?"), while the guard
    # needs an answer about THIS INVOCATION ("did this delivery already run?").
    # Those diverge the moment a legitimate second run follows a merged PR —
    # reviewer after developer, repair after review findings — and the branch
    # answer refuses all of them, freezing the issue permanently after its first
    # merge. When protected dispatch is in force the run has already been admitted
    # against its own dispatch record, attempt and work claim a few steps above,
    # so a replay is refused there and a genuinely later authorized attempt is
    # allowed through — including when older work on the issue merged. This is
    # NOT "every new SQS message is fresh authority": authority still comes from
    # the gateway's admission, never from the message. Same reasoning as the
    # aidlc/authority carve-out at the completion receipt above.
    if (
        not is_codex_review
        and persona not in PERSONAS_EXTENDING_BRANCH
        and not _invocation_identity_decides_replay(envelope)
        and _already_completed(repo, issue, token, mediated=_mediated_run)
    ):
        logger.info(
            "Idempotency guard: issue #%s already has merged PR on agent branch — "
            "skipping redelivered message (message_id=%s)",
            issue,
            message_id,
        )
        bootstrap_log.step_success(4, "idempotency_guard_skip", issue=issue)
        # Issue #4020: transition the row off webhook_received. This exit used to
        # write no status at all, so the run sat at webhook_received forever — a
        # status Agent Activity filters out of its default view, making a
        # correctly-deduplicated redelivery indistinguishable from a lost one.
        # "skipped" (not "failed"): nothing went wrong, the work already landed.
        update_invocation_status(
            message_id,
            arrived_at,
            "skipped",
            skip_reason="idempotency_merged_pr",
            summary=(
                "Skipped: a merged PR already exists on this issue's agent branch, "
                "so this was a duplicate SQS delivery of completed work."
            ),
        )
        bootstrap_log.close()
        try:
            _delete_message(queue_url, region, receipt_handle)
            logger.info("SQS message deleted (idempotency skip)")
        except Exception as exc:
            logger.error("Failed to delete SQS message during idempotency skip: %s", exc)
        return 0

    # Step 4: Set environment variables
    bootstrap_log.step_start(4, "set_env")

    # Issue #2279: If the envelope carries a validated model_resolved, use it
    # instead of the pod's default ANTHROPIC_MODEL. This implements the
    # /model directive: explicit /model > pod ANTHROPIC_MODEL default.
    model_resolved = envelope.get("model_resolved")
    effective_model = model_resolved or os.environ.get(
        "ANTHROPIC_MODEL", "global.anthropic.claude-sonnet-5"
    )

    # PMM-07: under a verified ``enforcing`` posture the gateway's decision — not
    # the envelope or the pod default — is what this run must launch on, and an
    # enforcing posture the gateway could not satisfy must stop the run here,
    # before any harness starts. Under ``disabled``/``report_only`` the legacy
    # assignment above is preserved byte for byte.
    #
    # The posture is read from the verified gateway report, never from
    # ``ADP_MODEL_POLICY_*`` in the environment: those are telemetry this process
    # writes, and anything in the pod could set them.
    policy_report = run_identity.model_policy_report if run_identity is not None else None
    # Captured before any substitution.  PMM-08 attribution requires the legacy
    # (pre-policy) assignment, the proposed model and the model actually executed
    # to stay separately recoverable; passing the already-enforced value as the
    # "legacy" one would make ``ADP_MODEL_POLICY_MATCH`` trivially true and erase
    # the very difference the enforcement is being measured by.
    legacy_model = effective_model
    if policy_report is not None:
        enforcement_failure = policy_report.enforcement_failure
        if enforcement_failure is not None:
            # Deliberately not a fallback to ``effective_model``: an enforcing
            # failure that becomes report-only behaviour by exception handling is
            # the bypass PMM-07 must make impossible. Failing the run is the only
            # honest outcome, and the status says the model policy stopped it
            # rather than blaming the agent.
            logger.error(
                "Refusing to launch: model policy could not be satisfied (reason=%s, "
                "posture_determined=%s)",
                enforcement_failure,
                not policy_report.verification_failed,
            )
            bootstrap_log.step_error(
                4,
                "set_env",
                RuntimeError(f"model policy unsatisfied: {enforcement_failure}"),
            )
            # The requester's message states what actually happened: the run was
            # stopped before any inference, by policy. It must not be phrased as
            # an agent failure, and a report-only run must never produce this
            # message at all, since nothing is blocked there.
            #
            # Two distinct causes, told apart because they are not the same fact and
            # a requester acts differently on each. An unverifiable response does not
            # establish that enforcement was on -- only that the platform's answer
            # could not be trusted to say -- so asserting "the platform is enforcing"
            # there would be a claim the control flow does not support.
            if policy_report.verification_failed:
                _fail_bootstrap_status(
                    message_id,
                    arrived_at,
                    "the gateway's agent model-policy response could not be verified, so the "
                    "platform could not confirm whether a model policy is being enforced for "
                    f"this run ({enforcement_failure}); the run was stopped before the agent "
                    "started and no model was invoked",
                )
            else:
                _fail_bootstrap_status(
                    message_id,
                    arrived_at,
                    "the platform is enforcing an agent model policy and the gateway could not "
                    f"authorize a model for this run ({enforcement_failure}); the run was "
                    "stopped before the agent started and no model was invoked",
                )
            bootstrap_log.close()
            return 1
        # Bootstrap can precede the SDK launch by minutes of repository setup.
        # Preserve the legacy input here; the SDK boundary obtains a fresh,
        # challenge-bound decision and applies enforcement there. Otherwise an
        # enforcing bootstrap would become the "legacy" model after rollback.

    env_vars = {
        # Reporting context for fresh SDK admission events; never authorization.
        "ADP_DISPATCH_CHANNEL": str(envelope.get("channel") or "unknown")[:64],
        "ADP_DISPATCH_TRIGGER": str(envelope.get("intent", {}).get("trigger") or "unknown")[:64],
        "GITHUB_TOKEN": token,
        "GH_TOKEN": token,
        "GIT_ASKPASS": "/usr/local/bin/git-askpass-helper",
        "GIT_TERMINAL_PROMPT": "0",
        "AGENT_TYPE": persona,
        "ISSUE_NUMBER": str(issue),
        "REPO_OWNER": repo_owner,
        "REPO_NAME": repo_name,
        "TARGET_REPO": repo,
        # #9550: comma-separated ``owner/name`` list the token reaches; TARGET_REPO first.
        "TARGET_REPOS": ",".join(broker_token_repositories(repo)),
        "WORK_DIR": str(WORK_DIR),
        "TENANT_ID": tenant_id,
        "CLAUDE_CODE_USE_BEDROCK": "1",
        "ANTHROPIC_MODEL": effective_model,
    }
    # PMM-07 attribution evidence.  These variables describe what happened; they
    # are never an input, and the block above deliberately reads the posture from
    # the verified report rather than from here.  ``legacy_model`` (not
    # ``effective_model``) is passed so the pre-policy assignment stays visible
    # even when enforcement replaced it -- that difference is the measurement.
    # Older gateways/workers simply omit these fields during the mixed-version
    # rollout, which is why nothing downstream may require them.
    if policy_report is not None:
        env_vars.update(policy_report.environment(legacy_model))
        env_vars["ADP_MODEL_POLICY_ENFORCED"] = "false"
        env_vars["ADP_MODEL_POLICY_EXECUTION_PENDING"] = "true"

    # Issue #5223: in mediated mode there is no token, so exporting these would
    # publish empty strings as if they were credentials. Removed rather than left
    # empty, because "" is indistinguishable from a real value to every consumer
    # that checks presence: `git-askpass-helper` would answer git's password prompt
    # with nothing and turn an authentication refusal into a confusing hang, and the
    # TS TokenManager gates its refresh loop on the variable EXISTING.
    #
    # `os.environ.pop` as well as omitting them from `env_vars`: this process
    # inherits the pod environment, and a `GITHUB_TOKEN` projected into the pod from
    # anywhere else would otherwise survive and be inherited by the agent subprocess
    # (whose env is `os.environ.copy()`). `_withhold_write_token` strips the agent's
    # copy later; this makes bootstrap itself consistent with having no credential,
    # so no startup step can accidentally succeed on an ambient token that mediation
    # is supposed to have replaced.
    if _mediated_run:
        for _var in ("GITHUB_TOKEN", "GH_TOKEN", "GIT_ASKPASS"):
            env_vars.pop(_var, None)
            os.environ.pop(_var, None)
        env_vars["ADP_TOKEN_MODE"] = "mediated"
        env_vars[ADP_MEDIATED_GITHUB_ENV] = "true"
        if app_id:
            # Public identifier, not a credential; the local commit identity uses it.
            env_vars["GH_APP_ID"] = str(app_id)
        env_vars["GH_APP_INSTALLATION_ID"] = str(installation_id)
    # Issue #3385 (A4): In PAT mode, do NOT export GH_APP_* vars — TokenManager
    # must not run its refresh loop (which would overwrite the PAT with a bot
    # installation token mid-run). Instead export ADP_TOKEN_MODE=pat so the TS
    # side adopts the env GITHUB_TOKEN as-is.
    elif _token_mode == "pat":
        env_vars["ADP_TOKEN_MODE"] = "pat"
        for key in (
            "GH_APP_ID",
            "GH_APP_PRIVATE_KEY",
            "GH_APP_KEY",
            "GH_APP_INSTALLATION_ID",
            "GH_APP_TOKEN",
            "GH_APP_TOKEN_EXPIRES_AT",
        ):
            os.environ.pop(key, None)
        # Write PAT to the askpass token file so git-askpass-helper reads it.
        # TokenManager won't overwrite since it has no app credentials.
        _write_pat_token_file(token)
    else:
        # Credentials the agent-worker.ts TokenManager needs to re-mint an
        # installation token before the 1-hour expiry (#1502). Without a working
        # refresh path, long-running agents die with 401.
        #
        # Issue #4272: in broker mode the private key is NOT exported — the JS
        # side re-mints through the gateway gatekeeper instead. GH_APP_ID and
        # GH_APP_INSTALLATION_ID still go out: the former is harmless (it is a
        # public identifier, not a credential) and the latter is what pins the
        # re-mint to THIS run's org.
        #
        # ADP_GH_TOKEN_BROKER_ENABLED must be exported too. Both initTokenManager
        # call sites (agent-worker.ts, agent-pm.ts) historically gated on the key
        # being present; with the key gone and no flag to key off, they would go
        # false, the token manager would never initialise, no refresh would ever
        # be scheduled, and the run would die silently at the 1-hour mark.
        env_vars["ADP_TOKEN_MODE"] = "app"
        env_vars["GH_APP_TOKEN"] = token
        env_vars["GH_APP_ID"] = str(app_id)
        if _gh_token_broker_enabled():
            env_vars[ADP_GH_TOKEN_BROKER_ENV] = "1"
            env_vars["GH_APP_TOKEN_EXPIRES_AT"] = token_expires_at
            # Not setting it is NOT sufficient. The agent subprocess env is
            # os.environ.copy() (see the agent_env assembly below), so any
            # GH_APP_PRIVATE_KEY the pod inherited from somewhere else — a
            # leftover from an earlier code path, a Secret projected into the pod
            # spec, an operator debugging by hand — would still reach the agent
            # and the flag would be silently ineffective. Remove it explicitly so
            # the invariant holds regardless of how the pod env was populated.
            os.environ.pop("GH_APP_PRIVATE_KEY", None)
            os.environ.pop("GH_APP_KEY", None)
        else:
            os.environ.pop("GH_APP_TOKEN_EXPIRES_AT", None)
            env_vars["GH_APP_PRIVATE_KEY"] = private_key
        # Authoritative installation id for THIS run's target org. The JS worker
        # must re-mint against this installation — NOT installations[0], which is
        # an arbitrary (newest-first) install and resolves to the wrong org once
        # more than one tenant is onboarded, causing 404s on comment/check-run
        # PATCH calls (cross-installation resource access).
        env_vars["GH_APP_INSTALLATION_ID"] = str(installation_id)

    # Issue #2279: Expose model_requested so the worker can post a warning
    # if the requested model was rejected (lenient path).
    model_requested = envelope.get("model_requested")
    if model_requested:
        env_vars["ADP_MODEL_REQUESTED"] = model_requested
    if model_resolved:
        env_vars["ADP_MODEL_RESOLVED"] = model_resolved

    # Recovery is advisory context from the sealed launch envelope, not authority.
    # Clear inherited context for ordinary invocations in a reused worker.
    from lib.repository_context import repository_context_environment
    env_vars.update(repository_context_environment(envelope))
    recovery = orchestration.get("developer_recovery")
    env_vars["ADP_DEVELOPER_RECOVERY_CONTEXT"] = (
        json.dumps(recovery) if isinstance(recovery, dict) else ""
    )

    # Issue #3574: Expose /aws-label directive for agent visibility.
    # The label targets a specific linked AWS account within the user's vault.
    aws_label = envelope.get("aws_label")
    if aws_label:
        env_vars["ADP_AWS_LABEL"] = aws_label

    # Vault credential context for adp-cred CLI (#137).
    # task_id flows into STS session tags via the gateway's assume-role
    # endpoint; STS rejects values outside [\p{L}\p{Z}\p{N}_.:/=+\-@]*. The
    # natural shape "<repo>#<issue>" contains '#', which fails STS validation.
    # Sanitize once here so every downstream consumer sees the same safe value.
    task_id = _sanitize_for_sts_tag(message_id or f"{repo}#{issue}")
    user_id = envelope.get("user_id") or actor.get("user_id", "")
    if user_id:
        env_vars["ADP_USER_ID"] = user_id
        env_vars["ADP_AGENT_ID"] = persona
        env_vars["ADP_TASK_ID"] = task_id

    orchestration = envelope.get("orchestration")
    if isinstance(orchestration, dict) and orchestration.get("node_id"):
        env_vars["ADP_BOARD_FLOW_ID"] = str(orchestration.get("flow_id") or "").strip()
        env_vars["ADP_BOARD_NODE_ADDRESS"] = str(orchestration.get("graph_address") or "").strip()
        node_context = orchestration.get("developer_node_context")
        env_vars["ADP_DEVELOPER_NODE_CONTEXT"] = json.dumps(node_context) if node_context is not None else ""
    else:
        env_vars["ADP_BOARD_FLOW_ID"] = ""
        env_vars["ADP_BOARD_NODE_ADDRESS"] = ""
        env_vars["ADP_DEVELOPER_NODE_CONTEXT"] = ""
    os.environ.update(env_vars)

    bootstrap_log.step_success(4, "set_env")

    # PR conversation mentions arrive as issue_comment with only a PR marker.
    if is_codex_review and not is_codex_pr_review:
        from lib.codex_pr_context import hydrate_pr_comment

        try:
            if hydrate_pr_comment(envelope, run_cmd):
                is_codex_pr_review = True
                raw_message = json.dumps(envelope)
        except Exception:
            return _refuse_codex_pr_bootstrap(
                message_id, arrived_at, bootstrap_log,
                lambda: _delete_message(queue_url, region, receipt_handle),
            )


    # Step 4b: Compose OTEL_RESOURCE_ATTRIBUTES with per-run dimensions (#1630).
    # The ScaledJob template sets static attributes (service.namespace,
    # deployment.environment) and ENABLE_AGENT_OTEL=1 when the flag is on.
    # Here we append the per-message dimensions (tenant, user, persona) that
    # are only known at runtime from the SQS envelope.
    if os.environ.get("ENABLE_AGENT_OTEL") == "1":
        base_attrs = os.environ.get("OTEL_RESOURCE_ATTRIBUTES", "")
        runtime_attrs = [
            f"tenant.id={tenant_id}",
            f"agent.persona={persona}",
        ]
        if user_id:
            runtime_attrs.append(f"enduser.id={user_id}")
        if correlation_id:
            runtime_attrs.append(f"session.id={correlation_id}")
        # Issue #1695: Append GitHub login for human-readable identity on the
        # dashboard. Guarded: only when non-empty (bot/cron paths may lack it).
        # GitHub logins are [A-Za-z0-9-] so no encoding needed for the
        # OTEL_RESOURCE_ATTRIBUTES comma-separated format. Bot suffixes like
        # "[bot]" contain brackets which are safe (not reserved in OTEL attrs).
        if github_login:
            runtime_attrs.append(f"github.login={github_login}")
        # Merge: base (from ScaledJob env) + runtime dimensions
        merged = ",".join(filter(None, [base_attrs] + runtime_attrs))
        os.environ["OTEL_RESOURCE_ATTRIBUTES"] = merged

    # Step 5: Acquire the repository
    from lib.branch_reconciliation import (
        reconcile_git_branch, reconcile_mediated_branch, reconciles_story_branch, verify_reconciled_snapshot,
    )

    reconcile_story = reconciles_story_branch(persona, review_cycle=cycle_input is not None)
    WORK_DIR.parent.mkdir(parents=True, exist_ok=True)
    if WORK_DIR.exists():
        shutil.rmtree(WORK_DIR)
    if _mediated_run:
        # Issue #5223: materialize the work tree through mediation. A clone over
        # HTTPS authenticates with the run's installation token — the broad,
        # hour-long, merge-capable credential this path exists to withhold — so a
        # mediated run has nothing to clone with and this is not an optimization but
        # the only way it can obtain code at all.
        #
        # This is deliberately NOT a clone: the gateway sends a bounded archive of
        # one resolved commit under read-only permissions, and the helper builds a
        # single-commit git repository around it. There is no history, and the local
        # commit's SHA is not the provider's, which is why the helper records the
        # confirmed remote head in the publication receipt — `publish_commit` sends
        # the provider's head as `expected_head`, and the local SHA would read as a
        # stale expectation and be refused as a conflict.
        bootstrap_log.step_start(5, "mediated_materialize", repo=repo)
        try:
            from lib import mediated_github

            if reconcile_story:
                reconciliation = reconcile_mediated_branch()
                logger.info("Story base reconciliation: %s", json.dumps(reconciliation))
            _materialized = mediated_github.materialize_repository(
                str(WORK_DIR),
                repository=repo,
                identity=(
                    "adp-agent[bot]",
                    f"{app_id}+adp-agent[bot]@users.noreply.github.com"
                    if app_id
                    else "adp-agent[bot]@users.noreply.github.com",
                ),
            )
            if reconcile_story:
                verify_reconciled_snapshot(reconciliation, _materialized)
        except Exception as exc:
            bootstrap_log.step_error(5, "mediated_materialize", exc)
            # No fallback to a clone. Reaching for the installation token here would
            # restore the exact credential mediation removes, and would do it
            # precisely when authorization was in doubt.
            _fail_bootstrap_status(
                message_id,
                arrived_at,
                f"could not materialize {repo} through mediated GitHub operations — the "
                f"gateway may be unreachable, or this run's authorization may have ended. "
                f"There is no token fallback by design ({ADP_MEDIATED_GITHUB_ENV} is on): {exc}",
            )
            bootstrap_log.close()
            raise
        bootstrap_log.step_success(
            5,
            "mediated_materialize",
            target=str(WORK_DIR),
            commit=str(_materialized.get("remote_head", ""))[:7],
        )
        logger.info("Materialized %s at %s through mediation", repo, WORK_DIR)
    else:
        bootstrap_log.step_start(5, "clone", repo=repo)
        # Username-only URL — GIT_ASKPASS provides the password from $GITHUB_TOKEN
        clone_url = f"https://x-access-token@github.com/{repo}"
        try:
            run_cmd(["git", "clone", "--depth=20", clone_url, str(WORK_DIR)])
        except Exception as exc:
            bootstrap_log.step_error(5, "clone", exc)
            _fail_bootstrap_status(
                message_id,
                arrived_at,
                f"could not clone {repo} — check that the GitHub App installation grants "
                f"Contents access to this repository: {exc}",
            )
            bootstrap_log.close()
            raise
        bootstrap_log.step_success(5, "clone", target=str(WORK_DIR))
        logger.info("Cloned %s to %s", repo, WORK_DIR)

    # Step 6: Configure git identity (must come BEFORE WIP branch creation)
    bootstrap_log.step_start(6, "git_config")
    if _token_mode == "pat" and _pat_github_login:
        # Issue #3385: PAT runs act AS the human — use their GitHub identity.
        pat_email = f"{_pat_github_login}@users.noreply.github.com"
        run_cmd(["git", "config", "user.email", pat_email], cwd=WORK_DIR)
        run_cmd(["git", "config", "user.name", _pat_github_login], cwd=WORK_DIR)
    else:
        bot_email = f"{app_id}+adp-agent[bot]@users.noreply.github.com"
        run_cmd(["git", "config", "user.email", bot_email], cwd=WORK_DIR)
        run_cmd(["git", "config", "user.name", "adp-agent[bot]"], cwd=WORK_DIR)
    bootstrap_log.step_success(6, "git_config")

    # Step 6b: Create or reset the agent branch + WIP commit BEFORE exec
    review_head_ref = (
        ((envelope.get("payload") or {}).get("pull_request") or {}).get("head") or {}
    ).get("ref")
    branch_name = (
        review_head_ref
        if is_codex_pr_review
        else ("default-branch" if is_codex_review else f"agent/issue-{issue}")
    )
    initialized_base = None
    if reconcile_story and not _mediated_run:
        from lib.repository_initialization import initialize_empty_github_repository

        try:
            initialized_base = initialize_empty_github_repository(
                WORK_DIR, repository=repo, token=token, work_branch=branch_name,
            )
        except Exception as exc:
            _fail_bootstrap_status(message_id, arrived_at, f"repository base initialization failed: {exc}")
            bootstrap_log.close()
            raise
    bootstrap_log.step_start(7, "wip_branch", branch=branch_name)
    # Attach checks to the work branch. Existing substantive work and open PR
    # heads are adopted without a cosmetic commit. Only proven empty/transcript
    # branches may be reset, after saving and verifying their recovery ref.
    # The reset uses an exact lease: FIFO does not fence other GitHub writers.
    wip_sha: str = ""
    work_branch_ready = False
    if cycle_input is not None:
        try:
            if _mediated_run:
                raise RuntimeError("Review-cycle checkout requires scoped GitHub credentials")
            branch_name, wip_sha = checkout_cycle_input(cycle_input, run=run_cmd, cwd=WORK_DIR)
        except Exception as exc:
            bootstrap_log.step_error(7, "review_cycle_branch", exc)
            _fail_bootstrap_status(message_id, arrived_at, "could not check out the assigned review-cycle PR")
            bootstrap_log.close()
            raise
        work_branch_ready = True
        bootstrap_log.step_success(7, "review_cycle_branch", sha=wip_sha[:7])
    elif is_shared_codex:
        if _mediated_run:
            raise RuntimeError("Shared GitHub Codex reports require scoped GitHub token delivery")
        branch_name = run_cmd(["git", "branch", "--show-current"], cwd=WORK_DIR).stdout.strip() or "HEAD"
        wip_sha = run_cmd(["git", "rev-parse", "HEAD"], cwd=WORK_DIR).stdout.strip()
        work_branch_ready = True
        bootstrap_log.step_success(7, "codex_report_base", sha=wip_sha[:7])
    elif is_codex_review:
        if _mediated_run:
            raise RuntimeError(
                "agent-codex-reviewer requires the default GitHub token; "
                "mediated comment/push support is not configured"
            )
        if is_codex_pr_review and (envelope.get("payload") or {}).get("review_only") is True:
            from lib.codex_pr_context import checkout_review_only_pr

            try:
                actual_review_sha = checkout_review_only_pr(envelope, run_cmd, WORK_DIR)
                prepare_review_history(
                    {"baseRefOid": envelope["payload"]["pull_request"]["base"]["sha"]},
                    run=run_cmd, cwd=WORK_DIR,
                )
            except Exception:
                return _refuse_codex_pr_bootstrap(
                    message_id, arrived_at, bootstrap_log,
                    lambda: _delete_message(queue_url, region, receipt_handle),
                )
            bootstrap_step = "review_only_head"
        elif is_codex_pr_review:
            if not isinstance(branch_name, str) or not branch_name:
                raise RuntimeError("agent-codex-reviewer envelope has no PR head branch")
            expected_review_sha = str(source.get("sha") or "")
            _checkout_existing_work_branch(branch_name)
            actual_review_sha = run_cmd(["git", "rev-parse", "HEAD"], cwd=WORK_DIR).stdout.strip()
            if actual_review_sha != expected_review_sha:
                if all(
                    re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", sha)
                    for sha in (expected_review_sha, actual_review_sha)
                ):
                    # An obsolete PR event cannot review a newer revision. Retrying
                    # it holds the PR's FIFO group through every visibility timeout,
                    # preventing the queued current-head review from starting.
                    summary = json.dumps(
                        {
                            "status": "stale",
                            "expected": expected_review_sha,
                            "actual": actual_review_sha,
                        }
                    )
                    update_invocation_status(
                        message_id,
                        arrived_at,
                        "skipped",
                        summary=summary,
                        skip_reason="stale_review_head",
                    )
                    bootstrap_log.step_success(7, "stale_review_head", summary=summary)
                    bootstrap_log.close()
                    _delete_message(queue_url, region, receipt_handle)
                    logger.info("Obsolete PR review acknowledged without executing a review")
                    return 0
                raise RuntimeError(
                    f"review head changed before checkout: expected {expected_review_sha}, "
                    f"found {actual_review_sha}"
                )
            prepare_review_history(
                {"baseRefOid": envelope["payload"]["pull_request"]["base"]["sha"]},
                run=run_cmd, cwd=WORK_DIR,
            )
            bootstrap_step = "review_branch"
        else:
            branch_name = (
                run_cmd(["git", "branch", "--show-current"], cwd=WORK_DIR).stdout.strip() or "HEAD"
            )
            actual_review_sha = run_cmd(["git", "rev-parse", "HEAD"], cwd=WORK_DIR).stdout.strip()
            bootstrap_step = "issue_review_base"
        work_branch_ready = True
        wip_sha = actual_review_sha
        bootstrap_log.step_success(7, bootstrap_step, sha=wip_sha[:7])
    elif _mediated_run:
        # Issue #5223: every provider step below — `ls-remote`, `gh pr list`,
        # `push --delete`, `push -u` — authenticates with the installation token a
        # mediated run does not have. None of them is needed here:
        #
        # * The branch is already correct. `materialize_repository` initialized the
        #   work tree on the assignment's own working branch, which the gateway
        #   derived from protected records rather than accepting from this process.
        # * The extend-vs-reset decision was already made against the assignment's
        #   real pull request during the idempotency read, on the immutable head
        #   repository id rather than a branch name.
        # * There is no WIP push. An empty marker commit is a provider write, and
        #   mediation authorizes writes that carry the agent's actual work; spending
        #   a publication on a no-op commit would add a provider effect for a
        #   cosmetic one. The agent's first real `publish_commit` creates the remote
        #   branch, with `expected_head` taken from the recorded remote head.
        #
        # `wip_sha` stays empty on purpose. The local commit's SHA is not a provider
        # SHA, so attaching a check run to it would be rejected — see the check-run
        # step, which degrades visibly rather than pretending to have published one.
        work_branch_ready = True
        bootstrap_log.step_success(7, "wip_branch", branch=branch_name, mediated=True)
        logger.info(
            "Mediated mode: work tree is already on %s; the agent's first mediated "
            "publication creates the remote branch",
            branch_name,
        )
    else:
        try:
            # Detect whether the remote branch exists. Use subprocess.run directly
            # because run_cmd hardcodes check=True; we want to inspect returncode.
            remote_check = subprocess.run(
                ["git", "ls-remote", "--exit-code", "--heads", "origin", branch_name],
                cwd=WORK_DIR,
                capture_output=True,
                text=True,
                check=False,
            )
            if remote_check.returncode not in (0, 2):
                raise RuntimeError(f"Could not determine whether work branch {branch_name} exists")
            remote_branch_exists = remote_check.returncode == 0

            if remote_branch_exists:
                # Check whether an open PR exists for this branch
                open_pr_check = subprocess.run(
                    [
                        "gh",
                        "pr",
                        "list",
                        "--repo",
                        repo,
                        "--head",
                        branch_name,
                        "--state",
                        "open",
                        "--json",
                        "number",
                        "--jq",
                        ".[0].number // empty",
                    ],
                    cwd=WORK_DIR,
                    capture_output=True,
                    text=True,
                    check=False,
                    env={**os.environ},
                )
                has_open_pr = bool(open_pr_check.stdout.strip())

                _reuse_work_branch(
                    branch_name,
                    allow_cleanup=(
                        open_pr_check.returncode == 0
                        and not has_open_pr
                        and persona not in PERSONAS_EXTENDING_BRANCH
                    ),
                    persona=persona,
                    issue=issue,
                )
            else:
                # First run on this issue — clean creation
                run_cmd(["git", "checkout", "-b", branch_name], cwd=WORK_DIR)

            work_branch_ready = True
            if not remote_branch_exists:
                run_cmd(
                    [
                        "git",
                        "commit",
                        "--allow-empty",
                        "-m",
                        f"WIP: agent/{persona} starting #{issue}",
                    ],
                    cwd=WORK_DIR,
                )
                run_cmd(["git", "push", "-u", "origin", branch_name], cwd=WORK_DIR)
            sha_result = run_cmd(["git", "rev-parse", "HEAD"], cwd=WORK_DIR)
            wip_sha = sha_result.stdout.strip()
            bootstrap_log.step_success(7, "wip_branch", sha=wip_sha[:7])
            logger.info("Work branch %s ready; sha=%s", branch_name, wip_sha[:7])
        except Exception as exc:
            bootstrap_log.step_error(7, "wip_branch", exc)
            # Never launch the model on main after a failed branch checkout. A WIP
            # commit/push failure remains nonfatal once the work branch is ready.
            if not work_branch_ready:
                _fail_bootstrap_status(
                    message_id, arrived_at, f"could not prepare work branch {branch_name}"
                )
                bootstrap_log.close()
                raise
            logger.warning("WIP commit/push failed (non-fatal): %s", exc)
            # Fall back to the current work-branch HEAD sha for the Check Run
            try:
                sha_result = run_cmd(["git", "rev-parse", "HEAD"], cwd=WORK_DIR)
                wip_sha = sha_result.stdout.strip()
            except Exception:
                pass

    if reconcile_story and not _mediated_run:
        # Shared by Claude and every branch-writing Codex persona. Never run the
        # model after an unknown fetch/merge failure on an outdated base.
        try:
            # The provider-confirmed initial base is already verified even when
            # GitHub's remote HEAD advertisement has not caught up with its first push.
            reconciliation = reconcile_git_branch(
                WORK_DIR, **({"base_branch": initialized_base} if initialized_base else {}),
            )
        except Exception as exc:
            _fail_bootstrap_status(message_id, arrived_at, f"story base reconciliation failed: {exc}")
            bootstrap_log.close()
            raise
        logger.info("Story base reconciliation: %s", json.dumps(reconciliation))

    # Create GitHub Check Run (best-effort — failure must NOT fail the pod)
    # Use the WIP commit sha so the check attaches to the agent branch.
    check_run_id: int | None = None
    check_run_url: str = ""
    if _mediated_run:
        # Issue #5223: a check run is a provider write authenticated with the
        # installation token, and there is no `checks: write` credential in a
        # mediated run. Degrading VISIBLY rather than silently: the run proceeds
        # (a check run has always been best-effort and never gated execution), and
        # `check_run_url` stays empty so the status comments that interpolate it
        # simply omit the link instead of publishing a broken one.
        #
        # Progress reporting is not lost with it. Status and cancellation travel over
        # the authority transport (`update_invocation_status` / the status gateway
        # client), not over GitHub, so Agent Activity still shows this run's state.
        logger.info(
            "Mediated mode: no GitHub check run is created (no checks:write credential); "
            "run status is reported through the authority transport instead"
        )
    elif wip_sha and not is_codex_review:
        try:
            cr = create_check_run(
                repo=repo,
                head_sha=wip_sha,
                persona=persona,
                issue=issue,
                token=token,
            )
            check_run_id = cr["id"]
            check_run_url = cr["html_url"]
            # Expose to the node process so CheckRunStreamer can PATCH live updates
            os.environ["CHECK_RUN_ID"] = str(check_run_id)
            logger.info("Check run created: id=%s", check_run_id)
        except Exception as exc:
            logger.warning("Failed to create check run (non-fatal): %s", exc)

    # Step 7: If persona needs AWS, assume customer role via the gateway's
    # assume-role endpoint. Gateway does the STS AssumeRole server-side with
    # session tagging and returns short-lived credentials. Preferred over the
    # raw-read path because credential-assume-role isn't gated by the
    # `vault_raw_read_enabled` feature flag.
    #
    # Issue #3574: When aws_label is non-None, the assume-role call targets a
    # SPECIFIC linked account. Failure is FATAL — we must NOT fall back to
    # label=None (which would silently pick a different account via the ranked
    # picker, reproducing the exact bug this fixes). When aws_label is None,
    # preserve today's non-fatal warning behavior for backward compat.
    if persona in PERSONAS_NEEDING_AWS and not operations_story:
        try:
            sts_creds = _fetch_assumed_aws_credentials(
                user_id=user_id,
                agent_id=persona,
                task_id=task_id,
                label=aws_label,
            )
            os.environ.update(
                {
                    "AWS_ACCESS_KEY_ID": sts_creds["access_key_id"],
                    "AWS_SECRET_ACCESS_KEY": sts_creds["secret_access_key"],
                    "AWS_SESSION_TOKEN": sts_creds["session_token"],
                }
            )
            logger.info(
                "Assumed customer AWS role (user-scoped) via gateway "
                "label=%r provenance_id=%s expires=%s",
                aws_label,
                sts_creds.get("provenance_id"),
                sts_creds.get("expiration"),
            )
        except Exception as exc:
            if aws_label:
                # Issue #3574 invariant 2: explicit label + failure = FATAL.
                # Do NOT retry with label=None — that would silently land in the
                # wrong account (the exact bug this directive fixes).
                logger.error(
                    "FATAL: AWS role assumption failed with explicit label=%r "
                    "(refusing to fallback to ranked picker): %s",
                    aws_label,
                    exc,
                )
                # Issue #4020 (routed from the #4053 review): this exit fires
                # BEFORE the in_progress write below, so #4053's five bootstrap
                # status writes did not cover it — the run vanished from Activity
                # exactly like the failures that issue fixed. The label is
                # operator-supplied and already charset-validated in
                # intent_parser (#3574), so echoing it is safe and is the single
                # most useful detail for diagnosing the failure.
                _fail_bootstrap_status(
                    message_id,
                    arrived_at,
                    f"could not assume the AWS role for the /aws-label {aws_label!r} "
                    "requested in the triggering comment — check that this label is "
                    "linked in your vault and that its role trusts the platform: "
                    f"{exc}",
                )
                bootstrap_log.close()
                raise
            logger.warning("AWS role assumption failed (non-fatal): %s", exc)

    # Step 8: Remove trigger label. PR-opened Codex reviews have no trigger label.
    if not is_codex_review and not operations_story:
        try:
            run_cmd(
                ["gh", "issue", "edit", str(issue), "--remove-label", persona, "-R", repo],
                env={**os.environ},
            )
        except subprocess.CalledProcessError:
            logger.warning("Failed to remove label (non-fatal)")

    # Step 9: Post "started" comment (idempotent via message_id)
    started_marker = f"<!-- adp-run:{message_id} -->"
    _live_link = f"\n\n**Live progress:** [View run ↗]({check_run_url})" if check_run_url else ""
    started_body = (
        f"{started_marker}\n"
        f"🤖 **Agent `{persona}` started** working on this issue."
        f"{_live_link}\n\n"
        f"_Run ID: `{message_id}`_"
    )
    # Prepend correlation marker (Phase 2-d)
    started_body = prepend_correlation_marker(started_body)
    try:
        if not operations_story:
            # Check for existing comment with this marker (idempotency)
            existing = run_cmd(
                [
                    "gh",
                    "issue",
                    "view",
                    str(issue),
                    "-R",
                    repo,
                    "--json",
                    "comments",
                    "--jq",
                    f'.comments[].body | select(contains("{started_marker}"))',
                ],
                env={**os.environ},
            )
            if not is_codex_review and not existing.stdout.strip():
                run_cmd(
                    ["gh", "issue", "comment", str(issue), "--body", started_body, "-R", repo],
                    env={**os.environ},
                )
                # On success: write pointer + provenance (fail-soft)
                _write_outbound_correlation(repo, f"issue:{issue}", "comment_post")
    except subprocess.CalledProcessError:
        logger.warning("Failed to post started comment (non-fatal)")

    # Stage personas and skills into workspace
    if not operations_story:
        _stage_personas_and_skills()

    # Step 10: Every agent model call goes through the gateway, which applies
    # the verified owner's user/team/org routing. Tool AWS credentials stay
    # scoped to the agent shell; the proxy authenticates using platform IRSA.
    # Keep os.environ's IRSA intact for post-agent SQS/check-run operations.
    # Capture the actual source before model execution. Mediated checkouts have a
    # synthetic local commit; the verified archive receipt carries the provider SHA.
    reviewed_head_sha = (
        str(_materialized.get("remote_head", "")) if _mediated_run else wip_sha
    )
    agent_env = os.environ.copy()
    if operations_story:
        agent_env["ADP_ENGINE_OPERATIONS_STORY"] = "true"
        agent_env["ADP_OPERATIONS_STORY_CONTEXT"] = json.dumps({
            "title": (envelope.get("orchestration") or {}).get("title", ""),
            "workflows": (envelope.get("orchestration") or {}).get("workflow_allowlist", []),
            "repository": repo,
            "issue": issue,
        })
        for name in ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN"):
            agent_env.pop(name, None)
    # The feature flag is a POD-level variable, so `os.environ.copy()` inherits it
    # even for a run this deployment decided not to mediate. The TypeScript side
    # reads that raw variable in two places — the load-time constant that injects the
    # mediated prompt, and `isMediatedRun`, which every mint and refresh guard
    # consults — so leaving it set told a PAT run's agent it had no credential and
    # instructed it to publish through a route the gateway would refuse for it.
    #
    # Normalising it here, once, is what makes the single decision authoritative
    # ACROSS the process boundary as well as inside this one: the agent observes the
    # run's decision rather than the deployment's flag. `_withhold_write_token` sets
    # it back to "true" for runs that really are mediated.
    if not _mediated_run:
        agent_env.pop(ADP_MEDIATED_GITHUB_ENV, None)
    from adp_trigger.transport_identity import preserve_worker_identity

    preserve_worker_identity(agent_env)
    if operations_story:
        for name in ("AWS_ROLE_ARN", "AWS_WEB_IDENTITY_TOKEN_FILE", "AWS_PROFILE", "AWS_CONFIG_FILE",
                     "AWS_SHARED_CREDENTIALS_FILE", "AWS_CONTAINER_CREDENTIALS_RELATIVE_URI",
                     "AWS_CONTAINER_CREDENTIALS_FULL_URI"):
            agent_env.pop(name, None)
    from adp_cred.task_credentials import configure_task_credentials

    task_config_path = None if operations_story else configure_task_credentials(agent_env)
    bedrock_via_raw = os.environ.get("ADP_BEDROCK_VIA")
    bedrock_via = (bedrock_via_raw or "gateway").strip().lower()

    # Reject retired routing modes before starting the proxy or spending a token.
    if bedrock_via in RETIRED_BEDROCK_VIA:
        raise RuntimeError(RETIRED_BEDROCK_VIA[bedrock_via])

    if bedrock_via != "gateway":
        raise RuntimeError(
            "ADP_BEDROCK_VIA must be gateway to enforce the user routing rule; direct/platform bypass modes are no longer supported."
        )

    # Start sigv4-proxy subprocess for gateway mode.
    # The proxy must sign with platform IRSA (which has execute-api:Invoke on
    # the gateway), not the customer's STS creds. Build a scoped env that
    # strips any customer creds inherited from os.environ.
    proxy_process: subprocess.Popen | None = None

    if bedrock_via == "gateway":
        proxy_env = {
            k: v
            for k, v in os.environ.items()
            if k not in ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN")
        }
        # The proxy shares the worker uid and PID namespace. Its initial exec
        # environment must not retain credentials readable by the agent.
        #
        # Consults the run's decision, not the raw flag: on a PAT run the flag is on
        # but there is no mediation, and withholding here would strip the user's own
        # credential from an environment that is entitled to it.
        if _mediated_run:
            _withhold_write_token(proxy_env)
        proxy_process = _start_sigv4_proxy(proxy_env, tenant_id)
        if proxy_process is None:
            raise RuntimeError(
                "Bedrock gateway proxy failed to start; stopping the agent to preserve the user's AWS account routing."
            )
        else:
            # Gateway mode: SDK talks to local proxy, proxy re-signs for API GW
            agent_env["CLAUDE_CODE_USE_BEDROCK"] = "1"
            agent_env["SIGV4_PROXY_PORT"] = proxy_env.get("SIGV4_PROXY_PORT") or "9090"
            agent_env["ANTHROPIC_BEDROCK_BASE_URL"] = (
                f"http://127.0.0.1:{agent_env['SIGV4_PROXY_PORT']}"
            )
            # Only this loopback hop is unsigned. The proxy signs every upstream
            # request with platform IRSA; gateway run/budget checks still apply.
            # This applies to shared as well as protected workers: asking the SDK
            # to authenticate the local hop also triggers unrelated default-model
            # probes before the selected model can run. An unavailable legacy
            # model can then block a healthy selected model's shared budget.
            agent_env["CLAUDE_CODE_SKIP_BEDROCK_AUTH"] = "1"
            # Do NOT set ANTHROPIC_BASE_URL — that routes to the broken translator
            agent_env.pop("ANTHROPIC_BASE_URL", None)
            # claude-agent-sdk >= ~0.3.2xx rejects streaming responses whose
            # content-type isn't Bedrock's binary eventstream. Our gateway
            # (API GW → gateway pod) legitimately re-emits Anthropic-style
            # text/event-stream, so the guard is a false positive on this path.
            agent_env["CLAUDE_CODE_DISABLE_BEDROCK_CONTENT_TYPE_GUARD"] = "1"
            logger.info("ADP_BEDROCK_VIA=gateway — routing through sigv4-proxy → API GW")

    # Customer credentials remain available to shell tools. Model traffic
    # still goes through the local proxy, independently of those credentials.
    if "AWS_ACCESS_KEY_ID" in agent_env:
        for var in ("AWS_ROLE_ARN", "AWS_WEB_IDENTITY_TOKEN_FILE", "AWS_PROFILE"):
            agent_env.pop(var, None)

    # Issue #5223: withhold the write token from the agent when mediation is on.
    #
    # Retained as defence in depth rather than as the primary control. Since the
    # mediated startup path above, bootstrap never mints a token in this mode and
    # removes any it inherited, so in a correct mediated run there is usually nothing
    # here to strip. It stays because this is the boundary that matters — the agent
    # subprocess is the only place model-authored code runs, so it is the only place a
    # prompt injection can act — and because a token reaching this env from somewhere
    # unanticipated (a projected pod Secret, a future code path) must not silently
    # become the agent's merge capability. A control that only works when every
    # upstream step behaved is not a control.
    #
    # The customer-AWS/vault semantics accepted for v2 are untouched: this removes
    # GitHub token variables only, and `adp-cred` continues to work exactly as it
    # does today.
    #
    # Defence in depth is still scoped to runs that are actually mediated. This site
    # re-read the raw flag, which made it fire on PAT runs: it deleted the token file
    # written moments earlier and overwrote `ADP_TOKEN_MODE` to "mediated", so every
    # TypeScript consumer then took the mediated branch and the run could not
    # authenticate to GitHub at all. Withholding a credential from a run that is not
    # mediated protects nothing — mediation is what makes the credential unnecessary.
    if _mediated_run:
        _withhold_write_token(agent_env)
        logger.info(
            "Mediated GitHub operations on — the agent subprocess holds no installation token; "
            "writes go through the gateway's typed operations"
        )

    # Update invocation status to in_progress (best-effort)
    # Issue #3385 (C5): include token_mode provenance on the DDB row.
    _keda_job_name = os.environ.get("JOB_NAME", os.environ.get("HOSTNAME", ""))
    update_invocation_status(
        message_id,
        arrived_at,
        "in_progress",
        run_id=_keda_job_name,
        token_mode=_token_mode,
    )

    # Issue #3960: mint the control token and register this pod's control endpoint.
    # Ordered deliberately AFTER the in_progress write and BEFORE the agent exec:
    # registration targets a row that exists, and the child env carries the token
    # before the process that starts the listener is created. No-op when the flag
    # is off; on failure control is unavailable and the run proceeds unchanged.
    control_registered = _setup_agent_control(agent_env, message_id, arrived_at)

    # Flush bootstrap logs to CloudWatch before entering the agent phase.
    # From here on, the Node agent SDK / OTEL handles observability.
    bootstrap_log.step_success(8, "bootstrap_complete")
    bootstrap_log.close()

    # Start SQS visibility heartbeat — keeps the message in-flight for the
    # duration of the agent run without requiring a 6h base visibility timeout.
    # A dead worker's heartbeat stops → message frees in ~5min for retry.
    heartbeat = task_heartbeat or VisibilityHeartbeat(queue_url, region, receipt_handle)
    if task_heartbeat is None:
        heartbeat.start()

    try:
        run_report.begin_delivery()
    except run_report.RunReportError as exc:
        logger.warning("Engine delivery start deferred: %s", exc.code)
        run_report.report_block(exc.code)
        heartbeat.stop()
        if proxy_process is not None:
            _stop_sigv4_proxy(proxy_process)
        return AGENT_EXIT_RETRYABLE

    command = worker_command(persona, operations_story=operations_story)
    logger.info(
        "Execing runtime=%s command=%s persona=%s branch=%s",
        runtime,
        command,
        persona,
        branch_name,
    )
    try:
        run_options = {"cwd": WORK_DIR, "env": agent_env}
        if persona == "developer" and envelope.get("pr_binding_required") is True:
            agent_env["ADP_REQUIRE_IMPLEMENTATION_PROGRESS"] = "true"
        if is_codex_review:
            run_options.update({"input": raw_message, "text": True, "capture_output": True})
        from lib.agent_process import run_agent

        operations_report = None
        with tempfile.TemporaryDirectory(prefix="adp-failure-") as diagnostic_dir:
            diagnostic_file = Path(diagnostic_dir) / "failure.json"
            agent_env["ADP_FAILURE_REPORT_FILE"] = str(diagnostic_file)
            if operations_story:
                report_file = Path(diagnostic_dir) / "operations-report.json"
                report_file.touch(mode=0o600)
                agent_env["ADP_OPERATIONS_REPORT_FILE"] = str(report_file)
            from lib.task_board_reporter import TaskBoardReporter

            board_file = Path(diagnostic_dir) / "task-board.json"
            agent_env["ADP_TASK_BOARD_SNAPSHOT_FILE"] = str(board_file)
            agent_env["ADP_STORY_CHECKPOINT_FILE"] = str(board_file) + ".checkpoint"
            with TaskBoardReporter(board_file, message_id):
                result = run_agent(command, **run_options)
            if operations_story:
                try:
                    with report_file.open("r", encoding="utf-8") as source:
                        operations_report = source.read(24577)
                except (OSError, UnicodeError):
                    operations_report = None
            if not is_codex_review and result.returncode != 0 and diagnostic_file.is_file():
                with diagnostic_file.open() as diagnostic:
                    result.stdout = diagnostic.read(16 * 1024)

    finally:
        if task_config_path:
            Path(task_config_path).unlink(missing_ok=True)

    # Stop heartbeat BEFORE any message deletion to avoid racing the receipt
    # handle invalidation. Must join to ensure no in-flight API call.
    heartbeat.stop()

    # Terminate sigv4-proxy if it was started
    if proxy_process is not None:
        _stop_sigv4_proxy(proxy_process)

    # Issue #3960: revoke the control credential as soon as the agent process is
    # gone. Before the terminal handlers, not after: those make GitHub API calls
    # that can take seconds or fail, and the window where a token remains valid
    # for a pod whose agent has already exited should be as short as possible.
    _teardown_agent_control(message_id, arrived_at, control_registered)

    # Native reviewers share operator abort finalization and acknowledgement.
    # Otherwise a stopped reviewer is marked failed and its message is retried.
    abort_outcome = _resolve_abort_outcome(message_id, control_registered)
    if is_codex_review and abort_outcome is None:
        _record_session_id(message_id, arrived_at)
        _, transcript_text = _read_run_reports()
        transcript_text = _with_worker_exit_observation(transcript_text, result.returncode)
        transcript_key = _upload_transcript_to_s3(
            transcript_text, repo, issue, message_id, arrived_at, persona
        )
        if transcript_key:
            update_invocation_status(message_id, arrived_at, "in_progress", transcript_key=transcript_key)
        output_lines = (result.stdout or "").strip().splitlines()
        summary = output_lines[-1][:1024] if output_lines else "Codex review completed"
        if result.returncode == 0:
            if cycle_input is not None:
                from lib.codex_review_delivery import ReviewDeliveryBlocked, finish_engine_review, pending_review_delivery, require_delivery_success
                try:
                    summary = finish_engine_review(
                        result.stdout or "", envelope=envelope, delivery=review_delivery,
                        run=run_cmd, cwd=WORK_DIR,
                    )
                    require_delivery_success(result.stdout or "", envelope)
                except Exception as exc:
                    if pending_review_delivery(exc):
                        logger.warning("Reviewer report delivery deferred; retained evidence will be replayed without running the reviewer again")
                        return AGENT_EXIT_RETRYABLE
                    # A finished process with undelivered evidence is not live or
                    # successful. Preserve the concrete delivery outcome instead
                    # of leaving a phantom worker for the engine to wait on.
                    error = str(exc) if isinstance(exc, ReviewDeliveryBlocked) else f"Reviewer evidence delivery failed ({type(exc).__name__}); PR merge was not verified"
                    failure = {"category": "inspection" if isinstance(exc, ReviewDeliveryBlocked) else "contract", "exit_code": 1}
                    if run_report.enabled():
                        try:
                            run_report.spool_undelivered_failure(failure=failure)
                            run_report.terminal("failed", failure=failure)
                        except run_report.RunReportError as report_error:
                            logger.error("Reviewer failure reporting deferred: %s", report_error.code)
                            return AGENT_EXIT_RETRYABLE
                    update_invocation_status(message_id, arrived_at, "failed", error_message=error)
                    _delete_message(queue_url, region, receipt_handle)
                    logger.error("%s", error)
                    return 1
            if cycle_input is None:
                from lib.codex_review_delivery import ReviewDeliveryBlocked, require_delivery_success
                try:
                    require_delivery_success(result.stdout or "", envelope)
                except ReviewDeliveryBlocked as exc:
                    update_invocation_status(message_id, arrived_at, "failed", error_message=str(exc))
                    _delete_message(queue_url, region, receipt_handle)
                    return 1
            if run_report.enabled():
                try:
                    run_report.terminal("complete")
                except run_report.RunReportError as exc:
                    logger.warning("Codex review handoff deferred: %s", exc.code)
                    return AGENT_EXIT_RETRYABLE
            update_invocation_status(message_id, arrived_at, "complete", summary=summary)
            if use_completion_receipt:
                try:
                    record_delivery_completed(envelope)
                except InvocationCompletionError as exc:
                    logger.error("Codex issue-review acknowledgement deferred: %s", exc)
                    return AGENT_EXIT_RETRYABLE
            _delete_message(queue_url, region, receipt_handle)
            logger.info("Codex review completed and shared queue message was acknowledged")
            return 0
        from lib.codex_failure import budget_stop_reason, failure_details, failure_summary

        error = failure_summary(result)
        budget_reason = budget_stop_reason(result)
        if cycle_input is not None and run_report.enabled():
            try:
                run_report.spool_undelivered_failure(failure=failure_details(result))
                run_report.terminal("failed", failure=failure_details(result))
            except run_report.RunReportError as exc:
                logger.error("Codex failure reporting deferred (%s); original cause: %s", exc.code, error)
                return AGENT_EXIT_RETRYABLE
            _delete_message(queue_url, region, receipt_handle)
        if budget_reason and not run_report.enabled():
            recorded = update_invocation_status(
                message_id, arrived_at, "budget_stopped", stop_reason=budget_reason,
                summary="Reviewer stopped because its budget was exhausted; review is incomplete.",
            )
            if not recorded:
                return AGENT_EXIT_RETRYABLE
            _delete_message(queue_url, region, receipt_handle)
            logger.error("Codex review stopped: budget exhausted; terminal status recorded")
            return result.returncode or 1
        update_invocation_status(message_id, arrived_at, "failed", error_message=error)
        if cycle_input is not None and run_report.enabled():
            logger.error("Codex review failed; terminal failure recorded and queue message acknowledged: %s", error)
        else:
            logger.error("Codex review failed; leaving shared queue message for retry: %s", error)
        return result.returncode or 1

    if operations_story:
        report_recorded = False
        try:
            if result.returncode != 0 or abort_outcome is not None:
                # The runtime now leaves a bounded report even when it fails (turn
                # cap, SDK error, missing final text). Record it so the engine's
                # retry and the operator see what the story attempted instead of
                # an empty "unknown" failure.
                report_recorded = record_failed_operations_report(run_report, operations_report, persona=persona, run_id=message_id)
                raise ValueError("operations worker did not complete")
            validated = validated_operations_report(operations_report or "", persona=persona, run_id=message_id)
            run_report.operations_report(validated)
            run_report.terminal("complete")
            update_invocation_status(message_id, arrived_at, "complete", summary="Operations report recorded; runtime verification pending")
            _delete_message(queue_url, region, receipt_handle)
            return 0
        except (OSError, ValueError, TypeError, json.JSONDecodeError) as exc:
            error = "Operations worker did not complete; report recorded" if report_recorded else "Operations report unavailable"
            logger.warning("%s: %s", error, type(exc).__name__)
            try:
                run_report.terminal("failed", failure=operations_failure_details(result, aborted=abort_outcome is not None))
            except run_report.RunReportError as report_error:
                logger.warning("Operations failure report deferred: %s", report_error.code)
                return AGENT_EXIT_RETRYABLE
            update_invocation_status(message_id, arrived_at, "failed", error_message=error)
            _delete_message(queue_url, region, receipt_handle)
            return 1
        except run_report.RunReportError as exc:
            logger.warning("Operations terminal report deferred: %s", exc.code)
            return AGENT_EXIT_RETRYABLE

    # Issue #4186 (Phase 1): persist the SDK session id the Node worker
    # captured, so the identifier outlives the process that created it.
    # Deliberately before the terminal handlers, which overwrite the status but
    # not this field. Observability only — nothing resumes from it yet.
    _record_session_id(message_id, arrived_at)

    # The own-run credential is still live here; terminal status invalidates it.
    review_note = review_delivery.finish(reviewed_head_sha=reviewed_head_sha) if review_delivery and abort_outcome is None else ""
    if review_note:
        logger.info("%s", review_note)
    review_options = {"review_note": review_note} if review_note else {}

    # Issue #3963: an operator's abort is resolved BEFORE the exit-code branch
    # below, and the ordering is the requirement rather than a tidiness choice.
    # A cancelled run does not exit 0 — the Node worker's typed cancellation
    # propagates and the process ends non-zero — so leaving this until afterwards
    # would post a "failed with exit code N" comment for a run an operator stopped
    # on purpose, and `_handle_failure`'s status write would already have landed by
    # the time anything could correct it. One terminal handler runs, never two.
    if result.returncode != 0 and abort_outcome is None:
        from lib.codex_failure import failure_summary

        error = failure_summary(result).replace("Codex reviewer", f"Agent {persona}", 1)
        logger.error("%s", error)

    # Only meaningful when `abort_outcome` is set; `_handle_abort` assigns the real
    # value. Defaulted to False so a future edit that reads it on a non-abort path
    # errs toward "not proven durable" rather than toward a silent claim.
    abort_terminal_persisted = False

    # GitHub's clipped display is separate from the readable explanation archive.
    # Read outside the check-run block so archival remains independent of finalize.
    final_text, transcript_text = _read_run_reports()
    transcript_text = _with_worker_exit_observation(transcript_text, result.returncode)
    if review_note:
        final_text = _join_notes(final_text or "", review_note)
        transcript_text = _join_notes(transcript_text or "", review_note)

    # Own-run artifact writes require a live execution. Archive and attach its
    # server-derived key before a terminal handler ends that authority. Staging
    # metadata does not select the outcome; the handler below still owns it.
    transcript_key = _upload_transcript_to_s3(
        transcript_text, repo, issue, message_id, arrived_at, persona
    )
    if transcript_key:
        update_invocation_status(
            message_id, arrived_at, "in_progress", transcript_key=transcript_key
        )

    # Step 11/12: Post-agent actions
    if abort_outcome is not None:
        exit_code, abort_terminal_persisted = _handle_abort(
            repo, issue, persona, message_id, arrived_at, abort_outcome, check_run_url,
            **review_options
        )
    elif result.returncode == 0:
        exit_code = _handle_success(
            repo, issue, branch_name, persona, message_id, arrived_at, check_run_url,
            review_only=review_delivery is not None, **review_options
        )
    else:
        from lib.codex_failure import budget_stop_reason

        # Native Codex developers do not run agent-worker.ts, so they never
        # write its budget metadata. Select the spend-cap outcome BEFORE the
        # first terminal write: protected authority cannot change failed into
        # budget_stopped afterward, and failed would permit an engine retry.
        budget_reason = budget_stop_reason(result) if runtime == "codex" else None
        exit_code = _handle_failure(
            repo, issue, persona, message_id, arrived_at, result.returncode, check_run_url,
            failure_error=error, stop_reason=budget_reason, **review_options
        )

    # Finalize the Check Run (best-effort — must NOT affect pod exit code)
    if check_run_id is not None:
        try:
            if abort_outcome is not None:
                # Checked ahead of the exit code, which is 0 for an abort (see
                # `_handle_abort`): a run an operator stopped must not display a
                # green check. `cancelled` is GitHub's own vocabulary for exactly
                # this — deliberately stopped, neither passed nor failed — so the
                # Checks tab agrees with the `aborted` status the row now carries.
                cr_conclusion = "cancelled"
                cr_title = f"Agent {persona} was aborted"
                cr_summary = f"Agent `{persona}` was aborted by an operator on issue #{issue}."
                if abort_outcome.get("reason"):
                    # Operator text, already bounded on both sides of the bridge.
                    cr_summary += f"\n\nReason given: {abort_outcome['reason']}"
            elif exit_code == 0:
                cr_conclusion = "success"
                cr_title = f"Agent {persona} completed successfully"
                cr_summary = f"Agent `{persona}` finished processing issue #{issue}."
            else:
                cr_conclusion = "failure"
                cr_title = f"Agent {persona} failed (exit {result.returncode})"
                cr_summary = (
                    f"Agent `{persona}` exited with code {result.returncode} on issue #{issue}."
                )

            # Resolve PR URL (if agent created one on the branch) and include it
            # as details_url so the Check Run links directly to the PR.
            pr_url: str | None = None
            try:
                pr_result = run_cmd(
                    ["gh", "pr", "view", branch_name, "-R", repo, "--json", "url", "--jq", ".url"],
                    env={**os.environ},
                )
                pr_url = pr_result.stdout.strip() or None
            except Exception:
                pass  # PR may not exist yet; non-fatal

            cr_output: dict = {"title": cr_title, "summary": cr_summary}
            if final_text:
                # GitHub hard limit for output.text is 65,535 chars
                cr_output["text"] = final_text[:65535]

            update_kwargs: dict = dict(
                repo=repo,
                check_run_id=check_run_id,
                token=token,
                status="completed",
                conclusion=cr_conclusion,
                output=cr_output,
            )
            if pr_url:
                update_kwargs["details_url"] = pr_url
                logger.info("Attaching PR URL to check run: %s", pr_url)

            update_check_run(**update_kwargs)
        except Exception as exc:
            logger.warning("Failed to finalize check run (non-fatal): %s", exc)

    # Issue #4187: a run the gateway stopped on a spend cap is neither a success
    # nor a crash, so it gets its own terminal status and a reason. Resolved
    # BEFORE the write below because that write is unconditional: it would
    # otherwise overwrite `budget_stopped` with a plain `failed` (the exit code is
    # non-zero either way) and the distinction would be lost again one line after
    # being made.
    stop_reason = _budget_stop_reason(_read_result_metadata())

    # Preserve the existing spend-cap classification path. Transcript metadata
    # was staged before the terminal handler and needs no later status write.
    if stop_reason:
        if abort_outcome is not None:
            # Issue #3963: resolved first, for the same reason `budget_stopped` is —
            # this write is unconditional, and `exit_code` is 0 for an abort, so
            # without this branch it would overwrite the `aborted` status with
            # `complete` a few lines after `_handle_abort` established it. The
            # distinction the operator needs would be destroyed by the transcript
            # write, which is a field update that has no business changing an
            # outcome. The reason is re-asserted rather than dropped, so the row
            # does not end up aborted with no explanation.
            terminal_status = "aborted"
            stop_reason = stop_reason or "operator_aborted"
        elif stop_reason:
            terminal_status = "budget_stopped"
        else:
            terminal_status = "complete" if exit_code == 0 else "failed"
        update_invocation_status(
            message_id,
            arrived_at,
            terminal_status,
            stop_reason=stop_reason,
        )

    # Step 13: Delete the SQS message on ANY terminal exit — success or failure.
    #
    # Rationale: once the pod has reached _handle_success or _handle_failure,
    # it has already posted a comment to GitHub reporting the outcome. The
    # run is terminal. Leaving the message invisible for retry causes two
    # real problems:
    #   1. Head-of-line blocking — the FIFO group (tenant#repo#issue) is
    #      locked for the visibility timeout, blocking subsequent triggers
    #      on the same issue.
    #   2. Pointless retries — the retry runs identically to the first
    #      attempt and posts the same failure comment, spamming the issue.
    #
    # Retries belong at a higher level (human re-labeling or manually calling
    # the webhook) where the operator has had a chance to fix the cause.
    # DLQ now captures the cases where the pod dies WITHOUT reaching this
    # code path (OOM, node eviction, unhandled exception before this line).
    #
    # Issue #4369: with ONE exception. The reasoning above assumes a retry would
    # run identically to the first attempt, which is true for a bad prompt or a
    # code bug — but not for an expired GitHub installation token. There the retry
    # differs in exactly the way that matters (a fresh pod mints a fresh token),
    # and the first attempt produced nothing at all: no commits, no PR, no useful
    # failure comment. Acking that is losing the task. AGENT_EXIT_RETRYABLE is the
    # worker's way of saying so, so we leave the message for redelivery.
    if not _should_ack_message(exit_code):
        logger.warning(
            "Worker requested retry (exit_code=%d) — leaving SQS message for "
            "redelivery after the visibility timeout",
            exit_code,
        )
        return exit_code

    if run_report.enabled():
        try:
            # Issue #3963: an abort reports the engine's `failed`, not `complete`,
            # even though `exit_code` is 0. The engine's terminal vocabulary is
            # binary and the load-bearing fact for it is whether the story was
            # delivered — an aborted run delivered nothing. `complete` would
            # advance a workflow on work an operator deliberately stopped, which is
            # the one direction that cannot be undone from here; `failed` merely
            # understates *why* it did not finish, and the invocation row carries
            # `aborted` with its reason for anyone asking that question. Spooling
            # is kept for the same reason it applies to a failure: the undelivered
            # material stays recoverable.
            aborted = abort_outcome is not None
            if exit_code != 0 or aborted:
                from lib.codex_failure import failure_details

                run_report.spool_undelivered_failure(failure=failure_details(result, aborted=aborted))
                run_report.terminal("failed", failure=failure_details(result, aborted=aborted))
            else:
                run_report.terminal("complete")
        except run_report.RunReportError as exc:
            logger.warning("Engine terminal report deferred: %s", exc.code)
            return AGENT_EXIT_RETRYABLE

    if use_completion_receipt:
        try:
            record_delivery_completed(envelope)
        except InvocationCompletionError as exc:
            logger.error("AIDLC acknowledgement deferred: %s", exc)
            return AGENT_EXIT_RETRYABLE

    # Issue #3963: an aborted run's acknowledgement is *confirmed*, and its outcome
    # is reported honestly. The path below deliberately swallows a delete failure —
    # the work is already on GitHub and a redelivery would only re-post the same
    # comment — but an abort inverts that reasoning. The message still being on the
    # queue means the run an operator just stopped is due to start again, which is
    # the single thing the abort was issued to prevent. So the delete is retried
    # within a bound, and an unconfirmed acknowledgement does not report success:
    # AGENT_EXIT_RETRYABLE says "this pod did not finish handling the message", and
    # the redelivery it invites is refused by the completion guard — but only when
    # the terminal `aborted` row actually landed, which is why `_handle_abort`
    # reports whether it did instead of leaving that assumed (#3963 finding 3). The
    # operator-facing outcome (comment, status, check conclusion) is already in
    # place either way.
    if abort_outcome is not None:
        return _finalize_abort_acknowledgement(
            queue_url=queue_url,
            region=region,
            receipt_handle=receipt_handle,
            exit_code=exit_code,
            terminal_persisted=abort_terminal_persisted,
            # Passed so a terminal row lost earlier can be repaired once the
            # acknowledgement is confirmed (#3963 finding 3). The summary is rebuilt
            # from the same persona the original write used, so a repaired row is
            # identical to the one `_handle_abort` intended rather than a second,
            # differently-worded outcome.
            message_id=message_id,
            arrived_at=arrived_at,
            summary=f"Agent `{persona}` was aborted by an operator.",
        )

    try:
        _delete_message(queue_url, region, receipt_handle)
        logger.info("SQS message acked and deleted (exit_code=%d)", exit_code)
    except Exception as exc:
        logger.error("Failed to delete SQS message: %s", exc)
        # Don't fail the pod — agent work already committed to GitHub

    return exit_code


SIGV4_PROXY_SCRIPT = "/app/dist/sigv4-proxy.js"
SIGV4_PROXY_HEALTH_TIMEOUT = 10  # seconds to wait for proxy health


def _start_sigv4_proxy(env: dict, tenant_id: str) -> subprocess.Popen | None:
    """Start the sigv4-proxy subprocess and wait for it to become healthy.

    Returns the Popen object on success, None on failure.
    The proxy listens on 127.0.0.1:SIGV4_PROXY_PORT and re-signs requests
    for the gateway API Gateway using execute-api SigV4.
    """
    import time
    import urllib.request
    import urllib.error

    proxy_target = env.get("SIGV4_PROXY_TARGET", "")
    proxy_port = env.get("SIGV4_PROXY_PORT", "9090")

    if not proxy_target:
        logger.error("SIGV4_PROXY_TARGET not set; cannot start sigv4-proxy")
        return None

    if not Path(SIGV4_PROXY_SCRIPT).exists():
        logger.error("sigv4-proxy script not found at %s", SIGV4_PROXY_SCRIPT)
        return None

    proxy_env = env.copy()
    proxy_env["SIGV4_PROXY_TARGET"] = proxy_target
    proxy_env["SIGV4_PROXY_PORT"] = proxy_port
    proxy_env["TENANT_ID"] = tenant_id
    # Issue #1616: Pass run identity to proxy for per-run cost traceability
    proxy_env["ADP_MESSAGE_ID"] = os.environ.get("ADP_MESSAGE_ID", "")
    proxy_env["ADP_CORRELATION_ID"] = os.environ.get("ADP_CORRELATION_ID", "")

    try:
        proc = subprocess.Popen(
            ["node", SIGV4_PROXY_SCRIPT],
            env=proxy_env,
            # No reader drains a private pipe after the health check. Inherit
            # the worker log stream so long runs cannot fill that pipe and hide
            # proxy errors or accumulate buffered output in the child.
            stdout=None,
            stderr=subprocess.STDOUT,
        )
    except Exception as exc:
        logger.error("Failed to spawn sigv4-proxy: %s", exc)
        return None

    # Wait for health check
    health_url = f"http://127.0.0.1:{proxy_port}/__health"
    deadline = time.monotonic() + SIGV4_PROXY_HEALTH_TIMEOUT
    while time.monotonic() < deadline:
        # Check the process hasn't crashed
        if proc.poll() is not None:
            logger.error("sigv4-proxy exited prematurely (code=%d)", proc.returncode)
            return None
        try:
            resp = urllib.request.urlopen(health_url, timeout=1)
            if resp.status == 200:
                logger.info(
                    "[sigv4-proxy] healthy on port %s, target=%s",
                    proxy_port,
                    proxy_target,
                )
                return proc
        except (urllib.error.URLError, OSError):
            pass
        time.sleep(0.3)  # nosemgrep: arbitrary-sleep

    # Timeout — kill and return None
    logger.error("sigv4-proxy health check timed out after %ds", SIGV4_PROXY_HEALTH_TIMEOUT)
    proc.terminate()
    try:
        proc.wait(timeout=3)
    except subprocess.TimeoutExpired:
        proc.kill()
    return None


def _stop_sigv4_proxy(proc: subprocess.Popen) -> None:
    """Gracefully stop the sigv4-proxy subprocess."""
    if proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=2)
    logger.info("sigv4-proxy stopped (exit=%s)", proc.returncode)


def _fetch_assumed_aws_credentials(
    *, user_id: str, agent_id: str, task_id: str, label: str | None = None
) -> dict:
    """Get short-lived AWS credentials via the gateway's assume-role endpoint.

    Calls POST /internal/v1/credential-assume-role with service="aws". The
    gateway resolves the user's aws_role credential, performs STS AssumeRole
    server-side with session tagging, and returns ready-to-use temp creds.

    Preferred over the raw-read path because credential-assume-role isn't
    gated by the `vault_raw_read_enabled` feature flag (default off).

    Args:
        user_id: Platform user_id of the acting user.
        agent_id: Agent persona identifier.
        task_id: Unique task/run identifier.
        label: Optional credential label targeting a specific linked account
            (issue #3574). When non-None, the gateway's CredentialResolver
            adds a WHERE label=:label filter WITHIN the authorized user's vault.

    Returns:
        Dict with {profile_name, access_key_id, secret_access_key,
        session_token, expiration, region, provenance_id}.

    Raises:
        GatewayCredentialError: If the gateway call fails.
        ValueError: If the user_id is empty (no acting user in envelope).
    """
    if not user_id:
        raise ValueError(
            "Cannot fetch user-scoped AWS credentials: no user_id in envelope. "
            "Ensure the envelope includes actor.user_id."
        )

    gw_client = GatewayCredentialClient()
    if not gw_client.is_configured:
        raise GatewayCredentialError(
            "Gateway credential client not configured. "
            "Set ADP_GATEWAY_ENDPOINT (preferred, uses IRSA/SigV4) "
            "or VAULT_GATEWAY_URL + VAULT_INTERNAL_API_KEY (legacy)."
        )

    return gw_client.assume_role(
        user_id=user_id,
        agent_id=agent_id,
        task_id=task_id,
        service="aws",
        label=label,
        purpose="entrypoint: assume customer AWS role",
    )


def _stage_personas_and_skills() -> None:
    """Copy personas and skills from image into the workspace."""
    if PERSONAS_DIR.exists():
        target = WORK_DIR / ".adp-rules" / "personas"
        target.mkdir(parents=True, exist_ok=True)
        shutil.copytree(PERSONAS_DIR, target, dirs_exist_ok=True)
    if SKILLS_DIR.exists():
        target = WORK_DIR / ".claude" / "skills"
        target.mkdir(parents=True, exist_ok=True)
        shutil.copytree(SKILLS_DIR, target, dirs_exist_ok=True)

    # Image-baked runtime artifacts — never commit them. `.git/info/exclude`
    # is a per-clone gitignore that isn't tracked, so `git add -A` (and the
    # agent's own git-add calls) skip these paths. Tracked files in the
    # customer repo at the same paths keep working — exclude only affects
    # untracked files.
    exclude_file = WORK_DIR / ".git" / "info" / "exclude"
    exclude_file.parent.mkdir(parents=True, exist_ok=True)
    with exclude_file.open("a") as f:
        f.write("\n.adp-rules/\n.claude/skills/\n")


# Path where the Node agent-worker persists SDK result metadata (cost/turns).
# Mirrors CheckRunStreamer's /tmp/adp-check-run-final.md bridge.
RESULT_METADATA_PATH = "/tmp/adp-result-metadata.json"


def _read_result_metadata() -> dict | None:
    """Read the SDK result metadata the Node worker wrote, or None if absent.

    The file contains {subtype, total_cost_usd, num_turns}. Fail-soft: any
    read/parse error returns None (treated as "no signal available").
    """
    try:
        with open(RESULT_METADATA_PATH, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else None
    except Exception:
        return None


# Absolute ceiling on a control token's lifetime (Issue #3960). Applied on top of
# the pod deadline, so raising `agent_pod_deadline_seconds` cannot quietly extend
# how long a leaked credential stays valid.
MAX_CONTROL_TOKEN_TTL_SECONDS = 6 * 60 * 60


def _is_agent_control_enabled() -> bool:
    """Strict, fail-closed read of the worker's own control flag (Issue #3960).

    Only the exact string ``"true"`` enables. Read here rather than inherited from
    any gateway-side decision: the gateway runs an independent reader, and a
    gateway flag that could start a listener in a pod would let one config change
    open a port the ingress NetworkPolicy may not yet cover (revival-design §3).
    """
    return os.environ.get("FEATURE_AGENT_CONTROL_ENABLED", "").strip() == "true"


def _control_port() -> int:
    """The pinned control port. Pinned because the ingress policy names one port.

    Reads ``ADP_CONTROL_PORT`` — the name the ScaledJob template renders from
    ``var.agent_control_port`` (scaledjob.tf) and the same name the Node listener
    reads (agent-worker.ts). One name across all three sides is deliberate: an
    earlier revision read ``AGENT_CONTROL_PORT`` here while Terraform injected
    ``ADP_CONTROL_PORT``, so a configured non-default port was silently ignored
    and the pod bound 8770 while the policy allowed the configured port. Nothing
    errors in that state; the listener is simply unreachable.

    Invalid or absent values resolve to the default rather than to an arbitrary
    port: a pod listening on a port the policy does not cover is unreachable, and
    that failure surfaces as a mysterious timeout rather than a config error.
    """
    raw = os.environ.get("ADP_CONTROL_PORT", "").strip()
    if raw.isdigit() and 0 < int(raw) < 65536:
        return int(raw)
    return 8770


def _setup_agent_control(
    agent_env: dict,
    message_id: str,
    arrived_at: str,
) -> bool:
    """Mint a per-run control token and register this pod's control endpoint.

    Issue #3960. Returns True when the run's control channel is registered and the
    child env carries what the listener needs to start.

    **The token is minted here, in the pod, and never travels inbound.** It is
    generated with ``secrets.token_urlsafe`` (a CSPRNG — never ``random``), handed
    to the Node worker through its env, and written to the invocation row so the
    gateway can present it. No component outside this pod chooses it, so a
    compromised gateway cannot pick a token for a pod, and a token cannot be
    reused across runs.

    **Registration precedes the listener, and both are gated on the flag.** When
    the flag is off, nothing is minted, nothing is written and no port is
    advertised — the row is byte-identical to a run without this feature (FR-1.1).

    A verified absolute Kubernetes deadline bounds the token when available.
    The configured TTL alone is only a duration cap; registration occurs after
    bootstrap and cannot establish when the Job started. Without lifecycle
    evidence the read channel remains usable, while pause remains unavailable.

    **The generation is assigned by the invocation row, not read from config.**
    ``register_control_endpoint`` returns it from an atomic increment, so a retry
    pod for the same message gets a strictly higher number than the attempt it
    replaces and the listener's generation check has something real to compare.

    Fail-soft but *loud*: any failure returns False, is logged, and leaves control
    unavailable. Control is an observability/intervention add-on; it must never
    abort the run it is attached to. What it must not do is fail silently, since
    the UI would then offer a channel that does not exist (FR-1.12, NFR-10).
    """
    if not (_is_agent_control_enabled() or os.environ.get("FEATURE_AGENT_EXPLANATIONS_ENABLED") == "true"):
        logger.info("Agent control disabled (FEATURE_AGENT_CONTROL_ENABLED not 'true')")
        return False

    # The pod IP arrives via the downwardAPI. Absent means the deployment did not
    # project it — treated as a hard stop, never as a licence to bind every
    # interface, which is the whole point of the explicit-bind requirement.
    pod_ip = os.environ.get("POD_IP", "").strip()
    if not pod_ip:
        logger.error(
            "Agent control enabled but POD_IP is not set — control unavailable. "
            "The scaledjob must project status.podIP via the downwardAPI."
        )
        return False

    try:
        # 32 bytes of CSPRNG entropy. `secrets`, not `random`: `random` is
        # deterministic from its seed and is not a credential source.
        token = secrets.token_urlsafe(32)
        port = _control_port()

        # Bootstrap receives the absolute Kubernetes lifetime from the gateway.
        # A TTL minted after clone does not establish when a Job began. Missing
        # lifecycle evidence leaves reads available but disables worker pause.
        expiry = time.time() + _control_token_ttl_seconds()
        try:
            deadline = datetime.fromisoformat(
                agent_env.get("ADP_POD_DEADLINE_AT", "").replace("Z", "+00:00")
            )
            if deadline.tzinfo is not None and deadline.timestamp() > time.time():
                expiry = min(expiry, deadline.timestamp())
        except (ValueError, TypeError):
            pass
        expires_at = time.strftime(
            "%Y-%m-%dT%H:%M:%SZ",
            time.gmtime(expiry),
        )

        # The generation comes back from the write. It is not computed here: see
        # register_control_endpoint for why the row is the only source that
        # actually differs between attempts.
        generation = register_control_endpoint(
            message_id,
            arrived_at,
            address=pod_ip,
            port=port,
            token=token,
            token_expires_at=expires_at,
        )
        if generation is None:
            # Deliberately does NOT start the listener. An unregistered listener is
            # an open port nothing can reach through the policy and nothing knows
            # the token for: pure attack surface with no capability.
            logger.error(
                "Control endpoint registration failed — not starting listener "
                "(control_registration_failed)"
            )
            return False

        # Child env only. os.environ is untouched so the token does not leak into
        # any other subprocess this entrypoint spawns (gh, git, the sigv4 proxy).
        agent_env["ADP_CONTROL_TOKEN"] = token
        agent_env["ADP_CONTROL_TOKEN_EXPIRES_AT"] = expires_at
        agent_env["ADP_CONTROL_PORT"] = str(port)
        agent_env["ADP_CONTROL_BIND_ADDRESS"] = pod_ip
        agent_env["ADP_CONTROL_GENERATION"] = str(generation)

        # Issue #5028: the listener's own identity and the keys it verifies the
        # gateway's command authorization with.
        #
        # `ADP_MESSAGE_ID` is this run's id. It is trusted *here* in a way it is
        # deliberately not trusted at the gateway: the gateway must not believe a
        # worker's claim about which run it is, but a worker comparing an envelope's
        # target against its own id only ever narrows what it will accept. A
        # rewritten value makes this pod refuse commands meant for it, which is a
        # self-inflicted denial of service and not an escalation.
        #
        # The keys are public verification keys, passed through verbatim. There is
        # no signing key in this environment and no code in the agent that would
        # use one — see control-envelope.ts.
        agent_env["ADP_CONTROL_RUN_ID"] = message_id
        envelope_keys = os.environ.get("ADP_CONTROL_ENVELOPE_KEYS", "").strip()
        envelope_keys_file = os.environ.get("ADP_CONTROL_ENVELOPE_KEYS_FILE", "").strip()
        if envelope_keys_file:
            agent_env["ADP_CONTROL_ENVELOPE_KEYS_FILE"] = envelope_keys_file
        if envelope_keys:
            agent_env["ADP_CONTROL_ENVELOPE_KEYS"] = envelope_keys
        elif not envelope_keys_file:
            # Not fatal: no verb is implemented yet, so a pod with no key is the
            # normal state today and refusing to start control here would remove
            # the read paths for no benefit. The listener fails closed on its own
            # when a command needs authorization it cannot check.
            logger.info(
                "No ADP_CONTROL_ENVELOPE_KEYS provided — live-control commands will be refused "
                "(read paths unaffected)"
            )

        # Armed only after the write succeeded, so there is no path where a
        # teardown is scheduled for a registration that never happened.
        _install_control_teardown_guard(message_id, arrived_at)

        # Kept for the abort resolver, which runs long after this function and
        # cannot re-derive the generation: the value came from the row's atomic
        # increment and re-reading the row would return whatever a concurrent
        # attempt has since incremented it to (#3963).
        global _registered_control_generation
        _registered_control_generation = generation

        if os.environ.get("ADP_AGENT_AUTHORITY_ENABLED", "false").lower() == "true":
            from lib.control_renewal import ControlRenewal

            global _control_renewal_session
            _control_renewal_session = ControlRenewal(
                run_id=message_id,
                generation=generation,
                token=token,
                expires_at=expires_at,
            )
            _control_renewal_session.start()
            agent_env["ADP_CONTROL_CREDENTIAL_FILE"] = str(_control_renewal_session.path)

        logger.info(
            "Agent control registered: port=%d generation=%d expires_at=%s",
            port,
            generation,
            expires_at,
        )
        return True
    except Exception as exc:
        logger.error("Agent control setup failed (control unavailable): %s", exc)
        return False


def _control_token_ttl_seconds() -> int:
    """Configured duration cap, not evidence of an absolute workload deadline.

    The verified Kubernetes deadline is applied separately during registration
    and by the worker pause gate. Never add this duration to registration time
    and treat that result as the Job's lifetime.
    """
    raw = os.environ.get("ADP_POD_DEADLINE_SECONDS", "").strip()
    if raw.isdigit() and int(raw) > 0:
        return min(int(raw), MAX_CONTROL_TOKEN_TTL_SECONDS)
    return MAX_CONTROL_TOKEN_TTL_SECONDS


# Registered control channel awaiting teardown, or None. Module-level because the
# backstops that consume it — an atexit hook and a SIGTERM handler — cannot be
# passed arguments (Issue #3960).
_pending_control_teardown: tuple[str, str] | None = None
_control_renewal_session = None

# The control generation this process was assigned, from the invocation row's own
# atomic increment (#3963). Module-level for the same reason as the teardown key:
# the abort resolver runs after the agent process is gone and needs the value the
# registration returned, and it must not be derivable from anything the agent can
# write. `None` until a registration succeeds — and a run with no registration has
# no generation for a sentinel to be bound to, so the abort path declines.
_registered_control_generation: int | None = None


def _install_control_teardown_guard(message_id: str, arrived_at: str) -> None:
    """Arrange for the control credential to be revoked however this pod ends.

    The normal path calls :func:`_teardown_agent_control` right after the agent
    process exits, which is where teardown *should* happen — as early as possible.
    This guard exists for the paths that never reach that line:

    * an exception anywhere in the post-agent handling (PR creation, check-run
      finalisation, S3 upload — all of which make network calls that can raise),
    * ``activeDeadlineSeconds`` expiring, which is a SIGTERM from Kubernetes,
    * a node drain or eviction, likewise SIGTERM.

    Without it, those endings leave a live token and a pod IP on the row. That is
    the dangerous residue: pod IPs get reused, so a stale address eventually names
    somebody else's pod, and the token stays valid until its expiry. The gateway
    defends independently (it refuses terminal runs and checks expiry), but a
    credential should not depend on a second component declining to use it.

    SIGTERM is handled rather than left to the default so the revocation happens
    inside the grace period; the handler then re-raises the signal with the default
    disposition so the exit status and observable behaviour are unchanged.
    """
    global _pending_control_teardown
    _pending_control_teardown = (message_id, arrived_at)

    atexit.register(_revoke_pending_control)
    try:
        signal.signal(signal.SIGTERM, _control_sigterm_handler)
    except (ValueError, OSError) as exc:
        # Only possible off the main thread. Not fatal: atexit still covers the
        # exception paths, and control is an add-on that must never break a run.
        logger.warning("Could not install control teardown signal handler: %s", exc)


def _control_sigterm_handler(signum, _frame) -> None:
    """Revoke the control credential, then die exactly as SIGTERM would have."""
    _revoke_pending_control()
    signal.signal(signum, signal.SIG_DFL)
    os.kill(os.getpid(), signum)


def _revoke_pending_control() -> None:
    """Idempotent backstop: clear the control record if it has not been cleared.

    Idempotent by clearing the pending key first, so the normal-path call, the
    atexit hook and a SIGTERM arriving mid-teardown cannot produce a second write.
    """
    global _pending_control_teardown, _control_renewal_session
    renewal, _control_renewal_session = _control_renewal_session, None
    if renewal is not None:
        renewal.close()
    pending, _pending_control_teardown = _pending_control_teardown, None
    if pending is None:
        return
    try:
        clear_control_endpoint(*pending)
    except Exception as exc:
        logger.warning("Control endpoint teardown failed (non-fatal): %s", exc)


def _teardown_agent_control(message_id: str, arrived_at: str, was_registered: bool) -> None:
    """Remove the control token and address at terminal teardown.

    Skipped entirely when registration never happened, so a flag-off run performs
    no control writes at all — including no deletes, which would otherwise be an
    observable difference from a run predating the feature.
    """
    if not was_registered:
        return
    _revoke_pending_control()


def _record_session_id(message_id: str, arrived_at: str) -> str | None:
    """Record the SDK session id on the invocation row (issue #4186, Phase 1).

    The Node worker captures the session id mid-stream and writes it to
    RESULT_METADATA_PATH; this reads it back and persists it to DynamoDB. The
    handover goes through the file rather than an env var because the DDB row
    key is (event_id=message_id, arrived_at) and ``arrived_at`` never reaches
    the Node process — so Python has to own the write, and keeping it here also
    keeps a single DDB writer.

    Observability only. Nothing reads this field to resume a run: the resume
    branch is Phase 3 and is not implemented. Writing it changes no run
    outcome.

    Status is re-asserted as ``in_progress`` because that is the row's current
    value at this point (set before the agent exec) — this call must add a
    field, never move the status. The terminal handlers that run after this set
    the real terminal status.

    Returns the session id written, or None if there was nothing to write.

    Fail-soft twice over: update_invocation_status already logs rather than
    raising, and this wraps it anyway. This runs after a completed agent exec
    but before the terminal handlers post their outcome, so an exception here
    would turn a successful run into a failed pod — over a field that is purely
    observational.
    """
    try:
        meta = _read_result_metadata()
        session_id = (meta or {}).get("session_id")
        if not isinstance(session_id, str) or not session_id:
            logger.debug("No SDK session id in result metadata; skipping session_id write")
            return None

        update_invocation_status(
            message_id,
            arrived_at,
            "in_progress",
            session_id=session_id,
        )
        logger.info("Recorded SDK session id on invocation row: %s", session_id)
        return session_id
    except Exception as exc:
        logger.warning("Failed to record SDK session id (non-fatal): %s", exc)
        return None


def _resolve_abort_outcome(message_id: str, was_registered: bool) -> dict | None:
    """The authorized abort this run stopped for, or ``None`` — Issue #3963 (S4).

    Two questions, asked in this order, because they fail differently:

    1. :func:`read_abort_sentinel` — is there a well-formed sentinel bound to this
       run and this control generation? A stale file from a superseded attempt, a
       torn write, or a document from another run all answer no.
    2. :func:`verify_abort_authorization` — did the *gateway* authorize it? Every
       field in the sentinel is self-asserted: the agent runs with a ``Bash`` tool,
       so any code in the pod can write that file. The envelope it carries is an
       Ed25519 token signed with a key that exists only in the gateway, which makes
       it the one artifact here that could not have been produced from inside the
       pod.

    Both must pass. Honouring step 1 alone would mean this function could be made
    to return an abort by a shell command, and what follows a `True` here is a
    deleted queue message and an operator told a crash was a deliberate stop.

    Returns ``None`` whenever anything is missing or unproven, which the caller
    treats as "classify by exit code" — the behaviour that predates this story.
    Never raises: it runs during teardown, where an escaping exception would cost
    the acknowledgement and strand the message.

    Skipped entirely when control was never registered. A flag-off run has no
    generation to bind against, so there is nothing a sentinel could prove.
    """
    if not was_registered:
        return None
    try:
        # This process's own generation, captured by `_setup_agent_control` from
        # the value the invocation row's atomic increment returned. Deliberately
        # not read from the environment: `ADP_CONTROL_GENERATION` is placed only in
        # the *child's* env, and taking it from anywhere the agent can influence
        # would let the pod choose the generation its own sentinel is checked
        # against — which is the staleness defence the binding exists to provide.
        generation = _registered_control_generation
        if generation is None:
            return None
        sentinel = read_abort_sentinel(message_id, generation)
        if sentinel is None:
            return None
        if not verify_abort_authorization(
            sentinel, run_id=message_id, generation=int(generation)
        ):
            # Deliberately loud. A sentinel that parsed but could not prove itself
            # is either a bug in the handoff or an attempt to fabricate an abort,
            # and both are worth an operator seeing rather than a silent fallback.
            logger.error(
                "Abort sentinel for run %s is present but not authorized by the gateway; "
                "classifying this run by exit code instead (abort_unauthorized)",
                message_id,
            )
            return None
        # The operator's words, and the only place they enter this process.
        #
        # Derived here, after verification, rather than read from the document:
        # `validate_abort_sentinel` deliberately does not carry the file's own
        # `reason` field through, because that field sits beside the envelope in a
        # file the agent's `Bash` tool can write and is covered by no signature. A
        # real-signature reproduction substituted text there under an otherwise
        # valid envelope and had it attributed to the human who authorized the
        # abort. `authorized_abort_reason` instead parses the reason out of the
        # exact request bytes whose sha256 the envelope signed — bytes
        # `verify_abort_authorization` has just confirmed against `body_digest`.
        #
        # `None` when the operator gave no reason, and then nothing downstream may
        # invent one: every consumer (`_handle_abort`'s comment, the check-run
        # summary) must say nothing about a reason rather than fall back.
        sentinel["reason"] = authorized_abort_reason(sentinel)
        logger.info(
            "Authorized abort recorded for command %s; finalizing as aborted",
            sentinel.get("command_id"),
        )
        return sentinel
    except Exception as exc:  # noqa: BLE001 - teardown path; must never raise
        logger.warning("Could not resolve an abort outcome (non-fatal): %s", exc)
        return None


def _handle_abort(
    repo: str,
    issue: int,
    persona: str,
    message_id: str,
    arrived_at: str,
    sentinel: dict,
    check_run_url: str = "",
    review_note: str = "",
) -> tuple[int, bool]:
    """Report the terminal aborted outcome: one comment, one status.

    Returns ``(exit_code, terminal_persisted)``.

    The exit code is 0. An abort is neither a success nor a crash, but the *pod*
    handled it exactly as asked, and the exit code is what Kubernetes retries on:
    the ScaledJob runs with ``backoffLimit: 2``, so a non-zero exit here would start
    a replacement pod for a run an operator deliberately stopped. The outcome the
    dashboard reads is the ``aborted`` status, not the exit code.

    ``terminal_persisted`` is the second half of the pair because this function used
    to call a fail-soft status writer and then let its caller behave as though a
    durable ``aborted`` row existed (#3963 review finding 3). It does not always
    exist: ``update_invocation_status`` logs and returns on a refused status, an
    absent row, an unavailable transport or a gateway error. That row is the thing
    the legacy completion guard reads to refuse a redelivery, so when it is missing
    AND the queue acknowledgement also fails, nothing on that path stops the stopped
    run from executing again. The caller needs to know which of those two worlds it is
    in, and it can only know by being told whether the write was observed to land.

    On the protected path (``authority_enabled()``) the guard does not run at all —
    ``use_completion_receipt`` requires ``not authority_enabled()`` — and a redelivery
    is refused by ``bind`` instead, because the execution record is ACTIVE and already
    bound. So this return value is load-bearing for the legacy path's rerun safety and
    for *reporting* on both, which is why the row is still repaired after a confirmed
    ack rather than treated as optional once the protected path is in play.

    Note what is deliberately NOT done here: the exit code does not change when the
    write fails. Exiting non-zero would launch the replacement pod this abort exists
    to prevent, so the honest signal travels in the return value instead, and the
    caller decides the acknowledgement policy.

    The reason is the operator's own text, derived from the gateway-signed request
    bytes and already whitespace-collapsed and length-bounded by both sentinel
    halves. It is interpolated into a GitHub comment, so it is used only inside a
    fenced block — an operator reason must not be able to forge markdown structure
    in a comment attributed to the platform.
    """
    reason = sentinel.get("reason")
    summary = f"Agent `{persona}` was aborted by an operator."
    body = summary
    if reason:
        body = f"{summary}\n\n> Reason given:\n> ```\n> {reason}\n> ```"
    _post_comment(repo, issue, message_id, "aborted", _join_notes(body, review_note), check_run_url)
    # The comment is posted first and unconditionally: the operator asked for this
    # and deserves to see it acknowledged even if the row write then fails. A
    # published comment is not a redelivery guard, though, which is why the status
    # result is what travels back rather than the fact that a comment exists.
    terminal_persisted = _persist_abort_terminal_status(message_id, arrived_at, summary)
    if not terminal_persisted:
        logger.error(
            "The aborted run's terminal status did not persist; the completion guard "
            "has nothing to read, so this run's queue acknowledgement must be "
            "confirmed before the abort can be reported as handled"
        )
    return 0, bool(terminal_persisted)


def _persist_abort_terminal_status(message_id: str, arrived_at: str, summary: str) -> bool:
    """Write the terminal ``aborted`` row, retrying a lost write — #3963 finding 3.

    ``update_invocation_status`` is fail-soft: it logs and returns ``False`` on a
    transport error rather than raising. A single call was therefore one transient
    DynamoDB or gateway blip away from an abort with no terminal row, and that row is
    not merely cosmetic — it is what ``is_delivery_completed`` reads to refuse a
    redelivery, and what the dashboard shows an operator who just asked for a stop.

    Retried on the same bounds as the acknowledgement, and for the same reasons: a
    few seconds rides out a transient fault, while unbounded retry would hold the
    FIFO group for the pod's whole lifetime and delay the DeleteMessage that actually
    prevents the rerun. The two together stay comfortably inside the visibility
    timeout.

    Bounded, not guaranteed. A ``False`` return still happens and still matters —
    ``_finalize_abort_acknowledgement`` is what decides the consequence. This narrows
    the window; it does not close it, and nothing downstream should treat it as
    though it had.

    Idempotent by construction: every attempt writes the same terminal status for the
    same row key, so a retry after an ambiguous failure cannot produce a second or
    conflicting outcome.
    """
    for attempt in range(1, ABORT_TERMINAL_WRITE_ATTEMPTS + 1):
        if update_invocation_status(
            message_id,
            arrived_at,
            "aborted",
            summary=summary,
            stop_reason="operator_aborted",
        ):
            if attempt > 1:
                logger.info(
                    "The aborted run's terminal status persisted on attempt %d", attempt
                )
            return True
        logger.warning(
            "Could not persist the aborted run's terminal status (attempt %d/%d)",
            attempt,
            ABORT_TERMINAL_WRITE_ATTEMPTS,
        )
        if attempt < ABORT_TERMINAL_WRITE_ATTEMPTS:
            time.sleep(ABORT_TERMINAL_WRITE_BACKOFF_SECONDS * attempt)
    return False


def _finalize_abort_acknowledgement(
    *,
    queue_url: str,
    region: str,
    receipt_handle: str,
    exit_code: int,
    terminal_persisted: bool,
    message_id: str = "",
    arrived_at: str = "",
    summary: str = "",
) -> int:
    """Acknowledge an aborted run's message and return the pod's exit code.

    Split out of ``main`` so the outcomes below can be tested directly. They are
    otherwise reachable only by driving an entire run, which is why the dangerous one
    went uncovered (#3963 review finding 3).

    ==================  ===========  ===========================================
    terminal row        ack          result
    ==================  ===========  ===========================================
    persisted           confirmed    ``exit_code`` — clean abort
    NOT persisted       confirmed    repaired if possible; clean, or logged stale
    persisted           unconfirmed  retryable; the guard refuses the redelivery
    NOT persisted       unconfirmed  retryable, and logged as unprotected
    ==================  ===========  ===========================================

    The second row is the one review finding 3 named: a successful delete used to be
    reported as a clean abort on its own, which left an operator looking at a
    dashboard that still showed the run as active. A confirmed acknowledgement means
    the run cannot restart; it says nothing about whether the outcome was *reported*,
    and those are two separate requirements. So the terminal row is repaired here,
    after the delete — the ordering root specified, because the delete is what
    establishes that no rerun can follow and therefore what makes it safe to spend
    more time on reporting.

    The last two rows cannot be distinguished by exit code — a non-zero exit summons
    the replacement pod the abort exists to prevent, so both are
    ``AGENT_EXIT_RETRYABLE`` — which is why the distinction is made explicit in the
    log instead.
    """
    if _acknowledge_abort(queue_url, region, receipt_handle):
        # The message is gone, so the stopped run cannot restart: the operator's
        # primary requirement is met and re-queueing would undo it.
        #
        # But "cannot restart" is not "was reported". When the terminal write failed
        # earlier, this is the first moment it is safe to spend more time on it: the
        # delete is confirmed, so a retry here cannot delay the thing that prevents a
        # rerun, and there is no longer a redelivery for a guard to have to refuse.
        # Attempting the repair only in this branch is deliberate — doing it before
        # the delete would trade the rerun guarantee for a reporting improvement.
        if not terminal_persisted and message_id:
            if _persist_abort_terminal_status(message_id, arrived_at, summary):
                logger.info(
                    "The aborted run's terminal status was repaired after its queue "
                    "acknowledgement was confirmed"
                )
            else:
                # Reported rather than escalated. The run is stopped and acknowledged,
                # so exiting non-zero would start a pod that can only pick up an
                # unrelated message — it cannot repair this row. A stale dashboard is
                # a reporting defect with no rerun risk, and it is logged as exactly
                # that so an operator seeing an active-looking aborted run has the
                # explanation.
                logger.error(
                    "The aborted run was stopped and acknowledged, but its terminal "
                    "status could not be persisted or repaired. The run cannot execute "
                    "again; its dashboard row is stale and still shows the pre-abort "
                    "status (message_id=%s)",
                    message_id,
                )
        return exit_code
    if terminal_persisted:
        # The message survives and will redeliver, but the durable `aborted` row was
        # observed to land, so the legacy completion guard reads it and refuses the
        # redelivered work. AGENT_EXIT_RETRYABLE is honest about this pod not having
        # finished handling the message.
        return AGENT_EXIT_RETRYABLE
    # Neither the terminal row nor the acknowledgement landed, so on the legacy path
    # nothing refuses the redelivery — the guard has no `aborted` status to read — and
    # the run an operator stopped is queued to execute again. (On the protected path
    # `bind` refuses it regardless, because the record is ACTIVE and already bound;
    # that is a property of the binding lifecycle, not of this row, so it is not a
    # reason to soften the message.) Say so as loudly as this process can.
    logger.error(
        "Abort finalization is unprotected: the terminal status did not persist AND "
        "the queue acknowledgement is unconfirmed, so the redelivered message has no "
        "terminal row to refuse it. The run may execute again despite being aborted"
    )
    return AGENT_EXIT_RETRYABLE


def _acknowledge_abort(queue_url: str, region: str, receipt_handle: str) -> bool:
    """Delete the aborted run's queue message, and report whether it is confirmed.

    Bounded retry, and a boolean rather than a swallowed exception. The ordinary
    ack path logs a delete failure and returns the exit code anyway, on the
    reasoning that the work is already committed to GitHub — which is fine for a
    run that finished, because a redelivery re-posts a comment and stops. For an
    abort it is not fine: the message is still there, so the run an operator just
    stopped is queued to start again.

    So the caller is told the truth. An unconfirmed acknowledgement is not
    reported as a successful abort, because the one thing an operator needs from an
    abort — that the work does not continue — has not been established. The
    redelivery that follows is refused by ``bind`` on the protected path (an ACTIVE,
    already-bound record admits no second pod) and, on the legacy path, by the
    completion guard reading the ``aborted`` status this run has already written —
    which is why that write's *observed* result is what the caller acts on.

    Attempts are bounded, not indefinite: this runs inside the visibility timeout
    and a pod that retries forever holds the FIFO group for its whole lifetime.
    """
    for attempt in range(1, ABORT_ACK_ATTEMPTS + 1):
        try:
            _delete_message(queue_url, region, receipt_handle)
            logger.info("Aborted run's SQS message acked and deleted (attempt %d)", attempt)
            return True
        except Exception as exc:
            logger.warning(
                "Could not acknowledge the aborted run's SQS message (attempt %d/%d): %s",
                attempt,
                ABORT_ACK_ATTEMPTS,
                exc,
            )
            if attempt < ABORT_ACK_ATTEMPTS:
                time.sleep(ABORT_ACK_BACKOFF_SECONDS * attempt)
    # Deliberately does NOT claim the row is terminal. This function does not know
    # whether the terminal write landed — only the caller holds `terminal_persisted` —
    # and the previous wording asserted it unconditionally, which read as reassurance
    # in exactly the case (write failed AND ack failed) where it was untrue. The
    # caller's branch says which world this is.
    logger.error(
        "Abort acknowledgement unconfirmed after %d attempts — the message may redeliver",
        ABORT_ACK_ATTEMPTS,
    )
    return False


def _should_ack_message(worker_exit_code: int) -> bool:
    """Should the SQS message be deleted for a worker that exited with this code?

    True for every terminal outcome (issue #2117's deliberate ack-on-failure: the
    pod already reported the outcome to GitHub, and leaving the message invisible
    causes head-of-line blocking on the FIFO group plus duplicate failure comments).

    False only for AGENT_EXIT_RETRYABLE (issue #4369). That reasoning assumes a
    retry would behave identically to the first attempt — true for a bad prompt or
    a code bug, false for an expired GitHub installation token, where a fresh pod
    mints a fresh token and the first attempt produced nothing at all (no commits,
    no PR). Acking that loses the task outright, which is strictly worse than the
    bug being fixed, so the message is left to redeliver when its visibility
    timeout lapses (bounded by the queue's maxReceiveCount before the DLQ).
    """
    return worker_exit_code != AGENT_EXIT_RETRYABLE


def _budget_stop_reason(meta: dict | None) -> str | None:
    """Return the spend-cap stop reason from SDK metadata, or None (issue #4187).

    The Node worker records ``budget_stopped`` when the gateway refuses a model
    call with a 402 naming an exhausted cap. Reading it here is what turns that
    into an operator-visible outcome: without it the run lands as a generic
    ``failed`` with an HTTP error in the transcript, which reads as a platform
    bug rather than the cap doing its job.

    Fail-soft, like every other reader of this file: anything unexpected returns
    None and the existing success/failure classification stands.
    """
    if not meta or not meta.get("budget_stopped"):
        return None
    reason = meta.get("stop_reason")
    # A static enum, rendered as prose by the UI — same contract as skip_reason.
    return str(reason) if reason else "budget_cap_exceeded"


def _is_zero_token_failure(meta: dict | None) -> bool:
    """True when the SDK result signature indicates the model call never ran.

    A genuine "no changes needed" verdict costs >0 tokens (the model must read
    the issue to decide), so a run that burned $0.0000 across a single turn is a
    reliable discriminator for an infrastructure failure — Bedrock model access
    / agent registry / sigv4 chain — that the SDK swallowed and returned
    gracefully (issue #2883). Requires BOTH cost==0 AND turns<=1; if either
    field is missing we cannot conclude failure and return False (fail open to
    the existing success path — no regression on partial failures).
    """
    if not meta:
        return False
    cost = meta.get("total_cost_usd")
    turns = meta.get("num_turns")
    if cost is None or turns is None:
        return False
    try:
        return float(cost) == 0.0 and int(turns) <= 1
    except (TypeError, ValueError):
        return False


def _register_authored_draft(persona: str, issue: int) -> str:
    """Register the run's loop proposal with the engine; return a comment section.

    Issue #4528. Runs only for the authoring personas, and only after Step 11 has
    pushed the branch — the committed markdown is the source of truth, and the
    engine draft is a view of it, so the artifacts must be safe on the remote
    before anything tries to turn them into engine state.

    Earlier inception stages return no note. Final emission failures propagate to
    the completion handler, which retains the branch and reports incomplete work.
    """
    if persona not in PERSONAS_REGISTERING_DRAFTS:
        return ""
    return required_draft_registration_note(work_dir=WORK_DIR, issue=issue)


def _register_authored_amendment(persona: str) -> str:
    """File the run's authored plan amendment with the engine; return a comment section.

    Issue #4529, the amendment counterpart of `_register_authored_draft`, and separate
    from it because the two are not alternatives: a new-flow proposal and an amendment
    are different artifacts on different routes with different authorization, and a run
    commissioned to amend emits the amendment while emitting no `proposal.json` at all.

    Gated on the same persona set and ordered after the branch push for the same reason.
    Takes no ids: `amendment_registration_note` reads the assignment from the env the
    bootstrap exported out of the dispatch envelope, so this path cannot aim a
    registration at a flow the server did not commission it for.

    Fail-soft with no error handling here — the note never raises and returns "" when
    this run was not commissioned to amend anything, which is every other run.
    """
    if persona not in PERSONAS_REGISTERING_DRAFTS:
        return ""
    return amendment_registration_note(work_dir=WORK_DIR)


def _join_notes(summary: str, *notes: str) -> str:
    """Append whichever fail-soft notes were produced to the closing comment.

    Each note is "" when it does not apply, so an unchanged path posts a byte-for-byte
    unchanged comment. Kept as one helper because both PR paths append the same two
    notes, and drifting them apart is how one path silently stops reporting.
    """
    return "\n\n".join([summary, *(note for note in notes if note)])


def _outcome_report_link(meta: dict | None, repo: str, issue: int) -> str:
    """Reference the worker's single outcome report without trusting arbitrary URLs."""
    url = (meta or {}).get("outcome_comment_url")
    prefix = f"https://github.com/{repo}/issues/{issue}#issuecomment-"
    if isinstance(url, str) and url.startswith(prefix) and url[len(prefix) :].isdigit():
        return f"\n\n[Outcome, remaining work and next action]({url})."
    return ""


def _developer_pr_ready_for_review(repo: str, branch: str) -> bool:
    """Observe an exact published artifact, never substitute for review or CI."""
    try:
        number = _find_open_pr(repo, branch)
        if not number:
            return False
        head = run_cmd(["git", "rev-parse", "HEAD"], cwd=WORK_DIR).stdout.strip()
        result = run_cmd(
            ["gh", "pr", "view", str(number), "--repo", repo, "--json",
             "state,isDraft,headRefOid,headRefName,isCrossRepository"],
            cwd=WORK_DIR,
        )
        pr = json.loads(result.stdout)
        if not isinstance(pr, dict):
            return False
        return bool(
            re.fullmatch(r"[0-9a-f]{40}", head)
            and pr.get("state") == "OPEN"
            and pr.get("isDraft") is False
            and pr.get("isCrossRepository") is False
            and pr.get("headRefName") == branch
            and pr.get("headRefOid") == head
        )
    except (OSError, ValueError, subprocess.SubprocessError):
        logger.warning("Could not verify a published developer PR for review")
        return False


def _handle_success(
    repo: str,
    issue: int,
    branch: str,
    persona: str,
    message_id: str,
    arrived_at: str,
    check_run_url: str = "",
    review_note: str = "",
    review_only: bool = False,
) -> int:
    """Step 11: Finalize delivery, preserving incomplete developer work separately."""
    if persona in SHARED_CODEX_PERSONAS:
        # Host-verified report delivery never creates or commits a PR as a side effect.
        try:
            metadata = json.loads(Path(RESULT_METADATA_PATH).read_text())
            if metadata.get("codex_persona_report") is not True or metadata.get("session_completed") is not True:
                raise ValueError("missing report receipt")
            if metadata.get("codex_persona_invocation") != message_id:
                raise ValueError("report invocation mismatch")
            if not re.fullmatch(rf"https://github\.com/{re.escape(repo)}/issues/{issue}#issuecomment-[1-9][0-9]*", str(metadata.get("outcome_comment_url", ""))):
                raise ValueError("report destination mismatch")
        except (OSError, ValueError, TypeError):
            update_invocation_status(message_id, arrived_at, "failed", error_message="Codex report delivery was not verified")
            return 1
        if run_report.enabled():
            try:
                run_report.terminal("complete")
            except run_report.RunReportError:
                return AGENT_EXIT_RETRYABLE
        update_invocation_status(message_id, arrived_at, "complete", summary="Codex persona report delivered")
        return 0
    if review_only:
        # The review already names its inspected commit. Auto-committing a report
        # here changes that head and causes an endless fresh-review cycle.
        if run_report.enabled():
            try:
                run_report.terminal("complete")
            except run_report.RunReportError:
                return AGENT_EXIT_RETRYABLE
        update_invocation_status(message_id, arrived_at, "complete", summary="Engine review evidence delivered")
        return 0
    try:
        # Commit any uncommitted changes the agent left behind.
        # (Agents normally commit their own work; this is a safety net.)
        diff = run_cmd(["git", "diff", "--stat"], cwd=WORK_DIR)
        status_out = run_cmd(["git", "status", "--porcelain"], cwd=WORK_DIR)
        has_uncommitted = bool(diff.stdout.strip() or status_out.stdout.strip())

        if persona == "developer":
            from lib.validation import state_dir, verify

            validation_note = "No validation receipts recorded; final-commit checks are unverified."
            can_finalize = not has_uncommitted
            published_review = False
            # Older/non-code runs can have no manifest. Report missing evidence;
            # do not invent checks or infer semantic acceptance from a receipt.
            try:
                git_path = Path(WORK_DIR) / ".git"
                folder = (state_dir(Path(WORK_DIR)) if git_path.is_file()
                          else git_path / "adp-validation")
                manifest = folder / "commands.json"
                if manifest.exists():
                    published_review = not has_uncommitted and _developer_pr_ready_for_review(repo, branch)
                    if published_review:
                        validation_note = "Local validation receipts left for Codex review."
                if manifest.exists() and not published_review:
                    # The SDK tool shell and Python supervisor have different
                    # environments. Inspect the latest actual test evidence here;
                    # the CLI owns environment matching and cache reuse.
                    can_finalize, validation_note = verify(
                        Path(WORK_DIR), strict_environment=False
                    )
            except (OSError, ValueError, subprocess.SubprocessError) as exc:
                can_finalize = False
                validation_note = f"Final-commit validation unavailable: {exc}"
            # Development delivers an artifact for independent review; it does
            # not certify acceptance. An exploratory/host-dependent check must
            # not strand an already published PR before the reviewer can repair
            # it. Only the exact, clean, published head qualifies for this path.
            if has_uncommitted or (not can_finalize and not published_review):
                if has_uncommitted:
                    run_cmd(["git", "add", "-A"], cwd=WORK_DIR)
                    run_cmd(["git", "commit", "-m", f"WIP: unvalidated agent/{persona} work for #{issue}"], cwd=WORK_DIR)
                # A separate ref preserves work without updating an existing ready PR.
                suffix = re.sub(r"[^a-zA-Z0-9-]", "-", message_id)[:64] or "run"
                checkpoint = f"{branch}-incomplete-{suffix}"
                run_cmd(["git", "push", "origin", f"HEAD:refs/heads/{checkpoint}"], cwd=WORK_DIR)
                note = (f"Incomplete work preserved on `{checkpoint}`; no review handoff was made. "
                        + ("Uncommitted files were checkpointed without validation. " if has_uncommitted else "")
                        + validation_note)
                _post_comment(repo, issue, message_id, "failed", note, check_run_url)
                update_invocation_status(message_id, arrived_at, "failed", summary=note)
                return 1
            if published_review:
                validation_note = (
                    "Development artifact delivered for independent review; local validation "
                    "is NOT verified. Review/repair and required CI must resolve these gaps "
                    "before merge. " + validation_note
                )
            review_note = _join_notes(review_note, validation_note)

        if has_uncommitted:
            run_cmd(["git", "add", "-A"], cwd=WORK_DIR)
            run_cmd(
                ["git", "commit", "-m", f"feat: agent/{persona} work for #{issue}"],
                cwd=WORK_DIR,
            )

        # Push any commits that haven't been pushed yet (WIP + agent commits).
        # The branch tracking was set up during WIP commit creation, so a plain
        # "git push origin branch" is sufficient.
        try:
            unpushed = run_cmd(
                ["git", "log", f"origin/{branch}..HEAD", "--oneline"],
                cwd=WORK_DIR,
            )
            has_unpushed = bool(unpushed.stdout.strip())
        except subprocess.CalledProcessError:
            has_unpushed = has_uncommitted  # fallback: push if we just committed

        if not has_uncommitted and not has_unpushed:
            # Only the empty WIP commit is on the branch from the entrypoint's
            # view — but the AGENT may have self-pushed and self-opened a PR
            # during its exec (the common case: agent-worker.js runs `git push`
            # + `gh pr create` itself). In that case there are no changes left
            # for the entrypoint to push, yet a PR exists whose body needs the
            # correlation marker for the webhook reviewer trigger (#1696/#1721).
            # Backfill it before returning — this is the path #1723 missed
            # (the backfill was only wired into the entrypoint-creates-PR block,
            # which this early return never reaches).
            logger.info("No local changes or unpushed commits remain")

            # Distinguish a genuine "no changes needed" verdict from an
            # infrastructure failure the SDK swallowed (issue #2883). A run that
            # burned $0.0000 across a single turn never actually reached the
            # model (Bedrock AccessDenied, sigv4 403, throttling); reporting it
            # as success masks the real error in pod logs only. Fail the check
            # run with a diagnostic instead.
            meta = _read_result_metadata()
            if _is_zero_token_failure(meta):
                logger.error(
                    "Zero-token/single-turn result signature detected "
                    "(cost=%s turns=%s subtype=%s) — treating as infrastructure "
                    "failure, not 'no changes needed'",
                    meta.get("total_cost_usd"),
                    meta.get("num_turns"),
                    meta.get("subtype"),
                )
                diagnostic = (
                    f"Agent `{persona}` failed: the model call never succeeded "
                    "(0 tokens burned). Likely causes: Bedrock model access / "
                    "agent registry / sigv4 chain. See pod logs for the "
                    "underlying error."
                )
                _post_comment(repo, issue, message_id, "failed", diagnostic, check_run_url)
                update_invocation_status(
                    message_id,
                    arrived_at,
                    "failed",
                    summary=f"{persona} — model call never succeeded (0 tokens)",
                )
                return 1

            self_pr = run_report.assigned_pull_request(repo) or _find_open_pr(repo, branch)
            if self_pr:
                _ensure_pr_body_marker(repo, self_pr, branch)
            # The authoring persona reaches this branch on the common path: it
            # commits and pushes its own artifacts during the run, so the
            # entrypoint finds nothing left to push. Registration therefore has to
            # be wired here too, not only on the PR-creating path below.
            draft_note = _register_authored_draft(persona, issue)
            # #4529: and the amendment, if the engine commissioned this run for one.
            # Exactly one of these two notes is non-empty on any real run — a new-flow
            # proposal and an amendment are different artifacts — but both are called
            # unconditionally so neither path can be the one that silently stops
            # reporting, which is the drift `_join_notes` exists to prevent.
            amendment_note = _register_authored_amendment(persona)
            # #5301: the agent opened its own PR during the run, so this is where that
            # PR gets bound to its story. Registering only on the entrypoint-creates-PR
            # path below would miss the common case entirely — the same gap #1723 had
            # with the correlation marker.
            binding_note = pr_binding_note(
                repo=repo, pr_number=self_pr, reviewer_artifact=persona == "reviewer"
            )
            if self_pr:
                git_outcome = f"PR #{self_pr} is open: https://github.com/{repo}/pull/{self_pr}."
            else:
                git_outcome = "No local changes remain to push; task completion is not verified by this check."
            summary = f"Agent `{persona}` run ended. {git_outcome}" + _outcome_report_link(
                meta, repo, issue
            )
            if not self_pr and pr_handoff_pending():
                # Nothing was delivered for review. A reporting-only retry has
                # no PR candidate to replay and must not retain a review claim.
                # Fail normally so terminal reporting and bounded engine retry
                # can continue development from the already-pushed branch.
                summary += (
                    f"\n\nRequired story PR is missing. Continue unfinished development "
                    f"from `{branch}` under the existing delivery limits."
                )
                _post_comment(
                    repo, issue, message_id, "failed",
                    _join_notes(summary, draft_note, amendment_note, binding_note, review_note),
                    check_run_url,
                )
                update_invocation_status(
                    message_id, arrived_at, "failed",
                    summary=f"{persona} — required story PR missing; checkpoint retained on {branch}",
                )
                return 1
            # #5144: reported on BOTH terminal-success paths, for the same reason the
            # binding note is — this is the common path for a persona that pushes its
            # own work, and wiring the handoff only on the PR-creating path below would
            # leave exactly the case the issue is about silently unrecorded.
            handoff = delivery_handoff_note(summary=f"{persona} — {git_outcome}")
            _post_comment(
                repo,
                issue,
                message_id,
                "completed",
                _join_notes(summary, draft_note, amendment_note, binding_note, handoff, review_note),
                check_run_url,
            )
            # The model process has exited. A reporting-only retry must not
            # leave it looking live forever or fabricate successful delivery.
            update_invocation_status(
                message_id,
                arrived_at,
                "failed" if pr_handoff_pending() else "complete",
                summary=f"{persona} — run ended; "
                + (f"PR #{self_pr} open" if self_pr else "no local changes to push"),
            )
            return AGENT_EXIT_RETRYABLE if pr_handoff_pending() else 0

        if has_unpushed or has_uncommitted:
            run_cmd(["git", "push", "origin", branch], cwd=WORK_DIR)

        # Create PR if one doesn't already exist on this branch
        existing_pr_number = run_report.assigned_pull_request(repo)
        pr_already_exists = bool(existing_pr_number)
        transcript_only = False
        try:
            existing_pr = run_cmd(
                [
                    "gh",
                    "pr",
                    "list",
                    "--head",
                    branch,
                    "-R",
                    repo,
                    "--json",
                    "number",
                    "--jq",
                    ".[0].number",
                ],
                env={**os.environ},
            )
            existing_pr_number = existing_pr_number or existing_pr.stdout.strip()
            pr_already_exists = bool(existing_pr_number)
        except subprocess.CalledProcessError:
            pass

        # Reviewer runs deliver their output as PR comments; the transcript
        # under data/code-review/ is an archival by-product. Opening a PR whose
        # ONLY content is transcripts created ~20 junk PRs/day (567 open at the
        # 2026-07-29 cleanup — the "reviewer PR queue noise" pattern). If every
        # changed file on the branch is a transcript, push it (archival) but do
        # NOT open a PR. Any non-transcript file keeps the normal PR flow, so a
        # reviewer that fixes code during review still gets its PR.
        if not pr_already_exists and _branch_changes_are_transcript_only(branch):
            logger.info(
                "Branch %s contains only data/code-review/ transcripts — "
                "skipping PR creation (review was delivered as PR comments)",
                branch,
            )
            transcript_only = True
            pr_already_exists = True  # skip the create block below

        if not pr_already_exists:
            pr_body = f"Automated work by agent `{persona}` for #{issue}.\n\nRun ID: `{message_id}`"
            pr_body = prepend_correlation_marker(pr_body)
            run_cmd(
                [
                    "gh",
                    "pr",
                    "create",
                    "--title",
                    f"[{persona}] Agent work for #{issue}",
                    "--body",
                    pr_body,
                    "--head",
                    branch,
                    "-R",
                    repo,
                ],
                env={**os.environ},
            )
            # On success: write pointer + provenance for the PR (fail-soft)
            _write_outbound_correlation(repo, f"pr:{branch}", "pr_create")
        elif existing_pr_number:
            # The agent opened its OWN PR (via the SDK's `gh pr create`), so the
            # entrypoint's marker-prepend above was skipped. Agent-authored PR
            # bodies therefore carry NO adp-* correlation marker — which means
            # the webhook's marker-gated reviewer trigger (issue #1696) blocks
            # the PR and cross-agent lineage is lost (issue #1721). Backfill it:
            # edit the PR body to prepend the marker if it isn't already there.
            _ensure_pr_body_marker(repo, existing_pr_number, branch)
        draft_note = _register_authored_draft(persona, issue)
        # #4529: and the amendment, if the engine commissioned this run for one. See the
        # note on the other finish path above: both are called on both paths.
        amendment_note = _register_authored_amendment(persona)
        # #5301: bind whichever PR carries this story's work. `transcript_only` pushes
        # review transcripts and opens no PR, so there is nothing to bind; otherwise the
        # PR is either the agent's own or the one just created on `branch`.
        binding_pr = "" if transcript_only else (existing_pr_number or _find_open_pr(repo, branch))
        binding_note = pr_binding_note(
            repo=repo, pr_number=binding_pr, reviewer_artifact=persona == "reviewer"
        )
        if transcript_only:
            git_outcome = (
                f"Review transcripts were pushed to `{branch}`; no PR was created for them."
            )
        elif existing_pr_number:
            git_outcome = f"PR #{existing_pr_number} is open: https://github.com/{repo}/pull/{existing_pr_number}."
        else:
            git_outcome = f"PR opened on branch `{branch}`; merge and deployment are not verified by this check."
        summary = f"Agent `{persona}` run ended. {git_outcome}" + _outcome_report_link(
            _read_result_metadata(), repo, issue
        )
        # #5144: the second terminal-success path. `handoff_note` never raises — the
        # branch is pushed and the PR is open by now, so bookkeeping must not destroy
        # delivered work — but its failure is visible, because an unrecorded handoff
        # means the engine holds this work as still-due.
        handoff = delivery_handoff_note(summary=f"{persona} — {git_outcome}")
        _post_comment(
            repo,
            issue,
            message_id,
            "completed",
            _join_notes(summary, draft_note, amendment_note, binding_note, handoff, review_note),
            check_run_url,
        )
        update_invocation_status(
            message_id,
            arrived_at,
            "failed" if pr_handoff_pending() else "complete",
            summary=f"{persona} — run ended; "
            + ("review transcripts pushed" if transcript_only else f"PR on {branch}"),
        )
    except EngineRegistrationError as exc:
        diagnostic = (
            f"Delivery flow creation is incomplete: {exc}\n\n"
            f"Artifacts remain on `{branch}`. Validate and resume the same proposal; "
            "do not recreate issues or change its flow_slug to retry. "
            "No execution approval was granted by this step."
        )
        _post_comment(repo, issue, message_id, "failed", diagnostic, check_run_url)
        update_invocation_status(
            message_id, arrived_at, "failed",
            summary=f"{persona} — delivery flow creation incomplete; checkpoint retained on {branch}",
        )
        return 1
    except subprocess.CalledProcessError as exc:
        logger.error("Post-agent git/PR step failed: %s", exc.stderr or exc)
        update_invocation_status(
            message_id,
            arrived_at,
            "failed",
            summary=f"{persona} — post-agent step failed",
        )
        return 1
    return AGENT_EXIT_RETRYABLE if pr_handoff_pending() else 0


def _branch_changes_are_transcript_only(branch: str) -> bool:
    """True if every file the branch changes vs origin/main is a review transcript.

    Used by Step 11 to suppress PR creation for reviewer runs whose only
    output is data/code-review/*.md (the review itself was delivered as PR
    comments). Fail-soft: any error returns False so the normal PR flow runs —
    a spurious PR is recoverable; a silently missing PR for real work is not.
    An empty diff also returns False (that case is handled earlier in Step 11).
    """
    try:
        run_cmd(["git", "fetch", "origin", "main", "--depth=1"], cwd=WORK_DIR)
        changed = run_cmd(
            ["git", "diff", "--name-only", "origin/main...HEAD"],
            cwd=WORK_DIR,
        )
        files = [f for f in changed.stdout.strip().splitlines() if f.strip()]
        if not files:
            return False
        return all(f.startswith("data/code-review/") for f in files)
    except (subprocess.CalledProcessError, OSError):
        return False


def _find_open_pr(repo: str, branch: str) -> str:
    """Return the PR number open on `branch`, or "" if none. Fail-soft."""
    try:
        res = run_cmd(
            [
                "gh",
                "pr",
                "list",
                "--head",
                branch,
                "-R",
                repo,
                "--json",
                "number",
                "--jq",
                ".[0].number",
            ],
            env={**os.environ},
        )
        return res.stdout.strip()
    except subprocess.CalledProcessError:
        return ""


def _ensure_pr_body_marker(repo: str, pr_number: str, branch: str) -> None:
    """Backfill the correlation marker onto an agent-authored PR body (issue #1721).

    When the agent opens its own PR via the SDK, the entrypoint's marker-prepend
    is skipped, so the PR body has no adp-* marker and the webhook's marker-gated
    reviewer trigger (#1696) blocks it. This reads the current PR body, prepends
    the marker if absent (prepend_correlation_marker is idempotent + no-ops when
    correlation env vars are missing), edits the PR, and writes the outbound
    correlation pointer so lineage round-trips. Fail-soft: never raises.
    """
    if not pr_number:
        return
    try:
        view = run_cmd(
            ["gh", "pr", "view", pr_number, "-R", repo, "--json", "body", "--jq", ".body"],
            env={**os.environ},
        )
        current_body = view.stdout.rstrip("\n")
    except subprocess.CalledProcessError as exc:
        logger.warning("Could not read PR #%s body for marker backfill: %s", pr_number, exc)
        return

    # Idempotent: prepend_correlation_marker is a no-op if the marker is already
    # present (first 500 bytes) or if correlation env vars are unset.
    new_body = prepend_correlation_marker(current_body)
    if new_body == current_body:
        logger.info("PR #%s body already marked (or no correlation context) — skip", pr_number)
        return

    try:
        run_cmd(
            ["gh", "pr", "edit", pr_number, "-R", repo, "--body", new_body],
            env={**os.environ},
        )
        logger.info("Backfilled correlation marker onto agent-authored PR #%s", pr_number)
        _write_outbound_correlation(repo, f"pr:{branch}", "pr_create")
    except subprocess.CalledProcessError as exc:
        logger.warning("Failed to backfill marker on PR #%s (non-fatal): %s", pr_number, exc)


def _handle_failure(
    repo: str,
    issue: int,
    persona: str,
    message_id: str,
    arrived_at: str,
    exit_code: int,
    check_run_url: str = "",
    review_note: str = "",
    failure_error: str = "",
    stop_reason: str | None = None,
) -> int:
    """Step 12: Record the selected terminal outcome once, and exit nonzero."""
    status = "budget_stopped" if stop_reason else "failed"
    summary = (
        f"Agent `{persona}` stopped because its budget was exhausted; work is incomplete."
        if stop_reason else f"Agent `{persona}` failed with exit code {exit_code}."
    )
    _post_comment(repo, issue, message_id, status, _join_notes(summary, review_note), check_run_url)
    recorded = update_invocation_status(
        message_id,
        arrived_at,
        status,
        summary=summary,
        **({"error_message": failure_error} if failure_error else {}),
        **({"stop_reason": stop_reason} if stop_reason else {}),
    )
    if stop_reason and not recorded:
        return AGENT_EXIT_RETRYABLE
    return exit_code


def _write_outbound_correlation(repo: str, channel_suffix: str, action_kind: str) -> None:
    """Write DDB pointer + provenance after a successful outbound GitHub action.

    Fail-soft: logs warnings but never raises. Called only after the GitHub API
    call succeeded (Phase 2-d order of operations).

    Issue #1460: Records the producing run's message_id as triggering_invocation_id
    on the DDB pointer so the next inbound webhook can set parent_invocation_id.

    Issue #1661: Uses canonical channel_key() format matching the webhook-ingress
    Lambda so the pointer round-trips correctly.
    """
    corr = os.environ.get("ADP_CORRELATION_ID", "")
    # root / rooted are still needed for the provenance POST below (the gateway
    # attributes the record). Issue #4129: they are NO LONGER passed to
    # write_pointer — the webhook resolves chain provenance from its own
    # webhook-events rows, so the pod cannot name a root human on the pointer.
    root = os.environ.get("ADP_ROOT_HUMAN_ID", "")
    rooted = os.environ.get("ADP_IS_HUMAN_ROOTED", "false") == "true"
    own_message_id = os.environ.get("ADP_MESSAGE_ID", "")

    if not corr or not root:
        return  # No correlation context — skip silently

    # Build canonical channel key matching webhook-ingress format (#1661).
    # channel_suffix is "issue:{N}" or "pr:{branch}" — parse to extract kind/number.
    if channel_suffix.startswith("issue:"):
        issue_number = int(channel_suffix.split(":", 1)[1])
        key = channel_key("github", repo, "issue", issue_number)
    else:
        # PR path: keep legacy format for now (out of scope per #1661 approved design).
        key = f"github:{repo}:{channel_suffix}"

    # DDB pointer write (fail-soft) — chain id + parent edge only (#4129)
    try:
        write_pointer(
            channel_key=key,
            correlation_id=corr,
            triggering_invocation_id=own_message_id or None,
        )
    except Exception as exc:
        logger.warning("Outbound correlation pointer write failed (non-fatal): %s", exc)

    # Provenance POST (fail-soft)
    #
    # Issue #4029: this call 422'd on every invocation. source_event must be a dict
    # (the column is JSONB) and org_id must be a non-null tenant (the column is NOT
    # NULL) — the previous call passed a bare string and omitted org_id entirely.
    try:
        user_id = os.environ.get("ADP_USER_ID", "")
        # Tenant comes from the run's server-resolved envelope (exported as
        # ADP_TENANT_ID during bootstrap), never from anything the agent can influence.
        tenant = os.environ.get("ADP_TENANT_ID", "")
        if not tenant:
            # Better to skip than to post a null org_id the gateway must reject.
            logger.warning("No ADP_TENANT_ID in env — skipping provenance post")
        else:
            # Key vocabulary mirrors the webhook-ingress producer
            # (spawn_persona.py) so JSONB consumers need no per-producer branches.
            source_event = {
                "source": "worker:entrypoint",
                "event_type": action_kind,
                "repo": repo,
            }
            if channel_suffix.startswith("issue:"):
                source_event["issue"] = int(channel_suffix.split(":", 1)[1])
            elif channel_suffix.startswith("pr:"):
                source_event["branch"] = channel_suffix.split(":", 1)[1]

            post_provenance(
                actor_user_id=user_id,
                triggered_by=None,
                root_human_id=root,
                is_human_rooted=rooted,
                action_kind=action_kind,
                source_event=source_event,
                correlation_id=corr,
                org_id=tenant,
            )
    except Exception as exc:
        logger.warning("Outbound provenance post failed (non-fatal): %s", exc)


def _post_comment(
    repo: str, issue: int, message_id: str, status: str, body: str, check_run_url: str = ""
) -> None:
    """Post an idempotent comment (checks for existing marker).

    Order of operations (Phase 2-d):
      1. Prepend correlation marker (no I/O)
      2. Post to GitHub via gh CLI
      3. On success only: write DDB pointer + post provenance (fail-soft)
    """
    marker = f"<!-- adp-{status}:{message_id} -->"
    run_details = f"\n\n**Run details:** [View run ↗]({check_run_url})" if check_run_url else ""
    full_body = f"{marker}\n{body}{run_details}"
    # Step 1: Prepend correlation marker
    full_body = prepend_correlation_marker(full_body)
    try:
        existing = run_cmd(
            [
                "gh",
                "issue",
                "view",
                str(issue),
                "-R",
                repo,
                "--json",
                "comments",
                "--jq",
                f'.comments[].body | select(contains("{marker}"))',
            ],
            env={**os.environ},
        )
        if not existing.stdout.strip():
            # Step 2: GitHub API call
            run_cmd(
                ["gh", "issue", "comment", str(issue), "--body", full_body, "-R", repo],
                env={**os.environ},
            )
            # Step 3: On success — write pointer + provenance (fail-soft)
            _write_outbound_correlation(repo, f"issue:{issue}", "comment_post")
    except subprocess.CalledProcessError:
        logger.warning("Failed to post %s comment", status)


if __name__ == "__main__":
    sys.exit(main())
