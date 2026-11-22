"""An operation that never reaches a worker must say why, in the logs alone.

Live incident (2026-11-20): a freshly approved provision operation sat in
`running` for 13+ minutes with no `harness_operation_leases` row, and nothing in
the API's logs could say whether its dispatch-outbox row was never written,
written but filtered out before claim, refused at delivery, or dispatched to a
worker that never acquired a lease. Each test here pins one of those decision
points to a log line naming the operation and the reason. Control flow is
unchanged; these tests also assert that.
"""

import asyncio
import logging
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from alembic import command
from alembic.config import Config
from app.adapters import operation_dispatch
from app.adapters.operation_dispatch import (
    OperationDispatcher,
    _dispatch_receipt_problems,
)
from app.config import settings
from app.services import provisioning as prov

from tests.test_installation_postgres import (  # noqa: F401
    installation_postgres_url,
    isolated_database,
)

LOGGER = "app.adapters.operation_dispatch"


def _operation(operation_id="op-1", **overrides):
    row = {
        "operation_id": operation_id,
        "job_id": "job",
        "attempt_id": "attempt",
        "org_id": "org",
        "workspace_id": "workspace",
        "action": "provision",
        "request_payload": "payload",
        "plan_digest": "digest",
        "state": "pending",
    }
    row.update(overrides)
    return row


class _Connection:
    """One fake serving both the operation and the domain database."""

    def __init__(self, *, outbox_rows=(), workspace=None, details=()):
        self.outbox_rows = list(outbox_rows)
        self.workspace = workspace
        self.details = list(details)
        self.operation = None

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_):
        return False

    async def fetch(self, query, *_):
        if query.startswith("SELECT o.* FROM harness_dispatch_outbox"):
            return self.outbox_rows
        if query.startswith("SELECT b.operation_id, b.attempts"):
            return self.details
        raise AssertionError(f"unexpected fetch: {query}")

    async def fetchrow(self, query, *_):
        if "FROM workspaces" in query:
            return self.workspace
        if "FROM harness_operations" in query:
            return self.operation
        raise AssertionError(f"unexpected fetchrow: {query}")

    async def fetchval(self, query, *_):
        # Every secondary registration route (partial apply, controller
        # deployment, lifecycle control) answers "not registered".
        return False


class _Outbox:
    def __init__(self, report):
        self.report = report
        self.calls = []

    async def drain_once(self, connection, executor, *, limit, operation_ids):
        self.calls.append(operation_ids)
        return self.report


def _dispatcher(connection, report=None):
    dispatcher = OperationDispatcher(
        lambda: connection,
        SimpleNamespace(post=AsyncMock()),
        domain_connect=lambda: connection,
        policy_for=lambda _: SimpleNamespace(adp_org_id="tenant"),
    )
    dispatcher.outbox = _Outbox(
        report
        or SimpleNamespace(delivered=0, failed=0, exhausted=0, handled=0)
    )
    dispatcher.outbox._max_attempts = 5
    return dispatcher


@pytest.fixture
def dispatch_on(monkeypatch):
    monkeypatch.setattr(settings, "superplane_operation_dispatch_enabled", True)
    monkeypatch.setattr(operation_dispatch, "decode_payload", lambda _: SimpleNamespace(parameters={}))
    monkeypatch.setattr(operation_dispatch, "payload_digest", lambda _: "digest")


def _messages(caplog):
    return [record.getMessage() for record in caplog.records if record.name == LOGGER]


async def test_migration_preserves_existing_dispatch_diagnostics(
    isolated_database, dispatch_on, monkeypatch, caplog  # noqa: F811
):
    _, _, url, _, _, _ = isolated_database
    monkeypatch.setattr(settings, "database_url", url)
    logger = logging.getLogger(LOGGER)
    assert not logger.disabled
    root = logging.getLogger()
    handlers, level = root.handlers[:], root.level
    path = Path(__file__).resolve().parents[1]
    config = Config(str(path / "alembic.ini"))
    config.set_main_option("script_location", str(path / "alembic"))
    try:
        await asyncio.to_thread(command.upgrade, config, "head")
    finally:
        root.handlers = handlers
        root.setLevel(level)
    assert not logger.disabled
    connection = _Connection(outbox_rows=[_operation("op-after-migration")])
    dispatcher = _dispatcher(connection)
    with caplog.at_level(logging.INFO, logger=LOGGER):
        await dispatcher.drain_once()
    assert dispatcher.outbox.calls == [()]
    [line] = [message for message in _messages(caplog) if "not eligible" in message]
    assert "operation_id=op-after-migration" in line
    assert "workspace not found for organization" in line


