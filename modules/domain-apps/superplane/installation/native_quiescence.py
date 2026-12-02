"""Read dormant projections through their exact closed native operation.

Executed inside the installed API using its existing composed database readers.
No workspace, operation, lease, receipt or budget is changed by this check.
"""

import asyncio
import hashlib
import json
import sys


def require(value):
    if not value:
        raise ValueError("workspace native closure is not independently settled")


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)


def document(value):
    return json.loads(value) if isinstance(value, str) else value


def closed_projection(
    workspace, operation, lease, outbox, consumption, receipt, accepted, budget
):
    """A terminal outcome is dormant, never evidence of provisioning success."""
    from harness_jobs.identity import (
        TERMINAL_STATES,
        OperationState,
        decode_payload,
        payload_digest,
    )

    require(
        all(
            row is not None
            for row in (
                operation,
                lease,
                outbox,
                consumption,
                receipt,
                accepted,
                budget,
            )
        )
    )
    operation_id = workspace["linked_operation_id"]
    identity = {
        "operation_id": operation_id,
        "org_id": workspace["org_id"],
        "workspace_id": workspace["id"],
    }
    require(workspace["status"] in {"Provisioning", "Teardown"})
    require(
        operation["action"]
        == ("provision" if workspace["status"] == "Provisioning" else "teardown")
    )
    require(
        OperationState(operation["state"]) in TERMINAL_STATES
        and operation["cleanup_required"] is False
    )
    require(type(operation["version"]) is int and operation["version"] > 0)
    for row in (operation, lease, outbox, consumption, receipt):
        require(all(row[key] == value for key, value in identity.items()))
    for row in (outbox, receipt, budget):
        require(all(row[key] == operation[key] for key in ("job_id", "attempt_id")))
    require(all(budget[key] == identity[key] for key in ("org_id", "workspace_id")))
    require(lease["closed_at"] is not None and lease["holder"] is None)
    require(type(lease["fence_token"]) is int and lease["fence_token"] > 0)
    claim = {
        "holder": lease["closed_holder"],
        "attempt_id": lease["closed_attempt_id"],
        "fence_token": lease["fence_token"],
    }
    require(claim["holder"] and claim["attempt_id"])
    require(
        receipt["claim_holder"] == claim["holder"]
        and receipt["claim_attempt_id"] == claim["attempt_id"]
        and receipt["claim_fence_token"] == claim["fence_token"]
    )
    require(
        receipt["delivered_at"] is not None
        and receipt["delivered_at"] >= lease["closed_at"]
    )
    require(outbox["delivered_at"] is not None or outbox["abandoned_at"] is not None)
    require(outbox["action"] == operation["action"])
    request = decode_payload(operation["request_payload"])
    require(
        payload_digest(request)
        == operation["plan_digest"]
        == consumption["plan_digest"]
    )
    require(
        request.action == operation["action"]
        and outbox["request_payload"] == operation["request_payload"]
    )
    accounting = document(receipt["accounting"])
    require(isinstance(accounting, dict) and accounting.get("version") == 1)
    require(all(accounting.get(key) == value for key, value in identity.items()))
    require(
        all(accounting.get(key) == operation[key] for key in ("job_id", "attempt_id"))
    )
    require(
        accounting.get("claim") == claim
        and accounting.get("action") == operation["state"]
    )
    encoded = canonical(accounting)
    digest = hashlib.sha256(encoded.encode()).hexdigest()
    require(
        receipt["receipt_id"] == "recovery:" + digest
        and receipt["payload_digest"] == digest
    )
    require(
        accepted["receipt_id"] == receipt["receipt_id"]
        and accepted["operation_id"] == operation_id
    )
    require(
        accepted["claim_fence_token"] == claim["fence_token"]
        and accepted["payload_digest"] == digest
        and accepted["payload_json"] == encoded
    )
    require(
        accepted["accepted_at"] is not None
        and accepted["accepted_at"] <= receipt["delivered_at"]
    )
    require(
        accepted["reservation_id"]
        == consumption["reservation_id"]
        == budget["reservation_id"]
    )
    require(
        accepted["disposition"] in {"released", "retained"}
        and consumption["reservation_state"] in {"confirmed", "retained", "released"}
    )
    # A later native recovery decision may confirm the same retained obligation
    # without reopening the operation or replacing its immutable settlement.
    # Confirmed remains committed budget; this read neither renews that decision
    # nor treats a retained envelope as available spending.
    require(
        budget["state"]
        in (
            {"retained", "confirmed"}
            if accepted["disposition"] == "retained"
            else {"released"}
        )
    )
    require(
        all(
            consumption[key] == budget[key]
            for key in ("max_resource_units", "max_runtime_seconds", "max_cost_micros")
        )
    )
    return {
        **identity,
        "projection_status": workspace["status"],
        "operation_state": operation["state"],
        "operation_version": operation["version"],
        "closed_fence": claim["fence_token"],
        "settlement_receipt": receipt["receipt_id"],
        "settlement_disposition": accepted["disposition"],
        "budget_state": budget["state"],
    }


