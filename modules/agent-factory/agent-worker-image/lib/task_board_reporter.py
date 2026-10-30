"""Retain the same sanitized board served by the Claude/Codex live feed."""

import json
import logging
import threading
from pathlib import Path

from lib import run_report

logger = logging.getLogger(__name__)


class TaskBoardReporter:
    def __init__(self, path, run_id, interval=10):
        self.path, self.run_id, self.interval = Path(path), run_id, interval
        self._stop = threading.Event()
        self._thread = None
        self._sent = None

    def publish(self):
        try:
            with self.path.open("rb") as source:
                raw = source.read(32769)
            if len(raw) > 32768:
                return
            event = json.loads(raw)
            if (not isinstance(event, dict) or event.get("version") != 1
                    or event.get("invocation_id") != self.run_id or event.get("kind") != "explanation"):
                return
            payload = event.get("payload") or {}
            if payload.get("progress", {}).get("category") != "plan" or not isinstance(payload.get("text"), str):
                return
            body = {"generation": event["generation"], "sequence": event["sequence"],
                    "observed_at": event["timestamp"], "text": payload["text"]}
            if body == self._sent:
                return
            receipt = run_report.request("/task-board", body, timeout=3)
            if receipt.get("recorded") is True:
                self._sent = body
        except Exception:
            # No raw board, credentials, or upstream response enters logs.
            # Reporting/credential-provider failures must not change the run's outcome.
            logger.debug("Task board snapshot unavailable; will retry")

    def _run(self):
        while not self._stop.wait(self.interval):
            self.publish()

    def __enter__(self):
        if run_report.enabled():
            self._thread = threading.Thread(target=self._run, name="task-board-report", daemon=True)
            self._thread.start()
        return self

    def __exit__(self, *_):
        if self._thread is not None:
            self._stop.set()
            self._thread.join()
            # Flush before terminal reporting closes this assignment.
            self.publish()