# ---------------------------------------------------------------------------
# drain_once: rows filtered out before claim
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_drain_logs_row_whose_workspace_does_not_name_the_operation(
    dispatch_on, caplog
):
    """The prime suspect: an outbox row silently dropped by `_domain_registration`."""
    connection = _Connection(
        outbox_rows=[_operation("op-stuck")],
        workspace={
            "status": "Provisioning",
            "is_default": False,
            "cluster_id": None,
            "provisioning_operation_id": "some-other-op",
            "teardown_operation_id": None,
            "adp_org_id": "tenant",
        },
    )
    dispatcher = _dispatcher(connection)
    with caplog.at_level(logging.INFO, logger=LOGGER):
        await dispatcher.drain_once()

    # Behaviour unchanged: the row is still withheld from the claim.
    assert dispatcher.outbox.calls == [()]
    [line] = [m for m in _messages(caplog) if "not eligible" in m]
    assert "operation_id=op-stuck" in line
    assert "action=provision" in line
    assert "workspace does not name this provision operation" in line
    assert "provisioning_operation_id=some-other-op" in line


@pytest.mark.asyncio
async def test_drain_logs_row_whose_workspace_is_missing(dispatch_on, caplog):
    connection = _Connection(outbox_rows=[_operation("op-orphan")], workspace=None)
    dispatcher = _dispatcher(connection)
    with caplog.at_level(logging.INFO, logger=LOGGER):
        await dispatcher.drain_once()

    assert dispatcher.outbox.calls == [()]
    [line] = [m for m in _messages(caplog) if "not eligible" in m]
    assert "operation_id=op-orphan" in line
    assert "workspace not found for organization" in line


@pytest.mark.asyncio
async def test_drain_logs_when_registered_rows_are_refused_by_the_claim(
    dispatch_on, caplog
):
    """Registered but unclaimed: name the claim predicate that refused each row."""
    connection = _Connection(
        outbox_rows=[_operation("op-a"), _operation("op-b"), _operation("op-c")],
        workspace={
            "status": "Provisioning",
            "provisioning_operation_id": None,
            "teardown_operation_id": None,
            "adp_org_id": "tenant",
        },
        details=[
            {"operation_id": "op-a", "attempts": 0, "claimed_until": None,
             "last_error": None, "reservation_state": None},
            {"operation_id": "op-b", "attempts": 1, "claimed_until": None,
             "last_error": "boom", "reservation_state": "released"},
            {"operation_id": "op-c", "attempts": 5, "claimed_until": None,
             "last_error": "executor reported delivery not durable",
             "reservation_state": "confirmed"},
        ],
    )

    async def registered(row):
        return {"adp_org_id": "tenant"}, None

    dispatcher = _dispatcher(connection)
    dispatcher._domain_registration_with_reason = registered
    with caplog.at_level(logging.INFO, logger=LOGGER):
        await dispatcher.drain_once()

    assert dispatcher.outbox.calls == [("op-a", "op-b", "op-c")]
    messages = _messages(caplog)
    assert any("candidates=3 eligible=3 delivered=0" in m for m in messages)
    unclaimable = [m for m in messages if "not claimable" in m]
    assert len(unclaimable) == 3
    assert "op-a" in unclaimable[0] and "no approval-consumption row" in unclaimable[0]
    assert "op-b" in unclaimable[1] and "reservation_state=released" in unclaimable[1]
    assert "op-c" in unclaimable[2] and "attempts exhausted (5/5)" in unclaimable[2]


@pytest.mark.asyncio
async def test_drain_does_not_query_claim_diagnostics_when_rows_were_handled(
    dispatch_on, caplog
):
    connection = _Connection(outbox_rows=[_operation("op-a")])

    async def registered(row):
        return {"adp_org_id": "tenant"}, None

    dispatcher = _dispatcher(
        connection, SimpleNamespace(delivered=1, failed=0, exhausted=0, handled=1)
    )
    dispatcher._domain_registration_with_reason = registered
    # A `None` diagnostics result would raise if iterated; reaching it fails the test.
    connection.details = None
    with caplog.at_level(logging.INFO, logger=LOGGER):
        report = await dispatcher.drain_once()

    assert report.delivered == 1
    assert not [m for m in _messages(caplog) if "not claimable" in m]


