"""Capture the Crew home once more before the machine stops (#8379).

Both stop paths fence host authority at admission (the API for an owner stop, the scheduler for
an idle stop); the controller then observes and stops the instance in ``state.reconcile_state``.
Between the fence and ``StopInstances`` the machine is still up, so the controller asks the host
to run ``checkpoint_crew_host.py --mode final`` (quiesced capture, direct-to-S3 upload, gateway
verification) and waits a bounded time for its one-line JSON verdict. The outcome is recorded as
a ``DevBoxEvent`` on the stop operation:

* ``pre_stop_checkpoint_verified`` / ``_unchanged`` — the owner's latest verified checkpoint now
  covers the home as it was at the stop (or already did);
* ``pre_stop_checkpoint_failed`` — the host refused, timed out or could not be reached;
* ``pre_stop_checkpoint_skipped`` — a Crew box that never reached ``crew_ready`` (nothing to save),
  or the host's current bootstrap explicitly disabled optional checkpoint storage.

The stop proceeds in every case (fail-open): the retained workspace disk still holds the home,
the periodic timer's last checkpoint remains the recovery point, and a stop that could never
complete would leave the owner paying for a machine they asked to stop. Non-Crew boxes are not
touched and record nothing.

Fail-open is the right availability choice and stays. Failing SILENTLY was not: between
2026-11-06 and 2026-11-10 the owner's box recorded 33 consecutive ``pre_stop_checkpoint_failed``
rows (its Crew home had crossed the archive size bound) and the only trace was a row the owner
cannot read plus a line in this pod's log. Two things changed, neither of them blocking a stop:

* the refusal class and message the helper printed are stored on the event as ``detail``, and
  ``src.cloud_desktop.checkpoint_health`` serves them to the owner with the box (GET
  /cloud-desktops), together with the age of the last verified capture;
* the length of the current run of failed captures for the box is published as the CloudWatch
  gauge ``ADP/DevBox PreStopCheckpointFailureStreak`` (0 after a verified or unchanged capture),
  which the dev-box ``checkpoint-failure-streak`` alarm pages on. A metric failure is logged only.
"""

import asyncio
import json
import logging

from botocore.exceptions import BotoCoreError, ClientError
from sqlalchemy import select
from src.shared.models.base import new_uuid, utcnow
from src.shared.models.dev_box import DevBoxEvent

logger = logging.getLogger("dev-box-controller")

FINAL_CAPTURE_COMMAND = "python3 -I /opt/adp/crew/checkpoint_crew_host.py --mode final"
PRE_STOP_CHECKPOINT_TIMEOUT_SECONDS = 150
PRE_STOP_CHECKPOINT_POLL_SECONDS = 5
OUTCOMES = ("verified", "unchanged", "failed", "skipped")
EVENT_PREFIX = "pre_stop_checkpoint_"
DETAIL_LIMIT = 200            # DevBoxEvent.detail is String(200)
STREAK_WINDOW = 50            # rows read to measure the current run of failed captures
METRIC_NAMESPACE = "ADP/DevBox"
FAILURE_STREAK_METRIC = "PreStopCheckpointFailureStreak"
HELPER_FAILURE_PREFIX = "Crew host checkpoint failed: "


def pre_stop_outcome(result):
    """Map an SSM invocation result to an outcome; anything but a clean verdict is ``failed``."""
    if result is None or result.get("Status") != "Success":
        return "failed"
    lines = [line for line in (result.get("StandardOutputContent") or "").splitlines() if line.strip()]
    try:
        verdict = json.loads(lines[-1]) if lines else {}
    except ValueError:
        return "failed"
    status = verdict.get("status") if isinstance(verdict, dict) else None
    if verdict == {"status": "skipped", "mode": "final", "reason": "crew_checkpoints_disabled"}:
        return "skipped"
    return status if status in ("verified", "unchanged") else "failed"


def refusal_detail(result):
    """The helper's own refusal class and message, bounded and on one line; ``None`` when it said nothing.

    The helper prints ``Crew host checkpoint failed: <Class>: <message>`` on stderr (and a JSON
    verdict on stdout). Those strings come from a fixed vocabulary written by our own code —
    "CheckpointRefused: Crew home exceeds the checkpoint size bound" is the one that cost the owner
    five days — so the text is safe to show them. It is still collapsed to a single line of at most
    ``DETAIL_LIMIT`` characters rather than trusted for length.
    """
    if result is None:
        return "Timeout: the host did not answer the final capture"
    for stream in ("StandardErrorContent", "StandardOutputContent"):
        for line in reversed((result.get(stream) or "").splitlines()):
            text = " ".join(line.split())
            if text.startswith(HELPER_FAILURE_PREFIX):
                return text[len(HELPER_FAILURE_PREFIX):][:DETAIL_LIMIT] or None
    status = result.get("Status")
    return f"The host command ended {status}"[:DETAIL_LIMIT] if status and status != "Success" else None


