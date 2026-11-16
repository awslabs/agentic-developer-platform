"""Lambda entrypoint for the engine tick.

Issue #4203. Deliberately thin: open a session, call `run_tick`, commit, emit
metrics, log the report, return. Every decision worth testing lives in `tick.py`,
which is why that module takes a session and knows nothing about AWS.

**Why a container-image Lambda rather than a zip.** The Design section points at
`infra/modules/budget-lambda/` as the precedent, and the Terraform shape is
copied from it — scheduled EventBridge rule, Lambda in the VPC, `rds-db:connect`
scoped to a single dbuser. The *packaging* necessarily differs. The budget
Lambdas are flat zips over `lambda/<name>/handler.py` that talk to Postgres with
raw psycopg2 via the psycopg2 layer, but this story's logic is pinned to
`src/orchestration/tick.py`, and everything under `src/` is async SQLAlchemy over
asyncpg. Three consequences made the zip route unworkable:

- No existing Lambda layer ships sqlalchemy, asyncpg or greenlet, and adding one
  needs a new CodeBuild project in `platform/infra/modules/codebuild/` — a
  *different* Terraform state that `gateway-infra-apply.yml` does not apply. The
  gateway apply would then fail at plan time on the missing layer object.
- Every `archive_file` in the repo flattens filenames, so `from src...` imports
  cannot resolve inside those zips.
- `src/shared/database.py` verifies RDS TLS against
  `/etc/ssl/certs/rds-global-bundle.pem`, a path the Dockerfile provides and the
  bare Lambda runtime does not.

The `adp-gateway` image already contains `src/`, the async stack and that CA
bundle, so running the tick from it removes all three problems at the cost of one
`awslambdaric` line in the Dockerfile. `ecr_gateway_url` was already wired into
gateway infra.

The handler emits a log line containing the literal token `tick_report` on
**every** invocation — including a no-op tick and a failing one. That token is
what proves the schedule actually fired, as opposed to merely having been
deployed, so it must never be conditional on there being work to do.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
from typing import Any

from sqlalchemy import func, select

from src.admin.persona_models.retirement import RetirementAlertReport, run_retirement_alert_pass
from src.orchestration.dispatch_pass import DispatchPassReport, prepare_pending, publish_pending, run_dispatch_pass
from src.orchestration.engine_commands import EngineCommandReport, flush_engine_commands, run_engine_command_pass
from src.orchestration.execution_runner import RunnerReport, run_execution_runner
from src.orchestration.stall import StallConfig, StallReport, detect_stalls
from src.orchestration.tick import TickReport, run_tick
from src.orchestration.tracker_outbox import stage_tracker_publications
from src.orchestration.tracker_projection import TrackerProjectionReport, flush_tracker_projections, run_tracker_projection_pass
from src.shared.database import get_session_factory, reset_engine

logger = logging.getLogger("bedrockgateway.orchestration.tick_handler")

# Set the level on THIS logger explicitly, and never gate it on the root logger
# having no handlers. `awslambdaric` installs a root handler before importing
# this module and leaves the root level at WARNING, so a
# `if not logging.getLogger().handlers: basicConfig(level=INFO)` guard is skipped
# in exactly the environment it was meant to cover — which silently suppressed
# every `tick_report` line in dev even though the tick itself ran fine and its
# CloudWatch metrics landed. The token has to survive on a warm container with a
# pre-configured root logger, since that is the steady state. Matches the
# explicit-setLevel pattern every other Lambda in this repo already uses
# (`lambda/budget-usage-tracker/handler.py:37-38`, `lambda/pre-signup/handler.py:23-25`).
logger.setLevel(getattr(logging, os.environ.get("BG_LOG_LEVEL", "INFO").upper(), logging.INFO))
if not logging.getLogger().handlers:  # pragma: no cover - local/pytest only
    logging.basicConfig(level=logging.INFO)

# CloudWatch namespace for the engine's own metrics. Kept distinct from the
# gateway's request metrics so an alarm on "the loop stopped moving" is not
# competing with request-rate noise.
METRIC_NAMESPACE = "ADP/Orchestration"

# The literal token the deployment smoke check greps for. Named as a constant so
# it cannot drift out of sync with the check that depends on it.
TICK_REPORT_TOKEN = "tick_report"

# Attribute the detection pass's report is carried on (issue #4211).
#
# `_run` returns a single `TickReport` and `handler` reads one object — that shape
# is depended on by an existing test which stubs `_run` with a minimal object
# (`_TickReportStub` in `tests/orchestration/test_tick.py`) that has only the
# tick's own attributes. Widening `_run` to a tuple, or making `_emit_metrics`
# take a second positional argument, breaks that test. It is the test that pins
# the `tick_report` token surviving `awslambdaric`'s logging setup — the exact bug
# that shipped once already — so this story attaches its report to the existing
# return value instead, and the tick's contract is unchanged.
#
# `_attached_stall_report` therefore treats "absent" as a first-class case, which
# is also what makes detection optional at the boundary rather than a hard
# dependency of the tick.
_STALL_REPORT_ATTR = "stall_report"

# Attribute the dispatch pass's report is carried on (issue #4313).
#
# Same reasoning as `_STALL_REPORT_ATTR` above, and the same constraint: `_run`
# returns one object and `handler` reads one object, because `_TickReportStub` in
# `tests/orchestration/test_tick.py` stubs `_run` with a minimal object carrying
# only the tick's own attributes. That stub is what pins the `tick_report` token
# surviving `awslambdaric`'s logging setup — the exact bug that shipped once
# already — so this story attaches its report the same way rather than widening
# `_run`'s return type. "Absent" is therefore a first-class case here too.
_DISPATCH_REPORT_ATTR = "dispatch_report"

# Attribute the engine-command pass's report is carried on (issue #4527).
#
# Same constraint again, and for the same reason: `_TickReportStub` in
# `tests/orchestration/test_tick.py` stubs `_run` with a minimal object carrying
# only the tick's own attributes, and that stub is what pins the `tick_report`
# token surviving `awslambdaric`'s logging setup. So the bridge attaches its
# report rather than widening `_run`'s return type, and "absent" stays a
# first-class case.
_ENGINE_COMMAND_REPORT_ATTR = "engine_command_report"

# Attribute the tracker-projection pass's report is carried on (issue #5284).
#
# Same constraint once more: `_TickReportStub` in `tests/orchestration/test_tick.py`
# stubs `_run` with a minimal object carrying only the tick's own attributes, so
# widening `_run`'s return type would break the test that pins the `tick_report`
# token surviving `awslambdaric`'s logging setup. "Absent" stays first-class, which
# is also what keeps projection optional at the boundary rather than a hard
# dependency of the tick — a display concern must never be able to fail the tick.
_PROJECTION_REPORT_ATTR = "tracker_projection_report"
_EXECUTION_RUNNER_REPORT_ATTR = "execution_runner_report"
_RETIREMENT_REPORT_ATTR = "persona_model_retirement_report"


def _attached_stall_report(report: TickReport) -> StallReport | None:
    """The detection report carried on a tick report, if one is attached."""
    return getattr(report, _STALL_REPORT_ATTR, None)


def _attached_dispatch_report(report: TickReport) -> DispatchPassReport | None:
    """The dispatch pass's report carried on a tick report, if one is attached."""
    return getattr(report, _DISPATCH_REPORT_ATTR, None)