@pytest.mark.asyncio
async def test_claim_diagnostics_failure_never_fails_the_pass(dispatch_on, caplog):
    connection = _Connection(outbox_rows=[_operation("op-a")])

    async def registered(row):
        return {"adp_org_id": "tenant"}, None

    async def broken_fetch(query, *_):
        if query.startswith("SELECT b.operation_id"):
            raise RuntimeError("database went away")
        return [_operation("op-a")]

    connection.fetch = broken_fetch
    dispatcher = _dispatcher(connection)
    dispatcher._domain_registration_with_reason = registered
    with caplog.at_level(logging.INFO, logger=LOGGER):
        report = await dispatcher.drain_once()

    assert report.handled == 0
    assert any("diagnostics unavailable" in m for m in _messages(caplog))


@pytest.mark.asyncio
async def test_domain_registration_keeps_its_single_value_contract():
    """Other callers (bootstrap observer, dispatch recovery) read a bare value."""
    dispatcher = OperationDispatcher(lambda: None, SimpleNamespace(post=AsyncMock()))
    assert await dispatcher._domain_registration(_operation()) is None
    assert await dispatcher._domain_registration_with_reason(_operation()) == (
        None,
        "no domain database configured",
    )


# ---------------------------------------------------------------------------
# deliver: refusals after claim
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_deliver_logs_refusal_for_an_operation_no_longer_runnable(
    dispatch_on, caplog
):
    connection = _Connection()
    connection.operation = _operation("op-done", state="succeeded")
    dispatcher = _dispatcher(connection)
    with caplog.at_level(logging.INFO, logger=LOGGER):
        assert await dispatcher.deliver(SimpleNamespace(operation_id="op-done")) is False

    [line] = [m for m in _messages(caplog) if "delivery refused" in m]
    assert "operation_id=op-done" in line and "state=succeeded" in line


@pytest.mark.asyncio
async def test_deliver_logs_refusal_for_missing_registration(dispatch_on, caplog):
    connection = _Connection(workspace=None)
    connection.operation = _operation("op-x")
    dispatcher = _dispatcher(connection)
    with caplog.at_level(logging.INFO, logger=LOGGER):
        assert await dispatcher.deliver(SimpleNamespace(operation_id="op-x")) is False

    [line] = [m for m in _messages(caplog) if "delivery refused" in m]
    assert "no domain registration" in line
    assert "workspace not found for organization" in line
    dispatcher.transport.post.assert_not_called()


@pytest.mark.asyncio
async def test_deliver_names_the_envelope_fields_that_differ(dispatch_on, caplog):
    connection = _Connection()
    connection.operation = _operation("op-x")

    async def registered(row):
        return {"adp_org_id": "tenant"}, None

    dispatcher = _dispatcher(connection)
    dispatcher._domain_registration_with_reason = registered
    envelope = SimpleNamespace(**{**_operation("op-x"), "attempt_id": "stale"})
    with caplog.at_level(logging.INFO, logger=LOGGER):
        assert await dispatcher.deliver(envelope) is False

    [line] = [m for m in _messages(caplog) if "delivery refused" in m]
    assert "fields=attempt_id" in line
    dispatcher.transport.post.assert_not_called()


# ---------------------------------------------------------------------------
# _dispatch: the receipt, and the invocation id that links to the worker
# ---------------------------------------------------------------------------


def _request():
    return {
        "domain": "superplane",
        "mode": "execution",
        "operation_id": "op-1",
        "job_id": "job",
        "attempt_id": "attempt",
        "org_id": "org",
        "workspace_id": "workspace",
    }


def _receipt(**overrides):
    receipt = {
        **_request(),
        "version": 1,
        "domain_org_id": "org",
        "adp_org_id": "tenant",
        "status": "pending",
        "invocation_id": "domain-abc",
        "principal": "domain-abc#1",
        "not_after": (datetime.now(UTC) + timedelta(minutes=2)).isoformat(),
    }
    receipt.update(overrides)
    return receipt


POLICY = SimpleNamespace(adp_org_id="tenant")


