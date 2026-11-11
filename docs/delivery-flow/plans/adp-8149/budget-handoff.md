# Budget allocation and activation

The owner revised the per-run ceiling from $300 to **$200** on 2026-11-11.
The authorized total remains $2,000 including preparation, at most $200 per agent run,
five concurrent actions and fourteen days from emission. The Project is uncapped
and metered; its unrelated spending is not charged to this epic's allocation.

The 2026-11-11 refreshed owner conversation ledger records **$275.056936** for
this Context conversation and its four design-fact descendants. The completed
architect review adds **$23.350960**, for **$298.407896** recorded preparation.
The original $300 preparation envelope has **$1.592104** left at
that read, before later authoring/editor-correction usage and unsettled holds.
This is observed usage, not final settlement. The proposed delivery allowance
remains $1,700 while the draft is inert. **Before owner acceptance**, reconcile
remaining preparation costs and lower the draft delivery allowance if needed to
keep the combined total within $2,000. Do not grant another $2,000 or treat
unreported usage/reservations as zero. All baseline-owned MCP executions are
closed; their usage still needs authoritative ledger reconciliation.

The draft policy proposes a $1,700 flow maximum, five concurrent actions, three
attempts per node and an explicit fourteen-day expiry. It cannot apply run/chain
limits. The existing `shared-budget-increase/v1` API accepts those limits only for
an **already accepted** plan and preserves previous spend/reservations. No invented
policy fields, global budget edits or enforcement bypasses are used.

The separate desired limits are $200/run and $1,700/chain, within the $1,700 flow
allowance. They remain **pending**, not effective merely because the draft exists.
After preparation reconciliation and initial owner acceptance, read the exact accepted version/hash and current
financial limits; if necessary preview and accept the scoped financial supplement,
then verify the effective readback. The registered flow already has `execution_paused: true`. Preserve that state
during acceptance and financial verification, then resume only after the effective
limits and preparation reconciliation are verified. No extra human wave gate is required. Do not reset
any accumulator or change another flow's settings.

The registered-draft budget panel can show total/concurrency/expiry. Its absence of
an effective run limit is expected until acceptance and is not evidence that the
requested $200 was applied. Runtime facts, ledger records and API receipts stay
in the ignored private plan directory.
