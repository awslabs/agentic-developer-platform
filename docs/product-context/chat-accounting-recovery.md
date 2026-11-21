# Recover a measured Chat Project receipt

Product Chat shows the selected Product and Project, with a link to Knowledge
sources and their indexing dates. It checks Project accounting when opened and
when the browser regains focus. A healthy accounting check is not a guarantee of
source coverage: retrieval and admission still run for each question.

`context_search_budget_unavailable` means spending could not be verified. Chat
preserves this reason, asks for accounting reconciliation, and does not
immediately retry the refusal. The one-explain-per-turn limit still applies.

## Supported recovery

Use `modules/gateway/scripts/reconcile-chat-project-accounting.py` only for an
original ephemeral Chat request whose provider usage was already measured and
charged, but whose settlement receipt lacks the original Project scope.

The command requires a completed terminal receipt, confirmed sandbox removal,
the protected model journal with verified pricing, matching SQL usage and
immutable Project run attribution, and an existing debit with the exact owner,
amount, tokens and historical allocation. It refuses missing/estimated usage,
foreign attribution, persistent sessions, native metering attempts/admissions,
active metering gates, and changed preview evidence. Those cases require their
own recovery. This command does not restart Chat or authorize another turn.

## Preview and apply

Run the reviewed script in the configured Gateway accounting environment, with
its ordinary AWS identity, SQL credentials and Redis configuration. Do not copy
credentials to another machine. Verify the target AWS account first.

Create a private JSON request with exactly these fields:

```json
{
  "account": "<confirmed AWS account>",
  "region": "<region>",
  "authority_table": "<configured AGENT_AUTHORITY_TABLE>",
  "tenant_id": "<tenant>",
  "run_id": "<original Chat run>",
  "operation_id": "<original model operation>",
  "reason": "<authorization reference and reason for repairing original receipt scope>"
}
```

```bash
python scripts/reconcile-chat-project-accounting.py \
  --request /private/request.json --output /private/preview.json

python scripts/reconcile-chat-project-accounting.py \
  --request /private/request.json --output /private/applied.json \
  --apply --expected-snapshot '<reviewed preview snapshot>'
```

Inspect the preview's amount, original request, Product/Project, source hashes,
original scope keys, reason and `new_debit: false`. The operator comes from STS;
assumed-role session suffixes are removed so a replacement Gateway pod can
resume under the same role. The command accepts no cost, budget or allocation
override. Output paths must be new and are created with mode 0600.

Apply locks the native metering gates and existing debit, revalidates the
snapshot, then uses the idempotent settlement service to attach only the missing
Project scope. An append-only `chat_project_receipt_scope_repaired` security
audit commits in the same SQL transaction. No counter debit is added. Only after
commit does the native Project reconciler release this exact request's hold.

If release is interrupted, resume the same request, reason, role and snapshot.
The audit and receipt are revalidated; no duplicate charge or audit is created.
A scoped receipt can also be completed by ordinary Project reconciliation.
`complete` confirms the exact request proof and absence of its remaining holds;
it does not claim all other Project gaps have been resolved.

After recovery, verify the original debit totals did not change and check
Project accounting through the ordinary API. Other unresolved requests retain
their holds. Test retrieval only through ordinary admission, and do not replay a
user's original question as part of accounting recovery.