@pytest.mark.asyncio
async def test_accepted_dispatch_logs_the_worker_invocation_id(dispatch_on, caplog):
    """The pairing that links an operation to the gateway's `<invocation>#1` logs."""
    dispatcher = _dispatcher(_Connection())
    dispatcher.transport.post = AsyncMock(return_value=_receipt())
    with caplog.at_level(logging.INFO, logger=LOGGER):
        assert await dispatcher._dispatch(_request(), POLICY) is True

    [line] = [m for m in _messages(caplog) if "Operation dispatched" in m]
    assert "operation_id=op-1" in line
    assert "invocation_id=domain-abc" in line


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("overrides", "problem"),
    [
        ({"status": "running"}, "status='running'"),
        ({"adp_org_id": "other"}, "adp_org_id"),
        ({"principal": "domain-abc#2"}, "principal"),
        ({"invocation_id": ""}, "invocation_id"),
        ({"attempt_id": "other"}, "attempt_id_mismatch"),
        (
            {"not_after": (datetime.now(UTC) - timedelta(seconds=1)).isoformat()},
            "not_after_expired",
        ),
        ({"not_after": "2026-01-01T00:00:00"}, "not_after_naive"),
        ({"not_after": "not-a-time"}, "not_after_unparseable"),
    ],
)
async def test_rejected_receipt_names_the_failed_check(
    dispatch_on, caplog, overrides, problem
):
    dispatcher = _dispatcher(_Connection())
    dispatcher.transport.post = AsyncMock(return_value=_receipt(**overrides))
    with caplog.at_level(logging.INFO, logger=LOGGER):
        assert await dispatcher._dispatch(_request(), POLICY) is False

    [line] = [m for m in _messages(caplog) if "receipt rejected" in m]
    assert "operation_id=op-1" in line
    assert problem in line
    assert not [m for m in _messages(caplog) if "Operation dispatched" in m]


def test_receipt_check_accepts_exactly_a_valid_receipt():
    assert _dispatch_receipt_problems(_receipt(), _request(), POLICY) == []
    missing = _receipt()
    del missing["not_after"]
    assert _dispatch_receipt_problems(missing, _request(), POLICY) == [
        "not_after_unparseable"
    ]
    assert _dispatch_receipt_problems([], _request(), POLICY) == ["receipt_not_object"]


# ---------------------------------------------------------------------------
# provisioning._start: whether the operation and outbox rows were committed
# ---------------------------------------------------------------------------

PROV_LOGGER = "app.services.provisioning"


class _Facade:
    def __init__(self, *, result=None, raises=None):
        self.result, self.raises = result, raises

    async def open_operation(self, **_):
        if self.raises is not None:
            raise self.raises
        return self.result

    async def report_progress(self, operation_id):  # pragma: no cover - unused
        raise AssertionError("not called")


@pytest.fixture
def admission_on(monkeypatch):
    monkeypatch.setattr(settings, "superplane_operation_dispatch_enabled", True)
    previous = prov.get_operation_facade()
    yield
    prov.set_operation_facade(previous)


@pytest.mark.asyncio
async def test_admission_success_logs_both_ids_and_committed_outbox(
    admission_on, caplog
):
    prov.set_operation_facade(
        _Facade(result=prov.OperationProgress(operation_id="server-op", state="pending"))
    )
    with caplog.at_level(logging.INFO, logger=PROV_LOGGER):
        await prov.start_planned_provision(
            operation_id="client-key", workspace_id="ws", org_id="org", parameters={}
        )

    [line] = [r.getMessage() for r in caplog.records if r.name == PROV_LOGGER]
    assert "server-op" in line
    assert "idempotency_key=client-key" in line
    assert "dispatch-outbox rows committed" in line


@pytest.mark.asyncio
async def test_admission_failure_logs_that_nothing_was_committed(
    admission_on, caplog
):
    prov.set_operation_facade(
        _Facade(raises=prov.ProvisioningRefused("secret-ish caller text"))
    )
    with caplog.at_level(logging.INFO, logger=PROV_LOGGER):
        with pytest.raises(prov.ProvisioningRefused):
            await prov.start_planned_provision(
                operation_id="client-key", workspace_id="ws", org_id="org", parameters={}
            )

    [line] = [r.getMessage() for r in caplog.records if r.name == PROV_LOGGER]
    assert "no operation or dispatch-outbox row was committed" in line
    assert "idempotency_key=client-key" in line
    assert "error_type=ProvisioningRefused" in line
    # The refusal text is returned to the caller, not logged.
    assert "secret-ish caller text" not in caplog.text


@pytest.mark.asyncio
async def test_admission_unusable_report_is_logged_and_still_raises(
    admission_on, caplog
):
    prov.set_operation_facade(_Facade(result={"state": "pending"}))
    with caplog.at_level(logging.INFO, logger=PROV_LOGGER):
        with pytest.raises(prov.ProvisioningError):
            await prov.start_planned_provision(
                operation_id="client-key", workspace_id="ws", org_id="org", parameters={}
            )

    [line] = [r.getMessage() for r in caplog.records if r.name == PROV_LOGGER]
    assert "unusable report" in line and "report_type=dict" in line