def _attached_engine_command_report(report: TickReport) -> EngineCommandReport | None:
    """The engine-command pass's report carried on a tick report, if one is attached."""
    return getattr(report, _ENGINE_COMMAND_REPORT_ATTR, None)


def _attached_projection_report(report: TickReport) -> TrackerProjectionReport | None:
    """The tracker-projection pass's report carried on a tick report, if one is attached."""
    return getattr(report, _PROJECTION_REPORT_ATTR, None)


def _attached_execution_runner_report(report: TickReport) -> RunnerReport | None:
    """The durable execution-recovery pass carried on a tick report, if attached."""
    return getattr(report, _EXECUTION_RUNNER_REPORT_ATTR, None)


def _attached_retirement_report(report: TickReport) -> RetirementAlertReport | None:
    return getattr(report, _RETIREMENT_REPORT_ATTR, None)


def _emit_metrics(report: TickReport) -> None:
    """Publish counters to CloudWatch, dimensioned by org where per-org.

    Metric emission must never change the tick's outcome: the transitions are
    already committed by the time this runs, so a CloudWatch failure is logged
    and swallowed rather than being allowed to make a successful tick look
    failed. This is the one place a caught exception is *not* a silent
    degradation — the durable work is already done and the log line still lands.
    """
    try:
        import boto3

        client = boto3.client("cloudwatch", region_name=os.environ.get("AWS_REGION", "us-east-1"))

        metric_data: list[dict[str, Any]] = [
            {"MetricName": "NodesExamined", "Value": report.nodes_examined, "Unit": "Count"},
            {"MetricName": "TransitionsEffected", "Value": report.transitions_effected, "Unit": "Count"},
            {"MetricName": "TransitionsRejected", "Value": report.transitions_rejected, "Unit": "Count"},
            {"MetricName": "Errors", "Value": report.errors, "Unit": "Count"},
            {"MetricName": "LostRaces", "Value": report.lost_races, "Unit": "Count"},
            # A tick that ran but could not finish its scan is operationally
            # different from one that had nothing to do.
            {"MetricName": "Truncated", "Value": 1 if report.truncated else 0, "Unit": "Count"},
        ]

        execution_report = _attached_execution_runner_report(report)
        if execution_report is not None:
            metric_data.extend(
                [
                    {"MetricName": "ExecutionRunnerExamined", "Value": execution_report.examined, "Unit": "Count"},
                    {"MetricName": "ExecutionEffectsAttempted", "Value": execution_report.effects_attempted, "Unit": "Count"},
                    {"MetricName": "ExecutionEffectsSucceeded", "Value": execution_report.effects_succeeded, "Unit": "Count"},
                    {"MetricName": "ExecutionEffectsUncertain", "Value": execution_report.effects_uncertain, "Unit": "Count"},
                    {"MetricName": "ExecutionRunnerErrors", "Value": execution_report.errors, "Unit": "Count"},
                    {"MetricName": "ExecutionNotificationsFailed", "Value": execution_report.notifications_failed, "Unit": "Count"},
                    {"MetricName": "ExecutionNotificationsUnresolved", "Value": execution_report.notifications_unresolved, "Unit": "Count"},
                    {"MetricName": "ExecutionRunnerCapped", "Value": 1 if execution_report.capped else 0, "Unit": "Count"},
                ]
            )
            for org_id, counts in execution_report.per_org.items():
                dimensions = [{"Name": "OrgId", "Value": org_id}]
                for metric_name, key in (
                    ("ExecutionRunnerExamined", "examined"),
                    ("ExecutionEffectsAttempted", "effects_attempted"),
                    ("ExecutionRunnerErrors", "errors"),
                    ("ExecutionNotificationsFailed", "notifications_failed"),
                ):
                    metric_data.append(
                        {
                            "MetricName": metric_name,
                            "Value": counts.get(key, 0),
                            "Unit": "Count",
                            "Dimensions": dimensions,
                        }
                    )

        # Per-org dimensions. Emitted alongside the totals rather than instead of
        # them, so no org's counts are ever read out of another org's view.
        for org_id, counts in report.per_org.items():
            dimensions = [{"Name": "OrgId", "Value": org_id}]
            for metric_name, key in (
                ("NodesExamined", "nodes_examined"),
                ("TransitionsEffected", "transitions_effected"),
                ("TransitionsRejected", "transitions_rejected"),
                ("Errors", "errors"),
            ):
                metric_data.append(
                    {
                        "MetricName": metric_name,
                        "Value": counts[key],
                        "Unit": "Count",
                        "Dimensions": dimensions,
                    }
                )

        result_report = getattr(report, "result_report", None)
        if result_report is not None:
            metric_data.extend(
                [
                    {"MetricName": "ResultsExamined", "Value": result_report.examined, "Unit": "Count"},
                    {"MetricName": "ResultsAdvanced", "Value": result_report.advanced, "Unit": "Count"},
                    {"MetricName": "ResultErrors", "Value": result_report.errors, "Unit": "Count"},
                ]
            )

        # Stall/halt counters (issue #4211). Emitted in the same call rather than
        # from a second client so a CloudWatch failure cannot leave the tick's
        # numbers landing while detection's silently do not.
        #
        # `NotificationsFailed` is the alarm-worthy one: detection working while
        # delivery fails is indistinguishable from no detection at all (R-Q9d), so
        # it must be visible as its own metric and not folded into `Errors`.
        stall_report = _attached_stall_report(report)
        if stall_report is not None:
            metric_data.extend(
                [
                    {"MetricName": "StallsDetected", "Value": stall_report.stalls_detected, "Unit": "Count"},
                    {"MetricName": "HaltsDetected", "Value": stall_report.halts_detected, "Unit": "Count"},
                    {"MetricName": "NotificationsSent", "Value": stall_report.notifications_sent, "Unit": "Count"},
                    {"MetricName": "NotificationsFailed", "Value": stall_report.notifications_failed, "Unit": "Count"},
                    {"MetricName": "StallDetectionErrors", "Value": stall_report.errors, "Unit": "Count"},
                ]
            )

            for org_id, counts in stall_report.per_org.items():
                dimensions = [{"Name": "OrgId", "Value": org_id}]
                for metric_name, key in (
                    ("StallsDetected", "stalls_detected"),
                    ("HaltsDetected", "halts_detected"),
                    ("NotificationsSent", "notifications_sent"),
                    ("NotificationsFailed", "notifications_failed"),
                ):
                    metric_data.append(
                        {
                            "MetricName": metric_name,
                            "Value": counts[key],
                            "Unit": "Count",
                            "Dimensions": dimensions,
                        }
                    )

        # Dispatch counters (issue #4313). `Dispatched` is the metric that proves
        # the engine is actually handing work to agents rather than only recording
        # that it did. `PublishFailed` is the alarm-worthy one: a node committed to
        # `running` whose envelope never reached the queue is the invisible
        # dispatch this story exists to end, so it is its own metric and not
        # folded into `Errors`.
        dispatch_report = _attached_dispatch_report(report)
        if dispatch_report is not None:
            metric_data.extend(
                [
                    {"MetricName": "DispatchesAttempted", "Value": dispatch_report.dispatches_attempted, "Unit": "Count"},
                    {"MetricName": "Dispatched", "Value": dispatch_report.dispatched, "Unit": "Count"},
                    {"MetricName": "GenesisRefused", "Value": dispatch_report.genesis_refused, "Unit": "Count"},
                    {"MetricName": "DispatchUndispatchable", "Value": dispatch_report.undispatchable, "Unit": "Count"},
                    {"MetricName": "DispatchPublishFailed", "Value": dispatch_report.publish_failed, "Unit": "Count"},
                    {"MetricName": "DispatchErrors", "Value": dispatch_report.errors, "Unit": "Count"},
                    # A pass that hit its cap has work waiting, which is
                    # operationally different from one that had nothing to do.
                    {"MetricName": "DispatchCapped", "Value": 1 if dispatch_report.capped else 0, "Unit": "Count"},
                ]
            )

            for org_id, counts in dispatch_report.per_org.items():
                dimensions = [{"Name": "OrgId", "Value": org_id}]
                for metric_name, key in (
                    ("DispatchesAttempted", "dispatches_attempted"),
                    ("Dispatched", "dispatched"),
                    ("GenesisRefused", "genesis_refused"),
                    ("DispatchUndispatchable", "undispatchable"),
                    ("DispatchPublishFailed", "publish_failed"),
                    ("DispatchErrors", "errors"),
                ):
                    metric_data.append(
                        {
                            "MetricName": metric_name,
                            "Value": counts[key],
                            "Unit": "Count",
                            "Dimensions": dimensions,
                        }
                    )

        # Engine-command counters (issue #4527). `CommandsApplied` is what proves a
        # human can drive the plan from GitHub at all. `AcksFailed` is the
        # alarm-worthy one and is deliberately not folded into `Errors`: a command
        # that was applied and never acknowledged is the invisible outcome this
        # bridge exists to remove, and it is indistinguishable to the commenter from
        # a bridge that is simply broken.
        engine_command_report = _attached_engine_command_report(report)
        if engine_command_report is not None:
            metric_data.extend(
                [
                    {"MetricName": "CommandsRead", "Value": engine_command_report.commands_read, "Unit": "Count"},
                    {"MetricName": "CommandsApplied", "Value": engine_command_report.commands_applied, "Unit": "Count"},
                    {"MetricName": "CommandsRefused", "Value": engine_command_report.commands_refused, "Unit": "Count"},
                    # Issue #4539. Alarm-worthy and deliberately its own metric, not
                    # folded into `CommandsRefused`: a refusal is a real command the
                    # platform declined, whereas a quarantine is a row that never
                    # established it came from a verified delivery. One number for
                    # both would let a forgery attempt hide inside ordinary
                    # permission refusals.
                    {"MetricName": "CommandsQuarantined", "Value": engine_command_report.commands_quarantined, "Unit": "Count"},
                    # A row that could not be sealed off is re-verified every wake.
                    # Nothing is applied, but the loop is permanent, so it is visible.
                    {"MetricName": "CommandQuarantinesFailed", "Value": engine_command_report.quarantines_failed, "Unit": "Count"},
                    {"MetricName": "CommandConsumesFailed", "Value": engine_command_report.consumes_failed, "Unit": "Count"},
                    {"MetricName": "CommandAcksPosted", "Value": engine_command_report.acks_posted, "Unit": "Count"},
                    {"MetricName": "CommandAcksFailed", "Value": engine_command_report.acks_failed, "Unit": "Count"},
                    {"MetricName": "CommandErrors", "Value": engine_command_report.errors, "Unit": "Count"},
                    {"MetricName": "CommandsCapped", "Value": 1 if engine_command_report.capped else 0, "Unit": "Count"},
                ]
            )

            for org_id, counts in engine_command_report.per_org.items():
                dimensions = [{"Name": "OrgId", "Value": org_id}]
                for metric_name, key in (
                    ("CommandsRead", "commands_read"),
                    ("CommandsApplied", "commands_applied"),
                    ("CommandsRefused", "commands_refused"),
                    ("CommandsQuarantined", "commands_quarantined"),
                    ("CommandQuarantinesFailed", "quarantines_failed"),
                    ("CommandConsumesFailed", "consumes_failed"),
                    ("CommandAcksPosted", "acks_posted"),
                    ("CommandAcksFailed", "acks_failed"),
                    ("CommandErrors", "errors"),
                ):
                    metric_data.append(
                        {
                            "MetricName": metric_name,
                            "Value": counts[key],
                            "Unit": "Count",
                            "Dimensions": dimensions,
                        }
                    )

            # Issue #4539: the sanitized failure reason as a dimension. Every reason
            # is drawn from `command_attribution`'s bounded REASON_* set — never from
            # row content — so cardinality is fixed and no attacker-chosen text can
            # reach CloudWatch. This is the dimension that distinguishes "the signing
            # key is not seeded in this environment" (every row
            # `no_verification_key`, an operator problem) from "somebody is writing
            # rows directly" (`invalid_signature`, an incident). Both are the same
            # number in `CommandsQuarantined` and need opposite responses.
            for reason, count in engine_command_report.quarantine_reasons.items():
                metric_data.append(
                    {
                        "MetricName": "CommandsQuarantined",
                        "Value": count,
                        "Unit": "Count",
                        "Dimensions": [{"Name": "AttributionFailureReason", "Value": reason}],
                    }
                )

        # Issue #5284 — tracker-projection metrics. `ProjectionsFailed` is the one to
        # alarm on: it means an EPIC issue is drifting away from engine state, which
        # is invisible to everyone reading that issue precisely because the thing that
        # would have told them is the thing that failed. `ProjectionsStale` is
        # deliberately NOT an error metric — declining to overwrite a newer snapshot
        # is the correct outcome of two overlapping ticks.
        projection_report = _attached_projection_report(report)
        if projection_report is not None:
            metric_data.extend(
                [
                    {"MetricName": "ProjectionFlowsExamined", "Value": projection_report.flows_examined, "Unit": "Count"},
                    {"MetricName": "ProjectionsWritten", "Value": projection_report.projections_written, "Unit": "Count"},
                    {"MetricName": "ProjectionsUnchanged", "Value": projection_report.projections_unchanged, "Unit": "Count"},
                    {"MetricName": "ProjectionsRefused", "Value": projection_report.projections_refused, "Unit": "Count"},
                    {"MetricName": "ProjectionsStale", "Value": projection_report.projections_stale, "Unit": "Count"},
                    {"MetricName": "ProjectionsFailed", "Value": projection_report.projections_failed, "Unit": "Count"},
                    {"MetricName": "ProjectionErrors", "Value": projection_report.errors, "Unit": "Count"},
                    {"MetricName": "ProjectionsCapped", "Value": 1 if projection_report.capped else 0, "Unit": "Count"},
                ]
            )

            for org_id, counts in projection_report.per_org.items():
                dimensions = [{"Name": "OrgId", "Value": org_id}]
                for metric_name, key in (
                    ("ProjectionFlowsExamined", "flows_examined"),
                    ("ProjectionsWritten", "projections_written"),
                    ("ProjectionsUnchanged", "projections_unchanged"),
                    ("ProjectionsRefused", "projections_refused"),
                    ("ProjectionsStale", "projections_stale"),
                    ("ProjectionsFailed", "projections_failed"),
                    ("ProjectionErrors", "errors"),
                ):
                    metric_data.append(
                        {
                            "MetricName": metric_name,
                            "Value": counts[key],
                            "Unit": "Count",
                            "Dimensions": dimensions,
                        }
                    )

        retirement_report = _attached_retirement_report(report)
        if retirement_report is not None:
            metric_data.extend(
                [
                    {"MetricName": "RetirementMappingsExamined", "Value": retirement_report.mappings_examined, "Unit": "Count"},
                    {"MetricName": "RetirementClaimsAcquired", "Value": retirement_report.claims_acquired, "Unit": "Count"},
                    {"MetricName": "RetirementAlertsDelivered", "Value": retirement_report.delivered, "Unit": "Count"},
                    {"MetricName": "RetirementAlertsFailed", "Value": retirement_report.notifications_failed, "Unit": "Count"},
                    {"MetricName": "RetirementAlertErrors", "Value": retirement_report.errors, "Unit": "Count"},
                ]
            )

        # PutMetricData caps at 1000 datums per call.
        for start in range(0, len(metric_data), 1000):
            client.put_metric_data(Namespace=METRIC_NAMESPACE, MetricData=metric_data[start : start + 1000])
    except Exception:
        logger.exception("orchestration tick: failed to emit CloudWatch metrics")


