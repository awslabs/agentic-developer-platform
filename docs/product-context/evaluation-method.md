# Product Context evaluation

The preparatory runner for [S11 #9790](https://github.com/aws-e/adp/issues/9790)
is `modules/agent-context/eval/product_context/runner.py`. Qualification tests
existing installed behavior. It does not claim the proposed understanding
features or engine comparisons are implemented.

```sh
python3 modules/agent-context/eval/product_context/runner.py \
  --mode qualify --wave w1 --target-config /private/target.json \
  --output /private/qualification-unique.json
```

Use a fresh output name for each run. Interrupted or failed attempts retain their
own report and fixture journal. Do not overwrite a failed report with a success.
Reports, client stores and configuration contain runtime identities and must stay
private. Publish only reviewed summaries and digests.

## Private target binding

Discover an existing authorized Product browser fixture configuration using the
deployment's supported secret reader. Do not create an administrator session or
modify shared test accounts. `target.json` is mode 0600 and supplies:

- `base_url`: the authorized HTTPS application origin.
- `credentials.owner` and `.nonmember`: normal test usernames/passwords.
- `expected_identities.owner` and `.nonmember`: independently configured
  `user_id` and `org_id`, verified by normal login and `/api/auth/me`.
- `cli`: installed ADP CLI path. The sibling MCP bridge is exercised over stdio.
- `playwright_module`: installed Node Playwright module path. Chromium must be
  installed. The browser visits ADP; it never accesses AWS Console.
- `kubeconfig`, `namespace`, `worker_service_account`: read-only worker observer
  binding. Capture the actual Pod UID, service account and immutable image ID.
- `ingestion_timeout_seconds`: bounded deadline including worker cold startup.

Each client uses an isolated deployment registry **and legacy authentication
directory**. `ADP_HOME` alone is insufficient: the CLI can adopt a same-URL legacy
login. The runner checks resolved paths before writing credentials and discards
inherited devbox/native/tenant transport settings. Genuine login tokens bootstrap
the served UI; API requests and responses are not mocked.

## Independent assertions

`sources.json` pins two small public Markdown documents by full commit and byte
digest, with facts specified separately from retrieval. The owner creates two
temporary Products, registers one document in each, and waits for actual worker
completion. API, MCP and UI excerpts must match the pinned source bytes, cite the
registered asset/revision and stay within the requested Product. CLI registry
readback verifies the actual asset and the CLI's canonical source digest.

The second ordinary identity belongs to a different tenant and must be denied.
This proves foreign-tenant denial plus positive access to two Products in the
owner's tenant. It does **not** claim positive access to Products in both tenants,
membership revocation or the future multi-repository understanding scenarios.

Fault controls corrupt Product scope, citation text and source revision. Report
controls remove an assertion, skip a selector, fail cleanup and omit a capability.
All must be rejected. These are evaluator checks, not Product feature successes.

The report's `accepted` field is computed from the exact required case/assertion
manifest. Missing, duplicated, blocked and skipped cases cannot pass. JSON schema
validity alone is not acceptance. The runner records observed embedding usage;
USD settlement must come from the authoritative usage ledger.

## Cleanup and remaining S11 work

Every owned MCP execution must return confirmed closure. Owned Context assets
are soft-removed and absent from reads/search; owned Products are archived and
read back. Existing physical-retention rules remain in force. Cleanup failure
keeps the run incomplete. The private journal is the recovery/ownership record.

## CI entry point

`Product Context Evaluation` accepts an immutable commit already on `main`, a
mode and a wave. Qualification runs twice with fresh fixture namespaces. The
protected `adp-gateway-deploy-dev` environment supplies the existing checks role,
region and two Context-specific settings:

- `PRODUCT_CONTEXT_LIVE_BROWSER_AUTOMATION_ENABLED=true` authorizes this
  workflow's ADP UI checks. It does not change the shared browser switch or
  authorize AWS Console automation.
- `PRODUCT_CONTEXT_WORKER_CLUSTER` binds the independently verified cluster.

The checks role also needs observer access in the Context namespace. The proposed
`manifests/context-evaluation-observer-rbac.yaml` grants only `get` on Pods and the
named `ingestion-worker` ScaledJob. Render its group from the existing trusted
checks EKS access entry. Applying this additional access grant retains the
existing target/access authorization boundary; it is not implied by merging the
file. It grants no Secret access or mutation and restarts no workload.

The workflow reads the existing protected Product fixture secret and records the
actual account and cluster binding privately. Source code is checked out by SHA;
unmerged commits are refused before private fixture setup. Its summary recomputes
acceptance against the workflow revision's case/assertion manifest and verifies
the source and harness digests. Raw reports and ownership journals go to private
CI evidence storage; only the sanitized `product-context-evaluation/report.json`
artifact is published to GitHub. Credentials and client stores are excluded.

Remaining wave integration belongs to S11. The final source for each wave must
produce the matching workflow report before its machine evaluation can accept
the wave. A passing preparatory qualification report cannot stand in for an
integration or final live report.

`cases.json` maps all 52 published scenarios to their proposed selectors. Wave 2
includes Wave 1 regression, and Wave 3 includes all scenarios. Integration/live
modes execute exact selectors and reject missing tests, skipped tests, process
failures and absent JUnit evidence. Their wave-specific fixture cleanup binding
remains explicit S11 work; until implemented those modes stay incomplete. S11
also owns the direct/current/enhanced task baselines, engine decisions and wave
CI integration. S12 owns the final installed qualification and bounded recovery.
