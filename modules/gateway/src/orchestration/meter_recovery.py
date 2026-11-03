"""Operator primitive for retaining a lost flow's entire historical exposure.

This restores an exhausted meter, never available headroom. The operator must
fence historical workers and establish the enforced historical ceiling first.
An immutable audit record must precede the call. Recorded receipts remain actual
spend; everything else up to that ceiling remains a separately identified hold.
Only a subsequent human budget decision can authorize additional spending.
"""

import math
import re
from decimal import Decimal
from uuid import UUID


def exhausted_inventory(*, receipts: dict[str, Decimal], ceiling: Decimal, recovery_id: str, deadline: int) -> tuple[dict[str, str], dict]:
    if not ceiling.is_finite() or ceiling <= 0 or not isinstance(deadline, int) or deadline <= 0:
        raise ValueError("Invalid historical ceiling or retention")
    UUID(recovery_id)
    total = Decimal(0)
    entries = {"__initialized__": f"0:{deadline}"}
    for request_id, cost in receipts.items():
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,254}", request_id) or not isinstance(cost, Decimal) or not cost.is_finite() or cost < 0:
            raise ValueError("Invalid attributed receipt")
        total += cost
        entries[request_id] = f"{cost}:{deadline}"
    if total > ceiling:
        raise ValueError("Recorded spend exceeds the established historical ceiling")
    hold = ceiling - total
    hold_id = f"recovery-{recovery_id}"
    if hold_id in entries:
        raise ValueError("Recovery identity collides with a receipt")
    entries[hold_id] = f"{hold}:{deadline}"
    entries[f"bounded:{hold_id}"] = f"0:{deadline}"
    return entries, {
        "recorded_spend_usd": str(total),
        "unreconciled_hold_usd": str(hold),
        "total_exposure_usd": str(ceiling),
        "receipt_count": len(receipts),
        "recovery_id": recovery_id,
    }


async def restore_exhausted_flow_meter(store, target, *, receipts: dict[str, Decimal], recovery_id: str) -> dict:
    """Atomically install only a missing flow meter at its FULL current ceiling.

    There is no caller-supplied smaller balance and no overwrite path. A repeated
    apply, concurrent initialization or surviving partial hash refuses the write.
    This never changes the usage ledger, policy, budget limits or flow state.
    """
    if not store._is_flow_meter(target):
        raise ValueError("An initialized flow model target is required")
    ttl = store._ttl_for(target)
    now = store._clock()
    if not math.isfinite(now) or ttl <= 0:
        raise ValueError("Invalid retention")
    entries, report = exhausted_inventory(receipts=receipts, ceiling=target.headroom_usd, recovery_id=recovery_id, deadline=math.ceil(now) + ttl)
    script = """
    if redis.call('EXISTS', KEYS[1]) ~= 0 then return 0 end
    for i = 2, #ARGV, 2 do
        redis.call('HSET', KEYS[1], ARGV[i], ARGV[i + 1])
    end
    redis.call('EXPIRE', KEYS[1], tonumber(ARGV[1]))
    return 1
    """
    pairs = [item for field, value in entries.items() for item in (field, value)]
    if not await (await store._get_client()).eval(script, 1, target.key(), ttl, *pairs):
        raise ValueError("Meter exists or changed; no recovery applied")
    return report
