# Budget allocation and activation

The owner authorized $2,000 including preparation, at most $300 per agent run,
five concurrent actions and fourteen days from emission. The Project is uncapped
and metered; its unrelated spending is not charged to this epic's allocation.

The refreshed owner conversation ledger records **$251.986200** for this Context
conversation and its four design-fact descendants. Allocate **$300 to preparation**
and **$1,700 to delivery**, leaving $48.013800 in the preparation envelope at that
read. This reserve also covers remaining authoring and unreconciled evaluation
usage; it is not a claim that unreported usage or reservations are zero. Refresh
and reconcile before activation; do not spend beyond the combined $2,000 ceiling.
All baseline-owned MCP executions are closed; their reports require authoritative
ledger settlement rather than deriving dollars from token counts.

The draft policy proposes a $1,700 flow maximum, five concurrent actions, three
attempts per node and an explicit fourteen-day expiry. It cannot apply run/chain
limits. The existing `shared-budget-increase/v1` API accepts those limits only for
an **already accepted** plan and preserves previous spend/reservations. No invented
policy fields, global budget edits or enforcement bypasses are used.

The separate desired limits are $300/run and $1,700/chain, within the $1,700 flow
allowance. They remain **pending**, not effective merely because the draft exists.
After initial owner acceptance, read the exact accepted version/hash and current
financial limits; if necessary preview and accept the scoped financial supplement,
then verify the effective readback. The registered flow already has `execution_paused: true`. Preserve that state
during acceptance and financial verification, then resume only after the effective
limits and preparation reconciliation are verified. No extra human wave gate is required. Do not reset
any accumulator or change another flow's settings.

The registered-draft budget panel can show total/concurrency/expiry. Its absence of
an effective run limit is expected until acceptance and is not evidence that the
requested $300 was applied. Runtime facts, ledger records and API receipts stay
in the ignored private plan directory.