async def failure_streak(db, box):
    """How many of this box's most recent pre-stop captures failed in a row (0 when the last one did not)."""
    recent = list(
        (
            await db.scalars(
                select(DevBoxEvent.event_type)
                .where(
                    DevBoxEvent.box_id == box.id,
                    DevBoxEvent.user_id == box.user_id,
                    DevBoxEvent.org_id == box.org_id,
                    DevBoxEvent.deployment_id == box.deployment_id,
                    DevBoxEvent.event_type.startswith(EVENT_PREFIX),
                )
                .order_by(DevBoxEvent.created_at.desc(), DevBoxEvent.id.desc())
                .limit(STREAK_WINDOW)
            )
        ).all()
    )
    streak = 0
    for event_type in recent:
        if event_type != f"{EVENT_PREFIX}failed":
            break
        streak += 1
    return streak


def publish_failure_streak(cloudwatch, streak):
    """Publish the streak gauge; never raises and never delays the stop. True when it was accepted.

    No dimensions, deliberately (the gateway's alarm convention, modules/gateway/infra/modules/
    budget-lambda/alarms.tf): CloudWatch cannot alarm on a ``SEARCH()`` expression, so a per-box
    dimension would make the metric un-alarmable and mint one paid custom metric per box. The alarm
    only needs "captures keep failing"; which box is in the event rows and in this pod's log.
    """
    if cloudwatch is None:
        return False
    try:
        cloudwatch.put_metric_data(
            Namespace=METRIC_NAMESPACE,
            MetricData=[{"MetricName": FAILURE_STREAK_METRIC, "Value": float(streak), "Unit": "Count", "Timestamp": utcnow()}],
        )
    except (OSError, BotoCoreError, ClientError) as error:
        logger.warning("dev-box pre-stop checkpoint streak not published: streak=%s error=%s", streak, type(error).__name__)
        return False
    return True


async def capture_before_stop(session_factory, ssm, *, box, instance, operation, lease=None, cloudwatch=None):
    """Run the host's final capture and record the outcome; returns the outcome name."""
    if box.profile != "crew" or ssm is None:
        return None   # not a Crew home, or a controller without SSM: the feature is inert, nothing recorded
    detail = None
    if instance.readiness_class != "crew_ready" or not instance.provider_instance_id:
        outcome = "skipped"
    else:
        outcome, detail = await _run_final_capture(ssm, instance.provider_instance_id, lease)
    async with session_factory() as db:
        db.add(DevBoxEvent(
            id=new_uuid(), box_id=box.id, user_id=box.user_id, org_id=box.org_id, deployment_id=box.deployment_id,
            machine_generation=operation.machine_generation, operation_id=operation.id,
            event_type=f"{EVENT_PREFIX}{outcome}", created_at=utcnow(), detail=detail,
        ))
        await db.commit()
        streak = await failure_streak(db, box)
    # A verified or unchanged capture publishes 0 so the alarm returns to OK by itself. A skipped
    # capture (a box with nothing to save) leaves the gauge alone rather than claiming health.
    if outcome != "skipped":
        publish_failure_streak(cloudwatch, streak)
    return outcome


async def _run_final_capture(ssm, instance_id, lease):
    try:
        command = await asyncio.to_thread(
            ssm.send_command, InstanceIds=[instance_id], DocumentName="AWS-RunShellScript",
            Parameters={"commands": [FINAL_CAPTURE_COMMAND], "executionTimeout": [str(PRE_STOP_CHECKPOINT_TIMEOUT_SECONDS + 20)]},
            CloudWatchOutputConfig={"CloudWatchOutputEnabled": False},
        )
    except (OSError, BotoCoreError, ClientError) as error:
        logger.warning("dev-box pre-stop checkpoint could not be requested: instance=%s error=%s", instance_id, type(error).__name__)
        return "failed", f"The controller could not ask the host for a final capture ({type(error).__name__})"
    command_id = command["Command"]["CommandId"]
    result = None
    try:
        async with asyncio.timeout(PRE_STOP_CHECKPOINT_TIMEOUT_SECONDS):
            while True:
                if lease is not None:
                    await lease()
                try:
                    result = await asyncio.to_thread(ssm.get_command_invocation, CommandId=command_id, InstanceId=instance_id)
                except ClientError as error:
                    if error.response.get("Error", {}).get("Code") != "InvocationDoesNotExist":
                        raise
                else:
                    if result.get("Status") not in {"Pending", "InProgress", "Delayed"}:
                        break
                await asyncio.sleep(PRE_STOP_CHECKPOINT_POLL_SECONDS)
    except TimeoutError:
        logger.warning("dev-box pre-stop checkpoint timed out: instance=%s command=%s", instance_id, command_id)
        return "failed", "Timeout: the host did not finish the final capture in time"
    except (OSError, BotoCoreError, ClientError) as error:
        logger.warning("dev-box pre-stop checkpoint could not be observed: instance=%s error=%s", instance_id, type(error).__name__)
        return "failed", f"The controller could not read the capture result ({type(error).__name__})"
    outcome = pre_stop_outcome(result)
    if outcome == "failed":
        # Secret-free, bounded: the helper names its refusal class on stderr (#8223 follow-up).
        logger.warning(
            "dev-box pre-stop checkpoint failed: instance=%s status=%s stdout=%r stderr=%r", instance_id, result.get("Status"),
            (result.get("StandardOutputContent") or "")[-200:], (result.get("StandardErrorContent") or "")[-400:],
        )
        return outcome, refusal_detail(result)
    return outcome, "Crew checkpoints are disabled for this deployment" if outcome == "skipped" else None
