# Recover a proven unsubmitted legacy knowledge search

`modules/gateway/scripts/reconcile-search-connect-failure.py` is an operator CLI,
not a public endpoint or an automatic timeout policy. Use it only after reviewing
the original protected Gateway logs and the exact historical bridge source to
establish that the connection failed before any HTTP request bytes were sent.
The historical bridge must have redirects and transport retries disabled. A
read/write timeout, a successful or ambiguous response, or missing original
logs is insufficient. Preserve the original files and their SHA-256 privately.

The CLI accepts an exact account, region, authority table, tenant, stopped Chat
run, search request ID, Gateway request ID, Project ID, original Redis request
fields and reason. It checks the live activity identity, original immutable
Project run, protected launch/teardown/terminal, transport evidence, and the
existing pending retained Project hold. Time correlation is a consistency check;
the operator owns the evidence provenance and the not-dispatched conclusion.
The audit explicitly records `operator_verified_not_dispatched`, not measured
provider usage or a write-off. No amount override is accepted.

Preview first with `--request`, `--transport-log`,
`--reviewed-transport-sha256` and a new `--output` file. Review its evidence hashes
and exact scope, then apply using `--apply --expected-snapshot` with that snapshot
and another new output file. AWS STS and the runtime authority table must match.
The operator must already be authorized to repair that incident. An arbitrary
file supplied by an agent or user is not trusted transport evidence.

The durable audit commits before the existing exact-request Project release,
followed by the ordinary `not_started` activity receipt. No usage debit is added
and existing spend is unchanged. Retry only the same snapshot if that final
release or activity update is interrupted. An active native metering gate,
prepared admission, accounting gap, conflicting usage or changed scope refuses
recovery and requires its own mechanism. Unrelated pending requests still block.

This path covers a stopped ephemeral Chat search with a retained Project hold.
It does not reset a Chat turn limit, authorize a new retry, activate a delivery
flow, or relax the default treatment of unknown charges. Verify the Project
snapshot after recovery before considering a new, separately justified test.
