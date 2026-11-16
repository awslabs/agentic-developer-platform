# Monthly FinOps inquiries

The installed FinOps repair worker can produce a monthly Product inquiry using
the existing `cost_inquiry` run and result contracts. A schedule does not qualify
the native executor. Keep consumers and admission disabled while the
[native-execution restriction](qualification-driver.md#current-native-execution-restriction)
remains unresolved.

Configure the schedule in the Product UI under FinOps → Setup → Monthly inquiries,
through the Product configuration API, or with ADP CLI's `service config`
command. The same editor supports manual inquiry triggers. New triggers start
disabled and retain other triggers, optional source scope, and execution policy.
Keep one enabled manual trigger per binding and source selection if manual
inquiries should remain available.

In Runs & schedules, choose the manual trigger whose optional context sources
should accompany the question. The UI sends those exact pinned references.
Duplicate enabled manual triggers with the same binding and source selection
must be resolved in Setup before submission.

The UI retains the original setup or inquiry request and receipt in the current
browser tab before sending. After an uncertain response, the explicit retry
uses that same request and receipt, including after a reload. A configuration
change blocks replacement of an unresolved request; keep its receipt for
operator reconciliation. An accepted inquiry still requires native completion
and result publication before it has an answer.

```json
{
  "trigger_id": "monthly-cost",
  "kind": "schedule",
  "enabled": true,
  "capability": "cost_inquiry",
  "binding_id": "example-adopted-binding",
  "source_refs": [],
  "schedule": "0 0 1 * *",
  "period_template": "previous_closed_month",
  "template_revision": 1,
  "question": "What were the previous month's cost drivers?",
  "query_template": {
    "metric": "UnblendedCost",
    "granularity": "MONTHLY",
    "group_by": ["SERVICE"],
    "currency": "USD"
  }
}
```

The trigger belongs in `settings.triggers`; identifiers above are examples.
After saving, readopt the selected agent at the current configuration revision
and review and renew owner execution consent. Schedule admission requires a
current consent scope, matching adopted agent and versioned billing-scope proof,
current Product ownership and relationship, authorized optional sources, complete
execution limits and sufficient budget. Legacy grants without a retained
configuration scope cannot enable recurring work.

Manual and monthly admission also require the current FinOps capability selection
and current Product Profile inputs. Product edits, including a classification
change, block admission until the configuration is refreshed and its binding and
consent renewed. Verified configuration handoffs from sibling L5 services may
advance the Product revision without invalidating the saved inputs.

The repair identity requests `/internal/v1/l5/finops/schedule-admissions` with
only the durable receipt key. It cannot supply an owner, credential, agent,
billing view or query. The Gateway selects these from current Product state and
issues an inquiry-specific child grant. Repair has schedule-admission permission;
provider credentials remain restricted to the worker.

The first scheduled instant is at or after schedule initialization. No historical
inquiries are backfilled. At midnight UTC on the first day of the month, the
receipt freezes the previous calendar month's inclusive start and exclusive end.
The same trigger and UTC instant produce one receipt and one run. A new tick
received more than one day late is rejected. An already retained pending receipt
can be repaired later using its original frozen month; it never becomes a new
inquiry for the month in which repair happens. Disabling admission, changing the
configuration or billing scope, revoking consent or exhausting the budget blocks
submission. A saved configuration may remain `needs_input`; current binding and
consent checks determine admission rather than rewriting stored readiness.

## Native provider prerequisite

The current implementation's private executor uses the AWS FinOps web
application. On 11 November 2026, the public
[interaction guide](https://docs.aws.amazon.com/finops-agent/latest/userguide/how-do-i-interact-with-the-agent.html)
documents console and web-app interaction. The
[CloudTrail guide](https://docs.aws.amazon.com/finops-agent/latest/userguide/monitoring-overview.html)
names conversation and turn operations, but does not supply a supported inquiry
endpoint or request/response contract. The installed boto3 service catalog and
current upstream botocore catalog contain no FinOps Agent service model.

Those observations do not prove that no private AWS API exists. They do mean
that this integration has no verified documented alternative to the prohibited
console path. Do not infer an endpoint from IAM action names, transform an agent
ARN into a guessed web-app identifier, or count Cost Explorer output as a native
FinOps answer. Activation still requires an approved provider contract, qualified
scoped execution, original native answer readback, independent billing
reconciliation and registered Product results. Offline schedule tests do not
establish native acceptance.