async def check(domain, operations, expected):
    """Read both stores with database-enforced read-only snapshots."""
    async with (
        domain.transaction(isolation="repeatable_read", readonly=True),
        operations.transaction(isolation="repeatable_read", readonly=True),
    ):
        require(
            await domain.fetchval("SELECT current_schema()")
            == expected["domain_schema"]
        )
        require(
            await operations.fetchval("SELECT current_schema()")
            == expected["operation_schema"]
        )
        require(
            await domain.fetchval(
                "SELECT adp_org_id FROM organizations WHERE id::text=$1",
                expected["org_id"],
            )
            == expected["adp_org_id"]
        )
        counts = {}
        for table, predicate in (
            (
                "harness_operations",
                "state IN ('pending','running') OR cleanup_required",
            ),
            ("harness_operation_leases", "closed_at IS NULL"),
            (
                "harness_dispatch_outbox",
                "delivered_at IS NULL AND abandoned_at IS NULL",
            ),
            (
                "deployments",
                "status NOT IN ('Deleted','Failed','CancelledBeforeDispatch')",
            ),
        ):
            exists = await domain.fetchval("SELECT to_regclass($1)", table)
            counts[table] = (
                int(
                    await domain.fetchval(
                        "SELECT count(*) FROM " + table + " WHERE " + predicate
                    )
                )
                if exists
                else 0
            )
        workspaces = await domain.fetch(
            "SELECT id::text,org_id::text,status,provisioning_operation_id,teardown_operation_id FROM workspaces WHERE status IN ('Provisioning','Teardown') ORDER BY id LIMIT 1001"
        )
        require(len(workspaces) <= 1000)
        dormant = []
        for row in workspaces:
            workspace = dict(row)
            require(workspace["org_id"] == expected["org_id"])
            require(
                workspace["status"] != "Provisioning"
                or workspace["teardown_operation_id"] is None
            )
            op = (
                workspace["provisioning_operation_id"]
                if workspace["status"] == "Provisioning"
                else workspace["teardown_operation_id"]
            )
            require(isinstance(op, str) and 0 < len(op) <= 255)
            workspace["linked_operation_id"] = op
            operation = await operations.fetchrow(
                "SELECT * FROM harness_operations WHERE operation_id=$1", op
            )
            lease = await operations.fetchrow(
                "SELECT * FROM harness_operation_leases WHERE operation_id=$1", op
            )
            outbox = await operations.fetchrow(
                "SELECT * FROM harness_dispatch_outbox WHERE operation_id=$1", op
            )
            consumption = await operations.fetchrow(
                "SELECT * FROM harness_approval_consumption WHERE operation_id=$1", op
            )
            require(lease is not None and consumption is not None)
            receipt = await operations.fetchrow(
                "SELECT * FROM harness_recovery_settlements WHERE operation_id=$1 AND claim_fence_token=$2",
                op,
                lease["fence_token"],
            )
            accepted = await domain.fetchrow(
                "SELECT * FROM operation_settlement_receipts WHERE operation_id=$1 AND claim_fence_token=$2",
                op,
                lease["fence_token"],
            )
            budget = await domain.fetchrow(
                "SELECT * FROM operation_budget_reservations WHERE reservation_id=$1",
                consumption["reservation_id"],
            )
            dormant.append(
                closed_projection(
                    workspace,
                    operation,
                    lease,
                    outbox,
                    consumption,
                    receipt,
                    accepted,
                    budget,
                )
            )
        counts["workspaces"] = 0
        return {
            "version": 1,
            "org_id": expected["org_id"],
            "adp_org_id": expected["adp_org_id"],
            "counts": counts,
            "dormant_workspaces": dormant,
            "database_row_mutations": False,
        }


async def main():
    from app.composition import compose

    expected = json.load(sys.stdin)
    require(
        set(expected) == {"org_id", "adp_org_id", "domain_schema", "operation_schema"}
    )
    composition = compose()
    try:
        await composition.aopen()
        async with (
            composition.domain_connect() as domain,
            composition.operation_connect() as operations,
        ):
            print(json.dumps(await check(domain, operations, expected)))
    finally:
        await composition.aclose()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except Exception:
        raise SystemExit("native workspace quiescence read refused") from None
