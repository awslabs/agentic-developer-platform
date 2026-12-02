# Product Context evaluation

The evaluator for [S11 #9790](https://github.com/aws-e/adp/issues/9790)
is `modules/agent-context/eval/product_context/runner.py`. Qualification tests
existing installed behavior; wave runs also record pinned direct/current baseline
comparisons. Neither mode claims the proposed understanding features or final
enhanced engine comparison already pass.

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

For S12 W3 prior-result qualification, private target configuration also supplies
`s12.prior_l5.actor.access_token` in the protected Secrets Manager fixture binding;
setup removes it from the target configuration and writes it only to a mode-0600
runner-local file, referenced as `token_file` during evaluation. The token file
is never uploaded. Bind `s12.prior_l5.actor.user_id`/`org_id`/`is_admin` to the
original authenticated human owner, including an admin owner when applicable.
The actor must differ from both fixture users; `/api/auth/me` verifies the
complete binding before any prior-result read. Pin the original Product/project, run and
revision, contribution/result/citation, Task ID, expected decision and complete
`assessment_run_ids`. Also pin `source_task_id`, `package_id`, `artifact_id`,
canonical `package_sha256`, `artifact_version`, `source_revisions` and `configuration_revision`
from the authorized seed/later Task binding. Independently pin
`security_claim_sha256` (SHA-256 of one expected bounded Security claim's UTF-8
text), `security_citation_id` and `security_anchor` (a distinguishing phrase in
both that claim and the expected Task decision). The actual service claim must
be present in the package with the pinned contribution/revision and evidence;
a package with no Security claims does not pass even if another source fits.
Keep tokens, IDs and raw results private.

Coordinate the original owner's real seed and later report Tasks through
supported APIs **after** the compatible release is deployed, then start W3
qualification immediately while the prepared package is current (it expires
after 15 minutes). The evaluator reads the package and Task artifact under
that owner's token and checks the Task input/consumed artifact references,
bytes, digest, decision and citations against private pins, with assessment
IDs unchanged before and after. Expired or denied reads fail; do not renew
a grant, extend the package TTL or substitute a simulated result.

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

`answer-facts.json` defines independent fact anchors for the existing pinned
Click document. The oracle requires those anchors in an actual scoped, revisioned
source excerpt and in one sentence of the answer. Equivalent phrasing can use
declared aliases; a model judge or exact answer string is not used. This small
control does not certify arbitrary generated answers, graph relationships or
the absence of every unsupported claim. A still-unavailable feature remains
blocked even when the document fact checks pass.

The report's `accepted` field is computed from the exact required case/assertion
manifest. Missing, duplicated, blocked and skipped cases cannot pass. JSON schema
validity alone is not acceptance. The runner records observed embedding usage;
USD settlement must come from the authoritative usage ledger.

## Cleanup and remaining S11 work

Every owned MCP execution must return confirmed closure. Owned Context assets
are soft-removed and absent from reads/search; owned Products are archived and
read back. Existing physical-retention rules remain in force. Cleanup failure
keeps the run incomplete. The private journal is the recovery/ownership record.
Wave selectors may open MCP executions in subprocesses; independent parent
cleanup reads their private operation journal before closing them and fails
closed if it cannot verify that journal.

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

An unprotected job checks that the requested immutable commit is in reviewed
`main` history before the protected evaluation job receives credentials. An
unprotected wave dispatcher accepts only an exact revision and Wave 1 or Wave 2;
it reuses a recent active/successful source-and-wave run and permits retries of
failed runs without replacing their evidence. Its `main` reference selects the
workflow definition only; the evaluated source is always the verified commit SHA.
Wave 3 production evaluation remains an explicit S12 action.

The workflow reads the existing protected Product fixture secret and records the
actual account and cluster binding privately. Source code is checked out by SHA;
unmerged commits are refused before private fixture setup. Its summary recomputes
acceptance against the workflow revision's case/assertion manifest and verifies
the source and harness digests, baseline task pins and the private fixture journal.
Raw reports and ownership journals go to private CI evidence storage; only the
sanitized `product-context-evaluation/report.json`
artifact is published to GitHub. Credentials and client stores are excluded.

Wave modes now create fresh owned fixtures using the same genuine scoped identity
check as qualification; they pass a private fixture journal to exact selectors and
clean the owned assets and Products independently of the selectors. The runner
persists cleanup observations, rejects incomplete reports and leaves unavailable
selectors blocked. Its bounded baseline task set and optional-engine decisions are
described in [engine decisions](engine-decisions.md). This does not qualify
future code, graph or native L5 features.

The final source for each wave must produce the matching workflow report before
its machine evaluation can accept
the wave. A passing preparatory qualification report cannot stand in for an
integration or final live report.

`cases.json` maps all 52 published scenarios to their proposed selectors. Wave 2
includes Wave 1 regression, and Wave 3 includes all scenarios. Integration/live
modes execute exact selectors and reject missing tests, skipped tests, process
failures and absent JUnit evidence. S12 owns the final enhanced comparison,
installed qualification and bounded recovery.

### Explicit live qualification

Use `product-context-live-evaluation.yml` for the W3 live evaluation. Its only
entrypoint is `workflow_dispatch`, with immutable source, `mode=live` and
`wave=w3`. A repository evaluation contract with `dispatch_only=true` must bind
to this workflow: the engine checks all events declared by the definition,
even when the observed run itself was manually dispatched.

`product-context-evaluation.yml` retains push-triggered W1/W2 integration
evaluation. Both entrypoints run identical qualification jobs, source checks,
protected fixture access, cleanup and report publication; a regression check
requires their job definitions to remain aligned. Changing the W3 workflow
binding requires the native contract preview and acceptance flow, preserving
all case IDs and assertions.

Set `bind_workflow_provenance=true` on the accepted report artifact. The public
report carries the evaluated source and workflow definition revisions plus
string-valued Actions run and attempt IDs, as required by the native reader.
Its legacy `gateway_revision` envelope field identifies the evaluated Gateway
source checkout; it does not replace the installed image and runtime evidence
in the private live report. Native external delivery completion requires this
authenticated workflow binding as well as the passing runtime assertions.