async def _run() -> TickReport:
    """Apply GitHub commands, tick, detect stalls, dispatch, commit — then send.

    All four passes share one session and one transaction (issues #4211, #4313,
    #4527). The engine-command pass applies what humans asked for; the tick
    releases nodes whose predecessors are satisfied; detection then diagnoses the
    nodes that stopped moving; dispatch then hands the released work to an agent.
    Ordering matters three times:

    - Engine commands run **first**, before the tick. A human who commented
      `@agent-engine halt` expects the plan to stop, and a tick that ran first
      would release and dispatch nodes the human had already asked not to be
      started — spending money on work that is halted moments later. Conversely
      an `accept` or `approve gate` applied before the tick is picked up by the
      *same* invocation, so a plan advances on the wake the human's approval
      arrives on rather than the one after it.
    - Detection runs **after** the tick, so a node the tick just moved is measured
      from its new state, not its old one.
    - Dispatch runs **after** detection, so a node detection just failed or halted
      is not dispatched in the same invocation — detection's whole job is deciding
      that some `running` work is not viable, and dispatching against a state it
      just superseded would be racing our own pass.

    All three extra passes live here rather than inside `run_tick` deliberately:
    they are separate concerns with separate reports, and keeping `tick.py`
    untouched means the existing tick tests still pin the tick's behaviour exactly
    as they did before these stories.

    **The SQS publish is outside the transaction, and after the commit** (#4313
    hazard 3, the `knowledge/dispatch.py` row-before-publish invariant).
    `run_dispatch_pass` commits nothing and returns the envelopes it intends to
    send; they are sent only once the `running` rows are durable. A send that then
    fails leaves a node `running` with no run, which #4211's detector above
    recovers on a later tick — whereas publishing first and failing to commit would
    manufacture a run the graph has no record of.

    **Preparation sits inside that same post-commit/pre-publish window** (PMM-07).
    `prepare_pending` creates each dispatch's protected execution record and
    attaches its model-policy snapshot there because that is the only moment the
    record both exists and is still `pending`: before the commit there is no record
    to key a snapshot to, and after the send a worker may bind the record and make
    it `active`, at which point the snapshot is refused. If the commit rolls back,
    this never runs and nothing is published — the graph and the protected store
    agree that the dispatch did not happen.

    The engine-command pass is post-commit in the same way and for the same
    reason (#4527): it returns the markers to consume and the acks to post, and
    those happen only once the decisions they acknowledge are durable. Acking a
    command whose transaction then rolled back would tell a human their plan had
    halted when it had not.

    All three reports are attached to the returned `TickReport` rather than
    returned alongside it — see `_STALL_REPORT_ATTR` for why that shape matters.
    """
    # Under IAM auth the engine caches a token that outlives a warm Lambda
    # container's usefulness; resetting gives this invocation a fresh one.
    reset_engine()

    factory = get_session_factory()
    async with factory() as lock_session:
        if not await acquire_tick_lock(lock_session):
            # Reserved concurrency 2 on a one-minute schedule with 50-90 s invocations
            # meant two ticks routinely overlapped and waited on each other's row
            # locks (#7889). One holder at a time; the other invocation does nothing.
            logger.warning("orchestration tick: another tick holds the engine lock; skipping this invocation")
            return TickReport(skipped_overlap=True)
        try:
            return await _run_locked(factory)
        finally:
            # The transaction-scoped advisory lock ends with this transaction.
            await lock_session.rollback()


