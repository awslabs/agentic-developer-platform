"""Advance one model-requested setup journal through the existing Product API.

This is provider waiting, not an agent/model loop. Every step rechecks native
scope and authority. A lost receipt escapes to the enclosing tool journal as
unknown; it never retries a submission or invents a successful outcome.
"""

from __future__ import annotations

import copy
from datetime import UTC, datetime
import time
import uuid

from lib.task_run_client import TaskRunClientError


def run_setup(client, body, *, clock=time.time, sleep=time.sleep):
    if (client._binding.get("persona") != "agent-task-gpt-l5-service-setup"
            or set(body["payload"]) != {"action", "document"}
            or not isinstance(body["payload"]["document"], dict)):
        raise TaskRunClientError("Native setup execution request invalid")
    document = body["payload"]["document"]
    # Return well inside the host's 180s tool receipt bound. A pending journal
    # continues under a new confirmed tool call, never a new setup operation.
    # A configuration operation includes several live provider/authority reads.
    # Give that route up to 60s, instead of the generic 25s
    # HTTP timeout. Reserve half the 180s host receipt bound for publication,
    # control and settlement; never retry an operation whose response is lost.
    deadline = min(client._deadline - 15, clock() + 90)

    def operation(action):
        payload = {"action": action, **({"document": document} if action == "plan" else {})}
        response = client._post("l5-setup-operation", {
            **body, "operation_id": str(uuid.uuid4()), "payload": payload,
        }, run_bound=True, setup_timeout=max(0.001, min(60, deadline - clock())))
        evidence = response.get("evidence")
        if action == "plan" and isinstance(evidence, list) and any(
                e.get("kind") == "setup_document_validation" and e.get("value", {}).get("valid") is False
                and e.get("value", {}).get("changes_made") is False for e in evidence):
            return response, None
        journal = next((e.get("value") for e in evidence if e.get("kind") == "setup_execution"), None) if isinstance(evidence, list) else None
        if not isinstance(journal, dict) or not isinstance(journal.get("phase"), str):
            raise TaskRunClientError("Setup journal receipt missing")
        return response, journal

    def current():
        control = client.control({"schema_version": "1.0", "attempt": body["attempt"], "last_receipt_cursor": None})
        if (control.get("schema_version") != "1.0" or control.get("task_id") != body["attempt"]["run"]["task_id"]
                or control.get("attempt_valid") is not True or control.get("cancel_requested") is not False
                or type(control.get("pending_input_count")) is not int):
            raise TaskRunClientError("Setup Task authority changed")
        return control["pending_input_count"] == 0

    def progress(journal):
        message = journal.get("message") or f"Setup {journal['phase']}. Completed steps are retained."
        if journal.get("error"):
            message = f"Setup {journal['phase']}: {journal['error'].get('code', 'native gate')}. Completed steps are retained."
        report_id = str(uuid.uuid4())
        receipt = client.report({"schema_version": "1.0", "attempt": body["attempt"], "report_id": report_id,
            "event_type": "progress.updated", "producer_timestamp": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
            "data": {"stage": "analysis", "message": message[:2000]}})
        if receipt.get("schema_version") != "1.0" or receipt.get("report_id") != report_id or type(receipt.get("sequence")) is not int:
            raise TaskRunClientError("Setup progress receipt unconfirmed")

    if not current():
        return operation("stop")[0]
    response, journal = operation("status")

    def retained_response():
        result = copy.deepcopy(response)
        value = next(e["value"] for e in result["evidence"] if e["kind"] == "setup_execution")
        if journal["phase"] != "ready" and not journal.get("stopped") and not (journal.get("error") and not journal["error"].get("retryable")):
            value["pending"] = True
        return result

    plan = journal.get("plan")
    if plan and plan.get("document") != document:
        raise TaskRunClientError("Retained setup plan differs; do not replace it")
    if journal.get("stopped") or journal.get("error") and not journal["error"].get("retryable"):
        return response
    if not plan and not journal.get("pending") and journal["phase"] != "ready":
        if not current():
            return operation("stop")[0]
        if deadline - clock() < 60:
            return retained_response()
        response, journal = operation("plan")
        if journal is None:
            return response
    previous = None
    while True:
        # Return the last confirmed journal before starting another request.
        # Control/report requests retain their ordinary 25s transport bound.
        if clock() >= deadline - 25:
            return retained_response()
        marker = (journal["phase"], str(journal.get("error")), journal.get("stopped"))
        if marker != previous:
            progress(journal)
            previous = marker
        if journal["phase"] == "ready" or journal.get("stopped") or journal.get("error") and not journal["error"].get("retryable"):
            return response
        if not current():
            return operation("stop")[0]
        if clock() >= deadline:
            return retained_response()
        if journal["phase"] == "verifying" or journal.get("pending") or journal.get("error", {}).get("retryable"):
            sleep(min(5, max(0, deadline - clock())))
            if not current():
                return operation("stop")[0]
            if clock() >= deadline:
                continue
        # Never begin another mutation with a shortened timeout just because a
        # previous phase used most of this round. Return its confirmed journal;
        # a later tool call advances the same setup under fresh Task authority.
        if journal["phase"] in {"validating", "configuring", "authorizing", "testing"} and deadline - clock() < 60:
            return retained_response()
        response, journal = operation("advance")
