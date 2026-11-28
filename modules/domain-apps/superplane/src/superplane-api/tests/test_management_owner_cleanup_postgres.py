"""Owner cleanup retains the installed management routing after execution ends."""

# ruff: noqa: F811
import pytest

from app.services import cancelled_execution_cleanup as cleanup
from superplane_executor import registered_target
from tests.test_management_execution_flow_postgres import (
    management_run as management_run,
)
from tests.test_nebius_execution_postgres import (
    installation_postgres_url as installation_postgres_url,
    ledger as ledger,
    lifecycle as lifecycle,
    nebius_run as nebius_run,
    registered as registered,
)
from tests.test_owner_completed_cleanup_postgres import (
    test_joined_history_uses_real_operator_gateway_receipt as exercise_cleanup,
)

pytest_plugins = ("tests.test_controller_deployment_postgres",)


@pytest.mark.parametrize("nebius_run", ["nebius", "aws-native"], indirect=True)
@pytest.mark.parametrize("receipt", [True, False])
async def test_owner_observes_original_nodes_through_management_issuer(
    management_run, monkeypatch, receipt
):
    c = management_run
    # Registration is external to this fixture; use its installed member receipt
    # for owner recovery as well as the original issue execution.
    monkeypatch.setattr(cleanup, "require_current", registered_target.require_current)
    original = c.invoke
    cleanup_start = []

    async def invoke(action=None, **kwargs):
        result = await original(action, **kwargs)
        if action and action.startswith("finalize-node-"):
            for _ in range(8):
                result = await original()
                if next(
                    r["observed"] for r in result["requests"] if r["action"] == action
                ):
                    break
            else:
                pytest.fail("original node did not finalize")
            cleanup_start[:] = [len(c.management_calls)]
        return result

    c.invoke = invoke
    await exercise_cleanup(c, monkeypatch, receipt, True)
    reads = c.management_calls[cleanup_start[0] :]
    assert reads and all(method == "GET" for method, _ in reads)
    assert {path for _, path in reads} == {
        "/api/v1/nodes/mi-" + f"{i:017x}" for i in range(2)
    }