TICK_ADVISORY_LOCK_KEY = 78890001


async def acquire_tick_lock(session) -> bool:
    """Try to become the one running tick; the lock lasts for this session's transaction (#7889).

    Transaction-scoped on purpose: a pooled connection returned after rollback carries
    no lock, whereas a session-level advisory lock would leak to the next borrower.
    Advisory locks are a PostgreSQL feature; on any other dialect (the SQLite test
    suites) there is one process and the tick simply runs.
    """
    bind = session.get_bind()
    if getattr(getattr(bind, "dialect", None), "name", None) != "postgresql":
        return True
    return bool(await session.scalar(select(func.pg_try_advisory_xact_lock(TICK_ADVISORY_LOCK_KEY))))


async def _run_locked(factory) -> TickReport:
    async with factory() as session:
        try:
            # First: what humans asked for in GitHub comments. `from_env` is
            # fail-closed and never raises — with the engine flag off this is an
            # immediate, silent no-op that reads nothing (#4527).
            engine_command_report = await run_engine_command_pass(session)
            from .results import observe_results

            result_report = await observe_results(session)
            report = await run_tick(session)
            report.errors += result_report.errors
            # `from_env` reads `ORCH_DEFECT_CYCLE_BOUND` and never raises — a bad
            # value degrades to the default bound rather than failing the tick
            # (#4403). Read per invocation, so retuning the knob takes effect on the
            # next tick without waiting for a cold start.
            stall_report = await detect_stalls(session, config=StallConfig.from_env())
            # Commit human controls and observations before any external effect.
            # Give existing review/repair work first use of released capacity;
            # otherwise new development can starve a completed PR at limit one.
            await session.commit()
            from .review_recovery import recover_stalled_stories

            try:
                recovered = await recover_stalled_stories(factory)
                logger.info("orchestration stalled-review recovery: recovered=%d", recovered)
            except Exception:
                logger.exception("orchestration stalled-review recovery: pass failed; prior controls remain committed")
                report.errors += 1
            try:
                execution_runner_report = await run_execution_runner(factory)
            except Exception:
                logger.exception("orchestration execution runner: pass failed; prior controls and observations are committed")
                execution_runner_report = RunnerReport(enabled=True, errors=1)
            from .developer_recovery import recover_failed_developers

            recovered_developers = await recover_failed_developers(session)
            logger.info("orchestration developer recovery: scheduled=%d", recovered_developers)
            dispatch_report = await run_dispatch_pass(session)
            # Last, so the rendered snapshot reflects every transition this
            # invocation made — including the dispatch just above, which is the
            # "dependent work started" event #5284 exists to surface. Reads only:
            # it renders text and resolves each target's installation while the
            # session is open, and returns the regions for the post-commit flush.
            #
            # Wrapped, unlike every pass above it, and the asymmetry is deliberate.
            # The passes above are the engine's durable work: if one of them fails the
            # tick must surface that. Projection is a display concern, so it does not
            # get to cost the tick anything — an unforeseen raise here would reach the
            # `except` below, roll back, and discard every correct transition this
            # invocation just made. The pass already contains per-flow handling; this
            # covers what surrounds it (the flow query, an unforeseen bug) so the
            # engine's durability never depends on a display feature being correct.
            try:
                async with session.begin_nested():
                    projection_report = await run_tracker_projection_pass(session)
                    await stage_tracker_publications(session, projection_report)
                    # A per-flow handler may have caught a SQL error. Detect it
                    # before RELEASE so only projection work rolls back.
                    await session.execute(select(1))
            except Exception:
                logger.exception("orchestration tracker projection: pass failed; engine state and dispatch are unaffected")
                projection_report = TrackerProjectionReport()
                projection_report.errors += 1
        except Exception:
            await session.rollback()
            raise

        # Commit even on partial failure. Every transition is individually
        # guarded and idempotent, so rolling the batch back would discard correct
        # forward motion because an unrelated node failed — and the recorded
        # rejection rows are evidence that must survive. The failure is surfaced
        # by the non-success return, not by throwing the good work away.
        await session.commit()

        # Between the commit and the send is the one window in which a dispatch's
        # protected execution record exists and is still `pending`, so it is the
        # only place the model-policy snapshot can attach (PMM-07). Nothing has
        # been queued yet, so no worker can be binding the record; the rows are
        # already durable, so this does not move the send ahead of the commit.
        # Mutates the report in place and never raises: a protected-authority
        # failure drops that dispatch and counts `publish_failed`, while merely
        # unavailable model-policy evidence is recorded as a receipt and changes
        # nothing about what executes. "Never raises" includes *building* the
        # authority writer, which can fail on an unset table or bad credentials --
        # that has to stay contained, because an exception escaping here would
        # skip every flush below on work that is already committed.
        await prepare_pending(session, dispatch_report)

        # Only now, with the `running` rows durable, does anything reach the queue.
        # `publish_pending` mutates the report in place and never raises: a failed
        # send is counted as `publish_failed`, which forces a non-success report.
        publish_pending(dispatch_report)

        # And only now, with the decisions durable, is each command's marker
        # consumed and its author told what happened. Async (unlike
        # `publish_pending`) because posting a comment is an awaited HTTP call.
        # Mutates the report in place and never raises: a failed consume or ack is
        # counted, which forces a non-success report.
        await flush_engine_commands(engine_command_report)

        # Last of the post-commit steps, and deliberately after the durable work and
        # every other flush: projecting progress onto a GitHub issue is a display
        # concern, so it must never precede — or be able to disturb — anything the
        # engine actually decided. Like the flushes above it mutates its report in
        # place and never raises, so a GitHub outage cannot fail the tick, change a
        # node's state, bypass a gate or dispatch an agent (#5284 AC3). The region is
        # stored in the outbox before commit and recovered on the next tick;
        # a failed write is never retargeted from a later render.
        await flush_tracker_projections(projection_report, session_factory=factory)

        # Independent-session outbox pass. Each claim is committed before SNS
        # publish, so this must remain after the engine transaction above.
        retirement_report = await run_retirement_alert_pass(factory)

        try:
            from .devlake_completion_pass import run_completion_pass

            completion_report = await run_completion_pass(factory)
        except Exception:
            logger.exception("post-verdict completion: pass failed; engine decisions are committed")
            completion_report = {"completed": 0, "errors": 1}
        setattr(report, "completion_report", completion_report)

        setattr(report, _STALL_REPORT_ATTR, stall_report)
        setattr(report, _DISPATCH_REPORT_ATTR, dispatch_report)
        setattr(report, _ENGINE_COMMAND_REPORT_ATTR, engine_command_report)
        setattr(report, _PROJECTION_REPORT_ATTR, projection_report)
        setattr(report, _EXECUTION_RUNNER_REPORT_ATTR, execution_runner_report)
        setattr(report, _RETIREMENT_REPORT_ATTR, retirement_report)
        setattr(report, "result_report", result_report)
        return report


