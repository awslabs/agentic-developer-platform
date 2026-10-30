# Security progress without browser automation

`modules/L5-services/tests/live/security_headless.py` checks saved, disabled
Security configurations through the Product API, CLI and MCP. It independently
compares their configuration identity, revision, scope, settings and readiness
gaps. Each of two dedicated tenant sessions must successfully read its own
configuration and receive a nondisclosing denial for the other tenant.

This path has no browser dependency and starts no provider jobs. It accepts a
private `security_headless_progress` fixture with two distinct tenant, Product
and Project scopes, dedicated sessions and CLI homes, exact configuration
revisions and an expiring authorization for `configuration_readback` and
`tenant_isolation`. It uses the repository CLI and refuses redirected HTTP
requests. Keep fixture files and evidence outside the checkout with mode 0600
and directories with mode 0700. No personal operator session belongs in these
fixture homes or CI secrets.

Run from the reviewed checkout:

```sh
python modules/L5-services/tests/live/security_headless.py \
  REVIEWED_SHA PRIVATE_FIXTURE PRIVATE_OUTPUT
```

The output is private partial progress, with `release_qualified: false`. It is
not a selector receipt and cannot replace any of the existing full release
acceptance selectors. Served UI setup, native assessment results, worker
recovery/cleanup and Context reuse remain explicitly unverified.

The existing full acceptance fixture has additional real dependencies:

- `assessment_live.py` requires two pinned assessment source plans, an
  authorized source-event endpoint and receipt, and independent review files
  bound to the actual completed run and native job.
- `recovery_live.py` requires exclusive native/worker scopes and an authorized
  HTTPS fault controller for uncertain submission and publication
  acknowledgements. Creating two Products does not provide that controller.
- `context_live.py` requires a completed Security publication, downstream
  Context and agent query/readback endpoints, independent audit/visibility
  observations and separate credentials for those authorities.

Missing endpoints, provider results or independent reviews are unfinished
implementation or live prerequisites. Do not populate them with fabricated
URLs or receipts, or restart full qualification until they are usable.
