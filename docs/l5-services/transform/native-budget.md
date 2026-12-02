# Transform native allowance

Transform uses a tenant-wide `BudgetConfig` with the source-defined identity
`entity_type=native_service`, `entity_id=transform`. It covers Transform work
across that tenant's Products and Projects. Organization model spend and a
Project's shared execution budget are separate scopes.

The cap controls admission using each run's selected `max_cost` allowance.
It is not an AWS billing total or a promise that actual AWS charges equal that
allowance. Finite per-run agent minutes and deadlines remain required. The
native provider does not currently publish verified USD billing into this
ledger: `observed_native_cost_usd` is always `null`, including after a successful
run. Gateway model token usage must not be substituted for native AWS billing.

## Read and author an exact period

A human tenant administrator or platform administrator with access to the
selected Product can read and author the allowance. Tenant identity comes from
authentication; the path must name a current Product/Project relationship.
The API accepts only a positive USD amount and an audit reason. Entity identity
and hard enforcement are fixed server-side. Generic organization budget
authoring, deletion, usage and summary routes do not manage this scope.

```bash
adp service budget show --service transform \
  --product "$ADP_PRODUCT_ID" --project "$ADP_PROJECT_ID" \
  --period daily --json
```

Supply a private JSON file containing `budget_amount_usd` and `reason`, using a
reviewed amount that covers current exposure and intended new work. To create a
previously absent period:

```bash
adp service budget set --service transform \
  --product "$ADP_PRODUCT_ID" --project "$ADP_PROJECT_ID" \
  --period daily --input "$ADP_TRANSFORM_BUDGET_FILE" --if-none-match --json
```

For an existing period, use `--if-match "$ADP_TRANSFORM_BUDGET_ETAG"` with the
quoted ETag from the current read. A stale revision returns HTTP 412. Both the
read and write return the exact `policy_ref` to save in the Product's Transform
`limits.policy_ref`; existing minute, deadline and per-run cost limits remain
explicit configuration choices. A changed budget revision requires refreshing
the selected reference before new work. Replays retain the original admission.

Equivalent endpoints are GET/PUT
`/v1/products/{product_id}/projects/{project_id}/services/transform/budget/{period}`.
Supported periods are `daily`, `weekly` and `monthly`, using UTC calendar
boundaries; weeks start Monday. If multiple periods are authored, all apply.
Selecting a monthly policy reference cannot bypass a daily cap.

## Allowance accounting

| Field | Meaning |
| --- | --- |
| `committed_allowance_usd` | Sum of durable Transform admissions in this period, including operator candidates. |
| `retained_allowance_usd` | Prior admissions that remained active or uncertain across the period boundary, including native completion first observed in this period. |
| `exposure_usd` | Current commitments plus carryover, with each admission counted once. |
| `historical_terminal_allowance_usd` | Prior allowances with matching native terminal proof before this period; preserved in history, excluded from current headroom. |
| `remaining_allowance_usd` | Authored amount minus current exposure, bounded below by zero; `null` when no budget exists. |
| `observed_native_cost_usd` | `null`: native USD billing has not been verified. |

Runs and operator `SetupIntent` records are the original durable reservations.
No second reservation is created when work is dispatched, redelivered, observed
or collected. A new admitted retry is a distinct reservation. Legacy Transform
admissions count even if their original organization budget was deleted or the
feature budget was recreated. Native imports and other agents do not count.

Native terminal proof is an immutable observation matching the original run's
native identity. Operator candidates require terminal readback and committed
worker completion. A local timeout, cancellation, failed check or unknown
provider outcome does not prove native work stopped. Such work carries forward
until matching native lifecycle evidence resolves it. A known terminal job's
original allowance and unknown historical cost remain recorded without turning
a daily cap into an all-time cap.

Authoring and admission share the same tenant/Transform transaction lock,
independent of budget row IDs and period. A write reads current exposure before
saving and refuses a cap below it. Equality is valid, with no remaining
headroom for a positive new admission. Malformed historical reservations fail
closed; they are not silently treated as zero.

## Qualification and rollout

This feature requires the Gateway code and updated CLI; existing database
columns and immutable L5 records support the new entity without a migration.
It does not authorize or start native work, change IAM policies, or qualify an
executor. The UI and CLI still use normal Product trigger and owner-consent
checks, with the same source, ownership, protected candidate, AWS-managed
metadata, tool-isolation and independent result gates.

After deployment, read the actual current candidate, node, image and isolation
pins. Refresh an expired protected candidate using the managed procedure in
[isolated-runtime.md](isolated-runtime.md); do not merely extend an old expiry.
Author the reviewed native allowance, save its returned policy reference with
the complete current Product settings, and renew exact owner consent. Only then
submit the original bounded operator candidate through the ordinary route.
Real native submit, read, resume and isolation observations must pass independent
qualification before the normal binding and trigger can run. Keep an uncertain
native attempt's original identity. Final acceptance requires the actual Product
UI/CLI run to succeed and its verified result to be registered.