async def _run_with_cleanup() -> TickReport:
    """Close loop-bound clients after all tick work, including failure paths."""
    from src.orchestration.flow_budget import close_flow_reservations

    try:
        return await _run()
    finally:
        try:
            await close_flow_reservations()
        except Exception:
            # Cleanup must not replace the tick's original result or exception.
            # The helper already discarded the local client; Redis usage stays.
            logger.warning("orchestration tick: local flow budget client cleanup failed")


def handler(event: dict | None = None, context: object | None = None) -> dict:
    """EventBridge entrypoint. Returns a summary; raises only on total failure.

    A per-node failure is reported as `"status": "error"` with the counts, not
    raised — the tick did real work and the numbers should reach CloudWatch. A
    failure to run at all (no DB, bad credentials) raises, so Lambda records an
    invocation error and the EventBridge failure metric fires.
    """
    try:
        report = asyncio.run(_run_with_cleanup())
    except Exception:
        # Log the token even on total failure: a tick that could not run is
        # exactly what the smoke check needs to be able to see (R-NF3).
        logger.exception("%s status=fatal", TICK_REPORT_TOKEN)
        raise

    stall_report = _attached_stall_report(report)
    dispatch_report = _attached_dispatch_report(report)
    engine_command_report = _attached_engine_command_report(report)
    projection_report = _attached_projection_report(report)
    execution_runner_report = _attached_execution_runner_report(report)
    retirement_report = _attached_retirement_report(report)
    completion_report = getattr(report, "completion_report", None)

    summary = {
        # A failed detection, dispatch or engine-command pass makes the whole
        # invocation an error. An undelivered stall notification is a real failure
        # of this Lambda's job (R-Q9d), not a footnote on an otherwise-green tick —
        # and so is a dispatch that committed `running` and never reached the queue
        # (#4313), or a command that was applied and never acknowledged (#4527).
        #
        # A projection that never landed counts too (#5284): the tracker silently
        # drifting away from engine state is the defect this pass exists to end, so
        # it has to be visible in the one line the smoke check reads. Note this is
        # about *delivery*, not content — a refused or stale-declined projection is
        # a correct outcome and leaves the report successful.
        # `getattr`: `_TickReportStub` in tests/orchestration/test_tick.py predates the field.
        "status": "skipped_overlap"
        if getattr(report, "skipped_overlap", False)
        else "ok"
        if report.success
        and (stall_report is None or stall_report.success)
        and (dispatch_report is None or dispatch_report.success)
        and (engine_command_report is None or engine_command_report.success)
        and (projection_report is None or projection_report.success)
        and (execution_runner_report is None or execution_runner_report.success)
        and (retirement_report is None or retirement_report.success)
        and (completion_report is None or completion_report["errors"] == 0)
        else "error",
        "nodes_examined": report.nodes_examined,
        "transitions_effected": report.transitions_effected,
        "transitions_rejected": report.transitions_rejected,
        "errors": report.errors,
        "lost_races": report.lost_races,
        "pages_read": report.pages_read,
        "truncated": report.truncated,
        "orgs": len(report.per_org),
        "blocked_nodes": len(report.blocked),
    }

    # Issue #4211 — detection counters, on the same greppable `tick_report` line so
    # "did anything stall?" is answerable from the one line the smoke check already
    # looks for, rather than needing a second query.
    if stall_report is not None:
        summary.update(
            {
                "stalls_detected": stall_report.stalls_detected,
                "halts_detected": stall_report.halts_detected,
                "notifications_sent": stall_report.notifications_sent,
                "notifications_failed": stall_report.notifications_failed,
                "stall_errors": stall_report.errors,
            }
        )

    # Issue #4313 — dispatch counters, on the same greppable `tick_report` line.
    # `dispatched` is the field an operator uses to confirm the new code is live:
    # only this code emits it, so its presence in
    # /aws/lambda/adp-<env>-orchestration-tick is the deploy verification the
    # issue's Deployment section calls for. Not optional polish.
    if dispatch_report is not None:
        summary.update(
            {
                "dispatches_attempted": dispatch_report.dispatches_attempted,
                "dispatched": dispatch_report.dispatched,
                "genesis_refused": dispatch_report.genesis_refused,
                "dispatch_undispatchable": dispatch_report.undispatchable,
                "dispatch_publish_failed": dispatch_report.publish_failed,
                "dispatch_errors": dispatch_report.errors,
                "dispatch_capped": dispatch_report.capped,
                "dispatch_enabled": dispatch_report.enabled,
            }
        )

    # Issue #4527 — engine-command counters, on the same greppable `tick_report`
    # line. `commands_applied` is what an operator reads to confirm the bridge is
    # live, and `command_acks_failed` is what tells them a human was left without a
    # reply; neither is discoverable anywhere else, because a refusal is only ever
    # shown to the commenter.
    if engine_command_report is not None:
        summary.update(
            {
                "commands_read": engine_command_report.commands_read,
                "commands_applied": engine_command_report.commands_applied,
                "commands_refused": engine_command_report.commands_refused,
                "command_consumes_failed": engine_command_report.consumes_failed,
                "command_acks_posted": engine_command_report.acks_posted,
                "command_acks_failed": engine_command_report.acks_failed,
                "command_errors": engine_command_report.errors,
                "commands_capped": engine_command_report.capped,
                "commands_enabled": engine_command_report.enabled,
            }
        )

    # Issue #5284 — tracker-projection counters, on the same greppable `tick_report`
    # line. `projections_written` is what an operator reads to confirm the projection
    # is live (only this code emits it, so its presence in
    # /aws/lambda/adp-<env>-orchestration-tick is the deploy verification AC5 asks
    # for), and `projections_unchanged` is what distinguishes "nothing moved, so
    # nothing to write" from "we could not write" — the two look identical in a bare
    # zero, and conflating them is how a dead projection reads as a healthy one.
    if projection_report is not None:
        summary.update(
            {
                "projection_flows_examined": projection_report.flows_examined,
                "projections_written": projection_report.projections_written,
                "projections_unchanged": projection_report.projections_unchanged,
                "projections_refused": projection_report.projections_refused,
                "projections_stale": projection_report.projections_stale,
                "projections_failed": projection_report.projections_failed,
                "projection_errors": projection_report.errors,
                "projections_capped": projection_report.capped,
                "projections_enabled": projection_report.enabled,
            }
        )

    if execution_runner_report is not None:
        summary.update(
            {
                "execution_runner_enabled": execution_runner_report.enabled,
                "executions_examined": execution_runner_report.examined,
                "execution_effects_attempted": execution_runner_report.effects_attempted,
                "execution_effects_succeeded": execution_runner_report.effects_succeeded,
                "execution_effects_failed": execution_runner_report.effects_failed,
                "execution_effects_uncertain": execution_runner_report.effects_uncertain,
                "executions_advanced": execution_runner_report.advanced,
                "executions_blocked": execution_runner_report.blocked,
                "execution_conflicts": execution_runner_report.conflicts,
                "execution_notifications_failed": execution_runner_report.notifications_failed,
                # Durable undeliverable notices (retries exhausted or an uncertain send
                # that cannot be re-asked). Visible without failing the tick, because
                # no new failure occurred and no retry would clear it.
                "execution_notifications_unresolved": execution_runner_report.notifications_unresolved,
                "execution_runner_errors": execution_runner_report.errors,
                "execution_runner_capped": execution_runner_report.capped,
            }
        )

    if retirement_report is not None:
        summary.update(
            {
                "retirement_mappings_examined": retirement_report.mappings_examined,
                "retirement_claims_acquired": retirement_report.claims_acquired,
                "retirement_retries_acquired": retirement_report.retries_acquired,
                "retirement_alerts_delivered": retirement_report.delivered,
                "retirement_alerts_failed": retirement_report.notifications_failed,
                "retirement_alert_errors": retirement_report.errors,
            }
        )

    if completion_report is not None:
        summary.update(completion_issues=completion_report["completed"], completion_errors=completion_report["errors"])

    result_report = getattr(report, "result_report", None)
    if result_report is not None:
        summary.update(
            results_examined=result_report.examined,
            results_advanced=result_report.advanced,
            results_waiting=result_report.waiting,
            result_errors=result_report.errors,
        )

    # Unconditional, single-line, machine-greppable. This is the line that proves
    # the schedule fired.
    logger.info("%s %s", TICK_REPORT_TOKEN, json.dumps(summary, sort_keys=True))

    _emit_metrics(report)

    if not report.success:
        logger.error(
            "orchestration tick completed with %d error(s) — see preceding tracebacks",
            report.errors,
        )

    if stall_report is not None and not stall_report.success:
        logger.error(
            "orchestration stall detection completed with %d error(s) and %d undelivered notification(s) — see preceding tracebacks",
            stall_report.errors,
            stall_report.notifications_failed,
        )

    if dispatch_report is not None and not dispatch_report.success:
        # A publish failure names its own recovery path so an operator reading this
        # line knows the node is not lost — #4211's detector will find it.
        logger.error(
            "orchestration dispatch completed with %d error(s) and %d unpublished dispatch(es) — "
            "affected nodes remain 'running' and are recoverable by the stall detector",
            dispatch_report.errors,
            dispatch_report.publish_failed,
        )

    if engine_command_report is not None and not engine_command_report.success:
        # Names both failure modes, because they need different responses: an
        # unconsumed marker re-applies (harmlessly) next wake, while an undelivered
        # ack means a human is waiting on a reply that will never arrive.
        logger.error(
            "orchestration engine commands completed with %d error(s), %d unconsumed marker(s) "
            "and %d undelivered acknowledgement(s) — unconsumed markers are retried on the next "
            "wake and re-application is a no-op, but the commenters of the undelivered acks were "
            "never told what happened",
            engine_command_report.errors,
            engine_command_report.consumes_failed,
            engine_command_report.acks_failed,
        )

    if projection_report is not None and not projection_report.success:
        # States the consequence and the recovery, because neither is obvious: no
        # engine state is affected (the flush runs after the transition commit and
        # its lock session touches no engine rows), and the queued operation is
        # retried on the next wake without moving its approved target. What a
        # reader must know is that until then the EPIC issue understates progress —
        # the exact condition #5284 was filed for.
        logger.error(
            "orchestration tracker projection completed with %d error(s) and %d undelivered update(s) — "
            "no node state, gate or dispatch is affected; the affected EPIC tracker regions remain stale "
            "and are retried against their original approved target on the next tick",
            projection_report.errors,
            projection_report.projections_failed,
        )

    return summary
