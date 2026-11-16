"""Bounded bootstrap observations; never an input to authorization or recovery.

The existing generation-fenced journal carries these observations alongside real
effects. Progress cannot claim an effect, bypass a check or recover a reservation.
No exception text, command arguments, provider response or credential is recorded.
"""

from contextlib import contextmanager
from contextvars import ContextVar
from datetime import UTC, datetime
from functools import wraps
import json
import logging
from threading import Lock, get_ident
import time

CURRENT = ContextVar("bootstrap_progress", default=None)
LOGGER = logging.getLogger(__name__)
STAGES = ("3.1", "3.2", "3.3", "3.4", "3.5", "3.6", "3.7", "4", "5")
METRICS = frozenset(
    {
        "actor_cluster",
        "grant_inventory",
        "eks_read",
        "command",
        "sql",
        "authorization",
        "kubernetes",
    }
)


class BootstrapProgress:
    def __init__(self, *, clock=time.monotonic, now=lambda: datetime.now(UTC)):
        self.clock, self.now = clock, now
        self.owner = get_ident()
        self.lock = Lock()
        self.journal = None
        self.persisted = False
        self.last_flush = clock()
        self.steps, self.metrics = {}, {}
        self.grant_keys = ()
        self.active = None
        self.failed = None
        self.started_at = now().isoformat()
        self.stage_started = clock()
        self.advance("3.1")

    def advance(self, stage):
        if stage not in STAGES or self.failed is not None:
            return
        stamp = self.now().isoformat()
        if self.active:
            self.steps[self.active].update(
                state="completed",
                completed_at=stamp,
                elapsed_seconds=round(max(0, self.clock() - self.stage_started), 3),
            )
        self.active = stage
        self.stage_started = self.clock()
        self.steps[stage] = {"state": "running", "started_at": stamp}
        self.emit("stage_started")
        self.flush()

    def fail(self, error=None):
        if self.failed is not None or self.active is None:
            return
        self.failed = self.active
        self.steps[self.active].update(
            state="failed",
            failure_code=failure_code(error),
            completed_at=self.now().isoformat(),
            elapsed_seconds=round(max(0, self.clock() - self.stage_started), 3),
        )
        self.emit("stage_stopped")
        self.flush()

    def emit(self, event):
        LOGGER.info(
            json.dumps(
                {
                    "event": "bootstrap." + event,
                    "stage": self.active,
                    "generation": self.journal.generation if self.journal else None,
                    "observed_at": self.now().isoformat(),
                },
                sort_keys=True,
            )
        )

    def document(self):
        with self.lock:
            metrics = {key: dict(value) for key, value in self.metrics.items()}
        return {
            "version": 1,
            "started_at": self.started_at,
            "updated_at": self.now().isoformat(),
            "current_stage": self.active,
            "failed_stage": self.failed,
            "steps": {key: dict(value) for key, value in self.steps.items()},
            "metrics": metrics,
        }

    def flush(self):
        # SQL and the journal stay on their owning bootstrap thread. Telemetry
        # availability cannot suppress teardown or replace the original failure.
        if self.journal is None or not self.persisted or get_ident() != self.owner:
            return
        self.last_flush = self.clock()
        try:
            self.journal.observe_progress(self.document())
        except Exception:
            LOGGER.warning("bootstrap.progress_unavailable")

    def measure(self, name, elapsed, failed):
        if name not in METRICS:
            raise ValueError("unknown bootstrap metric")
        with self.lock:
            key = self.active + ":" + name
            value = self.metrics.setdefault(
                key, {"calls": 0, "seconds": 0, "failures": 0}
            )
            value["calls"] += 1
            value["seconds"] = round(value["seconds"] + max(0, elapsed), 6)
            value["failures"] += int(failed)
        if self.clock() - self.last_flush >= 30:
            self.flush()


def tracked_bootstrap(call):
    @wraps(call)
    def run(*args, **kwargs):
        if CURRENT.get() is not None:
            return call(*args, **kwargs)
        progress = BootstrapProgress()
        token = CURRENT.set(progress)
        try:
            return call(*args, **kwargs)
        except Exception as error:
            progress.fail(error)
            raise
        finally:
            CURRENT.reset(token)

    return run


def bind(journal):
    progress = CURRENT.get()
    if progress is not None:
        progress.journal = journal


def advance(stage):
    if (progress := CURRENT.get()) is not None:
        progress.advance(stage)


def fail(error=None):
    if (progress := CURRENT.get()) is not None:
        progress.fail(error)


def detach():
    """Registration closes the claim; no later telemetry can reopen it."""
    if (progress := CURRENT.get()) is not None:
        progress.journal = None


def journal_observation(journal, document):
    progress = CURRENT.get()
    if progress is not None and progress.journal is journal:
        if progress.active == "3.2" and progress.failed is None and progress.grant_keys:
            progress.steps["3.2"].update(
                total_items=len(progress.grant_keys),
                completed_items=sum(
                    document.get(key, {}).get("phase") in {"granted", "adopted"}
                    for key in progress.grant_keys
                ),
            )
        progress.persisted = True
        progress.last_flush = progress.clock()
        return progress.document()
    return None


@contextmanager
def measure(name, *, progress=None):
    progress = progress or CURRENT.get()
    started, failed = time.monotonic(), True
    try:
        yield
        failed = False
    finally:
        if progress is not None:
            progress.measure(name, time.monotonic() - started, failed)


def timed(name):
    def decorate(call):
        @wraps(call)
        def run(*args, **kwargs):
            with measure(name):
                return call(*args, **kwargs)

        return run

    return decorate


def acquisition_items(keys):
    if (progress := CURRENT.get()) is not None:
        progress.grant_keys = tuple(keys)


def failure_code(error):
    """Map bounded exception metadata to fixed public messages, never raw text."""
    for _ in range(8):
        if error is None:
            break
        response = getattr(error, "response", {})
        payload = response.get("Error") if isinstance(response, dict) else None
        code = payload.get("Code") if isinstance(payload, dict) else None
        if (
            code in ("ExpiredToken", "ExpiredTokenException", "InvalidClientTokenId")
            or getattr(error, "status", None) == 401
        ):
            return "authentication_expired"
        if (
            code in ("AccessDenied", "AccessDeniedException", "UnauthorizedOperation")
            or getattr(error, "status", None) == 403
        ):
            return "permission_denied"
        if isinstance(error, TimeoutError):
            return "request_timeout"
        error = getattr(error, "__cause__", None)
    return "step_refused"
