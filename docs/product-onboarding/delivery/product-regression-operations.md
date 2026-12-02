# Product Profile release and regression: operator handoff

This is the command and evidence inventory for [Product regression #8774](https://github.com/aws-e/adp/issues/8774).
It describes the **intended** main-branch, protected `dev` path; it is not a
record of a deployment. The release workflow now produces its desired/current
component observations from signed Actions receipts and live runtime readback.
It verifies backend, frontend, installed CLI and schema together. The regression workflow cannot publish
all 31 active checks without the remaining live producers and fixture adapters. Do not
use a synthetic manifest, unit-test result or a manually dispatched engine job
to replace those prerequisites. Deployment and two live passes are owned by
[#8775](https://github.com/aws-e/adp/issues/8775) and
[#8776](https://github.com/aws-e/adp/issues/8776), not this wiring PR.

## Before dispatch

Use the accepted version-2 delivery contract, a reviewed source and workflow
revision on `main`, the authorized protected environment and private component
configuration. Obtain release identity and target observations from their
source owners; never enter a target account, URL, resource ID, credentials or
private receipts in this document or public issue comments. Check the
[release workflow](../../../.github/workflows/product-profile-release.yml)
and [engine workflow](../../../.github/workflows/product-profile-regression.yml)
for their current input contracts. The release has fixed `dev`,
`product-profile` and concurrency `8`; the source, definition, correlation and
contract digest must be pinned to the accepted attempt. Backend and frontend
deployment use the existing push-triggered Actions workflows. Finish those
deployments before dispatching the shared release observer.

The protected release configuration uses the existing foundation connection
role, deployment role, gateway URL and deployment region, plus
`PRODUCT_PROFILE_RELEASE_CONTRACT` (the exact accepted contract JSON) and
`PRODUCT_PROFILE_RUNTIME_PROOF_URL` (the existing protected schema proof route).
The workflow authenticates its attempt with the engine before obtaining AWS
credentials. It retains a provider context, a single-file delivery receipt,
the manifest, and `product-profile-observations-<run ID>-<attempt>` for component
readback. The two engine handoffs are
`adp-deployment-context-product-profile-release.yml-<attempt>` and
`delivery-evidence-<attempt>`; their existing runtime readers require these
GitHub artifact identities.

Live Engineering Insights integration and Context/L5 integration are explicitly
deferred. The manifest records both in `deferred_integrations` with
`live_acceptance: false`; neither is reported as a passing deployment. Catalog
remains in scope. The original Insights criterion inventory below is retained
for later integration acceptance, not evidence that it ran in this release.

After those prerequisites and deployment adapters are available, the authorized
release dispatcher can use the following in one terminal. The four variables
must come from the private accepted delivery attempt, not from the examples in
public documentation:

```bash
: "${ADP_CORRELATION:?private accepted correlation required}"
: "${ADP_SOURCE_REVISION:?reviewed main commit required}"
: "${ADP_DEFINITION_REVISION:?reviewed workflow commit required}"
: "${ADP_CONTRACT_DIGEST:?accepted version-2 digest required}"
gh workflow run product-profile-release.yml --repo aws-e/adp --ref main \
  -f adp_correlation="$ADP_CORRELATION" \
  -f adp_source_revision="$ADP_SOURCE_REVISION" \
  -f adp_definition_revision="$ADP_DEFINITION_REVISION" \
  -f adp_contract_digest="$ADP_CONTRACT_DIGEST" \
  -f environment=dev -f suite=product-profile -f max_parallel=8
```

Find the dispatched run and verify its conclusion and source before selecting
its manifest; a successful dispatch is not a successful release. Reuse an
unchanged component only when its matching readback and receipt are verified.
The release ID is `product-<release run ID>-<attempt>` and the **single**
immutable artifact is `product-profile-release-<release run ID>-<attempt>`.
For a successful run, use the actual private run ID and attempt (not the
illustrative placeholders) to inspect the manifest in a private directory:

```bash
: "${RELEASE_RUN_ID:?successful release run ID required}"
: "${RELEASE_ATTEMPT:?successful release attempt required}"
umask 077
PRIVATE_DIR="$(mktemp -d)"
gh run view "$RELEASE_RUN_ID" --repo aws-e/adp
gh run download "$RELEASE_RUN_ID" --repo aws-e/adp \
  --name "product-profile-release-${RELEASE_RUN_ID}-${RELEASE_ATTEMPT}" \
  --dir "$PRIVATE_DIR"
sha256sum "$PRIVATE_DIR/manifest.json"
```

Compare the computed digest and manifest's release ID, source and component
receipts with the private accepted record. Publish the verified release ID and
digest to the protected regression configuration, not to public docs. Retain
private receipts under the authorized evidence store; dispose of the local
scratch directory using the operator's approved retention procedure.

## Repository creation fixture

### Catalog acceptance for Product Context

`product-catalog-regression-standalone.yml` accepts a verified named Product
release and runs every #8273 functional selector, including the served catalog
browser journey, plus the three-field Product baseline. It executes two passes
with fresh owned fixtures and retains the same report hashes, release identity,
repeatability and cleanup checks as the full regression. It uses the protected
Product browser authorization, deployment identity and shared release/CLI locks.

The signed `product-catalog-regression` artifact identifies scope
`product-catalog-8273`. Its issue results and evidence index can support #8238
and #8149 catalog acceptance. They cannot complete #8776, certify the broader
Product onboarding inventory or replace engine delivery evidence. The normal
`product-profile-regression-standalone.yml` continues to require its complete
inventory, including repository creation below. Publish the catalog packet and
retain its review decision before closing the catalog acceptance issue.

The protected browser fixture secret also supplies `catalog_peer` and its
ordinary login, `catalog_private_team.team_id`, and `catalog_work`. The work
selection names a GitHub installation-backed repository, with `issues` containing
two existing issue numbers in this workflow's own repository. Native reads use
the workflow's repository-scoped token and pin the provider IDs and revisions;
the suite never edits those issues. The private team must be a dedicated
`eval-regression-catalog-*` team distinct from the editor's primary team.

The fixture owner temporarily joins that second team to read both Products. The
other actors remain on the first team. Catalog writes temporarily grant the
owner organization-edit permission through the audited admin API, and restore
the original ordinary role before access assertions. Encrypted journals retain
all role/team changes and original Product/catalog mutation keys. Cleanup closes
relationships, preserves their version history, restores Product team assignment,
and retires only the run-owned Products. Both passes and the always-run recovery
step verify that original membership and pre-existing Product discovery remain
unchanged. Any unresolved cleanup prevents acceptance.

### Full regression prerequisites

The V08 repository recovery check uses an existing GitHub App installation and
an existing template. In the protected GitHub environment variables, supply
`PRODUCT_V08_GITHUB_APP_SECRET_ARN` (a Secrets Manager JSON document containing
`app_id` and `private_key`), `PRODUCT_V08_INSTALLATION_ID`,
`PRODUCT_V08_CONNECTION_ID` (the Product source connection), and
`PRODUCT_V08_TEMPLATE_ID` (the native GitHub repository ID). The runner role
must be able to read that secret. Neither its value nor the App/installation
identities belong in public evidence.

For installations that already store these values separately, leave the
combined-secret variable empty and supply `PRODUCT_V08_GITHUB_APP_ID_SECRET_ARN`
and `PRODUCT_V08_GITHUB_APP_KEY_SECRET_ARN` instead. The first secret contains
the App ID as plain text and the second contains the PEM private key. Mixed or
incomplete configurations fail before secret access. Verification only reads
the selected existing secrets; it does not create a copy or change their access.

Setup verifies all-repository installation access, administration and contents
write permissions, and the selected template before creating any fixture data.
Use an authorized fixture organization and a template with a supported branch
protection policy. Setup does not change installations, permissions or shared
templates. A selected-repository installation is insufficient for this check:
creating a new repository does not establish that the installation can read or
delete it afterward.

The served browser previews and confirms one private repository. Its durable
journal records the confirmation intent before dispatch, resolves a lost reply
through the original preview, and retains cleanup ownership across interruption.
Independent provider reads verify native identity and branch protections. The
fixture deletes only the repository matching its saved operation marker and
native ID, then retires its local Product records while retaining audit history.
The separate adoption check starts a running Product, links the existing
template as a read-only source, and unlinks it. It compares independent GitHub
readbacks before and after unlink, deletes only the newly created test
repository, and reads the retained creation/deletion receipts from the private
fixture store. The installed CLI and served browser also read the Product.
Interrupted setup can retire the owned Product at each completed stage;
unrelated edits, unresolved creation or changed provider access prevent cleanup.
Denied deletion, uncertain operations and changed provider access leave cleanup
pending. Local tests of this adapter do not constitute live V08 acceptance.

V08 also sends real authenticated callbacks to the completed repository
operation. The protected regression job reuses its GitHub OIDC deployment
identity and verifies the signed release and serving pod before and after the
probe. Inside that pod, the existing callback producer issues a token for the
exact run-owned operation; the token stays inside the process. Requests use the
Gateway's loopback HTTP route. No test API, IAM change or database write is added.

Repository creation is synchronous, so both the late callback and its exact
duplicate must return `409 operation_resolved`. A wrong Project must return
`409 callback_scope_mismatch`. The probe waits for the real token lifetime to
expire, requires `403 callback_audience_denied`, then uses a fresh-token control
to distinguish expiry from an unavailable operation. This tests terminal
repository rejection, not the `ignored_older` sequence path used by asynchronous
handoffs. Saved Product, Project, binding, session, history and operation
fingerprints must remain unchanged. Independent GitHub reads must still find
the same single private repository with the intended protections. The private
fixture journal retains these observations before normal owned cleanup.

## Run and inspect regression

Only the delivery engine may dispatch
[`product-profile-regression.yml`](../../../.github/workflows/product-profile-regression.yml)
with its accepted contract, correlation and authorized run identity. A manual
`gh workflow run` of this engine job is **not** an engine attempt. It downloads
the named release manifest and binds its digest to the authorized attempt;
`delivery-evidence-<regression attempt>` contains only `delivery.json` after
all 31 active required checks and owned cleanup verify. Inspect the engine run and
private artifact with the actual run and attempt:

```bash
: "${REGRESSION_RUN_ID:?authorized engine run ID required}"
: "${REGRESSION_ATTEMPT:?authorized engine attempt required}"
umask 077
PRIVATE_DIR="$(mktemp -d)"
gh run view "$REGRESSION_RUN_ID" --repo aws-e/adp
gh run download "$REGRESSION_RUN_ID" --repo aws-e/adp \
  --name "delivery-evidence-${REGRESSION_ATTEMPT}" --dir "$PRIVATE_DIR"
```

The separate [standalone workflow](../../../.github/workflows/product-profile-regression-standalone.yml)
is scheduled or manually selects an existing release. Once its full independent
result producer is wired, an operator with the privately approved release ID
and manifest digest can dispatch it in a separate terminal:

```bash
: "${RELEASE_ID:?verified release ID required}"
: "${MANIFEST_SHA256:?verified manifest digest required}"
gh workflow run product-profile-regression-standalone.yml --repo aws-e/adp \
  --ref main -f release_id="$RELEASE_ID" -f manifest_sha256="$MANIFEST_SHA256"
```

Its artifact is `product-regression-<run ID>-<attempt>`; it never impersonates
engine correlation or supplies the engine's delivery evidence. The current
standalone job selects the manifest but does not yet produce
`standalone-results.json`.

## Known CI shard instability

`Test shard 8` of Gateway CI has failed this regression repair's head twice for
reasons unrelated to the change, which only adds live source producers under
`tests/e2e/product_onboarding`: once on an unrelated Bedrock pool deadline, and
once in run `40323515459` on
`modules/gateway/tests/proxy/test_mantle_real_route_fault_scenarios.py::test_f07_late_receipt_settles_unknown_before_new_spend[6]`
with `AssertionError: assert ['held'] == ['unknown']` (1 failed, 8379 passed).
That failure is the first recovery assertion of the `second_scan_delay=6`
parametrization: the scan reports `held` only for an attempt already resolved to
`unknown`, so a concurrently executing sibling scenario sharing the same
Postgres target can leave `killed-after` unknown before this case scans.

A third Gateway CI run of the same change, `40328534766`, then failed a
different shard with a different pre-existing concurrency scenario:
`Test shard 7` reported
`FAILED tests/orchestration/test_draft_revision_postgres.py::test_save_and_approval_races[revision-save_first] - TimeoutError`
(1 failed, 6203 passed, 1 skipped), while shard 8 and every other shard passed.
Gateway CI only collects `modules/gateway/tests`, so none of this repair's
files - live source producers under `tests/e2e/product_onboarding` and this
runbook - are even collected by the shards that fail, and the failing shard
moves between runs.

Treat a single-shard failure in these shared-Postgres race or Bedrock deadline
scenarios as shard instability: publish a fresh head so the required `Test`
aggregate re-evaluates, and record the run ID. Do not weaken, skip or re-scope
the proxy, metering or orchestration assertions, which are outside this
repair's accepted paths, to land a regression change.

## Release-to-issue evidence index

Keep the private release manifest and its five release observations
(`release-manifest`, `gateway-runtime`, `frontend-runtime`, `installed-cli`,
`release-health`) with the authorized run/attempt and
component readbacks. For every regression check below, retain the actual
selected command, JUnit or installed-CLI receipt, expected and observed result,
run/attempt/source and the actual `product-suite-cleanup.json` written by the
fixture teardown. The consolidated executor runs `pass-1` and `pass-2` with
distinct suite namespaces and unchanged GitHub run/attempt identity. Each
`issue-<number>-ac-<number>.json` indexes both passes and their cleanup receipts.
Cleanup includes independent retirement, membership restoration and released
ownership-lock readbacks. `evidence-index.json` lists the private files and
hashes; a report validator is not a live producer.

Before V10 AC-03, the executor retains the completed AC-01 and AC-02 attempts
from that same pass in `v10-prior-attempts.json`. It checks the actual selected
pytest command, JUnit, client observations, screenshots, operation readbacks,
and suite cleanup. `PRODUCT_V10_PRIOR_ATTEMPTS` points the release selector to
this private handoff; `product_v10_attempts.load_prior_attempts` rereads and
hash-checks those files. A failed teardown, missing observation, changed file,
or different run, requirements revision or pass prevents release acceptance.
The registered `product_v10_release_fixture` consumes that handoff before
creating a Product. It uses the existing release retirement lifecycle in its
own suite namespace. It executes foreign and revoked-user denials, an accepted
edit followed by a stale-revision denial, and replay of both the original
creation and edit keys. Independent API reads compare Profile values, history
and stored operation receipt fingerprints. CLI output and the resumed UI
session must agree with those reads. The full selector links prior AC attempts,
current execution, rollback and cleanup to the selected source and requirements.

`product_v10_rollback.ReleaseRollback` provides the protected rollback control
for that fixture. The protected environment must supply `ADP_DEPLOY_ROLE_ARN`
and `PRODUCT_V10_ROLLBACK_BASELINE`, a JSON object containing the reviewed
baseline's `source_revision`, `run_id`, and `run_attempt`. It verifies signed
immutable candidate and baseline receipts, matching schema and target, source
ancestry, immutable image tags, and current runtime before changing admissions.
The artifact workflow revision is kept separate from the regression workflow
revision. Deployment commands obtain this job's GitHub OIDC credentials directly
and reuse the existing protected Kubernetes switch; they do not use an operator's
ambient deployment credentials.

Restoration intent is saved in the existing owned fixture journal before the
first change. Independent snapshots retain the saved Profile, every history
revision, operation receipt fingerprints, and any selected onboarding session.
Rollback restores the candidate in a `finally` path. Retirement and ownership
release remain blocked until candidate restoration and saved-data readback
succeed. Autoscaling after the protected write is permitted only when all other
configuration remains unchanged and the current desired replicas are ready.

Both regression workflows acquire the Gateway deployment queue before the CLI
evaluation queue, so rollback cannot race a backend release or invert the lock
order. An always-run recovery step checks the two known AC-03 suite markers in
the same job, reclaims an interrupted suite's original durable lease, restores
the candidate, and verifies cleanup. It does not turn the failed test into a
pass. A lost runner or exhausted job timeout can prevent this step from running;
the durable journal and lease remain for explicit recovery. Fixture registration
and local control tests do not establish deployed acceptance; both fresh live
passes and the final evidence review are still required.

The V10 deferred-peer fixture reuses an owned Idea Product in its separate suite
namespace. It checks both unavailable reasons in the served UI, makes repeated
authenticated requests, resumes the saved session through the installed CLI and
UI, and compares Profile history and source lineage. Its revoked-access case
temporarily withdraws the owned test user's membership through the existing
protected control and restores it before further reads or cleanup. The same
token is exercised before and during revocation; an invented revoked login
cannot replace that transition.

The independently read operation inventory must retain the same setup operations
and receipt fingerprints, with no pending work, provider handles or callbacks.
The saved session must contain no handoff operation or proposal. This is the
implemented deferred-peer dispatch boundary: these routes return unavailable
before creating work. Local transport-denial tests also cover that code path;
the live fixture retains actual responses and persisted observations rather than
manufacturing empty external peer logs. Membership, screenshots, CLI output,
API observations and owned cleanup remain private evidence. Positive Context/L5
integration remains deferred under the accepted scope.

The V10 CLI journey fixture keeps the actual workflow run/attempt identity for
all three starting points. It creates a separate Product and Project for each
journey and verifies retirement before creating the next one. Each journey
retains its browser capture, installed CLI results, API readbacks, source
selection inventory and cleanup receipt. Distinct Product/Project identities
prove fixture separation; invented workflow run IDs do not.

The V06 source and V07 effect/resume cases also use separate, fixed fixture
names and Project-scoped retry keys. Retrying one action reuses its key; another
Project in the same workflow receives a different key. Protected retirement
checks the original source selections, retained history and Product/Project
ownership. It uses the normal source-unlink fence to cancel outstanding
read-only verification, retains proposals and receipts, and never deletes a
repository, cloud account, document or credential. Shared scopes, active
execution budgets and unresolved model-call outcomes prevent retirement.

| Original verification issue | Required regression checks | User surface and independent proof |
|---|---|---|
| [V04 #8250](https://github.com/aws-e/adp/issues/8250) | `issue-8250-ac-01`, `issue-8250-ac-02`, `issue-8250-ac-03` | Served UI, gateway and installed CLI scope isolation, denials and cleanup. |
| [V05 #8252](https://github.com/aws-e/adp/issues/8252) | `issue-8252-ac-01`, `issue-8252-ac-02`, `issue-8252-ac-03` | Served UI and CLI resume, progress and recovery. |
| [V06 #8256](https://github.com/aws-e/adp/issues/8256) | `issue-8256-ac-01`, `issue-8256-ac-02`, `issue-8256-ac-03` | Live connected-source reuse, status and recovery; offline report validators do not qualify. |
| [V07 #8258](https://github.com/aws-e/adp/issues/8258) | `issue-8258-ac-01`, `issue-8258-ac-02`, `issue-8258-ac-03` | Served guidance journeys plus live effect and resume proof. |
| [V08 #8261](https://github.com/aws-e/adp/issues/8261) | `issue-8261-ac-01`, `issue-8261-ac-02`, `issue-8261-ac-03` | Owned administrator, repository and provider handoff readbacks. |
| [V09 #8264](https://github.com/aws-e/adp/issues/8264) | `issue-8264-ac-01`, `issue-8264-ac-02`, `issue-8264-ac-03` | Saved budget provenance, denials and resume. |
| [V10 #8267](https://github.com/aws-e/adp/issues/8267) | `issue-8267-ac-01`, `issue-8267-ac-02`, `issue-8267-ac-03` | Installed-CLI full journey, unavailable peer and release evidence. |
| [V11 #8268](https://github.com/aws-e/adp/issues/8268) | `issue-8268-ac-01`, `issue-8268-ac-02`, `issue-8268-ac-03` | Served full journeys, cross-client resume and release regressions. |
| [V12 #8273](https://github.com/aws-e/adp/issues/8273) | `issue-8273-ac-01`, `issue-8273-ac-02`, `issue-8273-ac-03` | Real Catalog API, served UI, history and recovery; provider-native work resolution remains a source prerequisite. |
| [V13 #8276](https://github.com/aws-e/adp/issues/8276) | `issue-8276-ac-01`, `issue-8276-ac-02`, `issue-8276-ac-03`, `issue-8276-ac-04` | Source-owned published Insights snapshots and installed-CLI readback; offline checks are not live evidence. |

Browser verification accepts a deployment from an earlier commit only when
the complete component input fingerprint matches the selected source. It still
verifies the signed deployment receipt and every served asset. Evidence keeps
both the selected source and the actual backend/frontend source revisions;
changes to application code or build inputs require a matching deployment.
The checkout must retain both revisions so compatibility can be verified even
when a test runs from an isolated evidence directory.

The engine pins its own reviewed `main` revision, which advances every time a
repair or follow-up change merges, while the named shared release stays
immutable. Setup therefore verifies **lineage** rather than equality:
[`product_shared_release.py`](../../../tests/e2e/product_onboarding/product_shared_release.py)
requires the release manifest's `source_revision` to be the engine source
itself or an ancestor of it, with both revisions present in the engine
attempt's full-history checkout, and the engine source identical to the
revision actually checked out. A release built from a revision the attempt does
not contain, a short or non-commit revision, or a checkout that differs from the
pinned source still fails before any fixture allocation, and the exported
`PRODUCT_EXPECTED_REVISION` remains the release's own source revision so live
readback keeps asserting the deployed components' commit. Standalone selection
transports no engine source and so can never claim engine lineage. Run
`40338993789` failed with
`ValueError: Selected Product release differs from the engine source` because
the old equality check made the shared release unusable as soon as `main` moved
past it.

The other four required checks are `baseline-regression`, `repeatability`,
`cleanup` and `evidence-index` are assembled by `product_completion_attempt.py`.
It executes the existing Product create/conflict/evidence baseline alongside
each full inventory, checks identical successful selectors and disjoint owned
Product/Project IDs between passes, and validates cleanup before indexing
evidence. An incomplete producer or fixture inventory fails before allocation.
This assembly does not supply missing scenario adapters or configure deployment
credentials; those prerequisites must be completed before live dispatch. With the four live Insights criteria explicitly
deferred, there are **31 active regression checks**. The original Insights
inventory above remains recorded for later integration and cannot be reported
as passed. Link the private packet to each issue's
own acceptance criterion without pasting sensitive evidence. Associate both
full live passes with the **same** release ID and digest; record failures,
skips, not-run checks and recovery attempts rather than treating them as passes.
The [inventory](../../../tests/e2e/product_onboarding/product_completion_inventory.py),
[runner](../../../tests/e2e/product_onboarding/product_completion_runner.py) and
[delivery adapter](../../../tests/e2e/product_onboarding/product_completion_delivery.py)
are the executable source of the check/fixture mapping and refusal rules.

### Controlled expiry of an owned financial proposal

The `financial_expired` fixture imports a real authorized financial document,
then retires only that suggestion through the existing protected
`POST /internal/v1/product-evaluation/retire` endpoint. Its original owned Product
manifest includes `proposal_retirement` with the exact `session_id`, `proposal_id`
and current `revision`. The normal evaluator identity, retirement capability,
verified caller role and complete fixture ownership checks still apply. This
control is limited to the named expiry case; it cannot expire a normal Product's
suggestions, choose an arbitrary clock, edit proposal values or remove the Product.

The server records the expiry instant and an `expireFixtureProposal` operation
with the original/new expiry and before/after proposal fingerprints. The runner
persists intent before the request, recovers a lost response through the same
operation, and independently checks its receipt fingerprint through the stored
operation listing. The ordinary confirmation API must then return
`410 proposal_expired` without changing saved financial values. Final fixture
retirement retains the source, proposal and control receipt as audit history.

The registered denial fixture uses a separate owned Product for each stale,
expired, revoked and invalid-period case. It submits through the browser,
installed CLI or API specified by AC-02 and compares independent reads before
and after the rejection:

- Saved Profile, session and provenance remain identical. Allocations retain
  their exact `75.00 USD` amount, currency and dates, remain `proposed`, and carry
  no enforcement or execution-policy reference. Unexpected financial or allocation
  fields, including claimed actuals, fail the check.
- The Project execution-budget and Product metered-spend APIs report no limit,
  reserved or charged spend, or attributed usage, including zero-cost usage.
  Missing or unavailable accounting fails; it is never replaced by zero.
- The complete stored operation inventory remains identical and has no pending
  operation, provider-operation handle or callback. The connected business-case
  document retains the Git blob and content hashes observed through the
  workflow's separate read-only GitHub credential.

These are the financial records and provider boundary implemented by Product
onboarding. The fixture does not manufacture empty external approval, FX or
business-actuals ledgers. It retains the actual source, API and operation
readbacks, client attempts and verified owned cleanup for the combined review.
Invalid onboarding inputs use the same structured validation response as the
Product API: a code and field reasons, without echoing submitted values.

### Dedicated AWS source for V06

The protected browser fixture configuration needs `source_status_connection`
with `connection_id`, `account_id`, `role_arn`, `region`, `label` and `owner_id`.
Use a personal connection belonging to the dedicated ordinary fixture owner.
Its label starts with `eval-product-v06-`; its role is the matching
`ADP-Agent-<label>` role created from that connection's setup. It must already be
verified, have no expiry and be reserved for regression. Use an approved customer
test account: the platform account is not eligible for personal connections.

The account owner provisions the role using the existing connection setup, with
its generated ExternalId and owner session tag. Independent verification also
needs the protected checks role to assume this exact test role with that same
ExternalId and `adp:user_id` tag. Configure that narrowly in the test account and
checks-role policy; the regression does not write IAM or grant itself access.
Do not attach platform-administration permissions to this fixture role.

Before allocating a Product, the runner checks the configured connection and
calls STS under its selected role. Source discovery must match its connection ID,
account, region and role. The status case waits for the real 15-minute binding
expiry (up to 1,200 seconds by default; `PRODUCT_V06_STATUS_WAIT_SECONDS` can set
the wait bound without changing the server clock).

The unavailable/revoked phases withdraw the connection's saved verification via
the existing conditional metadata API. They preserve its visibility, fields and
provider resources. This exercises withdrawal of ADP source authority, not an
IAM-role deletion. Restoration calls the real fresh AWS verification API and
checks unchanged connection fields. Intent and observations remain in the
existing encrypted fixture journal; failed restoration prevents Product cleanup
and lease release. Interrupted runs use the existing fixture recovery command.
The private `v06-connection.json` artifact records both withdrawal phases and
restoration without setup URLs, ExternalIds or AWS credentials.
