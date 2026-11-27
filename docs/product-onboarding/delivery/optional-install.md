# Optional guided onboarding installation

Select guided onboarding with Product profiles on the canonical release path:

```bash
./deploy.sh --release "$ADP_RELEASE" --aws-profile "$ADP_PROFILE" \
  --env "$ADP_ENVIRONMENT" --region "$ADP_REGION" \
  --product-profile on --product-onboarding on
```

Add `--update` for an existing deployment. Follow the
[deployment guide](../../adp-platform-deployment/deploy-with-agent.md) for target,
release, preview and execution requirements. GitLab hosting, runners and agent
execution have their own selectors; guided onboarding does not enable them.

Fresh installs default to onboarding off. An unspecified selection preserves the
account's live setting or its retained Terraform input. Explicit `off` closes new
onboarding writes while saved sessions and their read-only receipts remain
available to their authorized owners. Existing provider-operation recovery keeps
its original controls. Disabling onboarding does not delete saved Products.

The gateway Terraform module owns `product_onboarding_enabled` and its String
parameter `/adp/<environment>/gateway/product-onboarding-enabled`. Onboarding
requires `product_profile_enabled=true`. Both admissions stay closed while the
canonical launcher deploys and migrates the gateway and publishes matching
frontend/CLI artifacts. The final checkpoint checks the selected receipt, live
parameter, immutable image, schema heads and served client hashes before opening
the selected flags together. Retrying that checkpoint reads back the current
state; it does not blindly replay an uncertain patch.

Basic guided onboarding uses deterministic next-step hints. It requires no model,
repository, budget or external connector. In the UI, open a Product's **Profile →
Start or resume guided onboarding**. The same saved session provides next-step
guidance, progress and links to information editing or optional financial planning.
The **Budget & spend → Financial planning** entry resumes that session too.
Leave metered model assistance unselected for basic setup. Saving
financial plans or choosing **Financials Later** does not authorize spending.
Model assistance and provider-backed discovery/repository operations require
their separate configuration, entitlements and explicit actions.

## Native release proof

Local deployment, API and component tests do not establish native acceptance.
For each selected RC, retain its gateway image digest, migration head, served
frontend hashes and installed CLI hashes with the deployment receipts. Use a
fresh run-owned Product and authorized fixture actor in a disposable test scope;
do not repurpose an operator's Product, membership or credentials.

The maintained synchronous Playwright adapter is
[`optional_install.qualify`](../../../tests/e2e/product_onboarding/optional_install.py).
Call it from the release's private evaluator after confirming fixture ownership
and the source/client identities:

```python
from tests.e2e.product_onboarding.optional_install import qualify

result = qualify(
    authenticated_page,
    origin=private_frontend_origin,
    fixture=owned_product_binding,  # tenant_id, product_id, project_id, run_id
    api_read=independent_authorized_get,
    cli_resume=installed_cli_resume,
    record=private_evidence_recorder,
)
```

The GET callback receives an API-relative path and returns JSON after checking
HTTP success. It must use an independent authorized client, not data copied from
the browser. The CLI callback must run the installed public CLI on the evaluator
host, check exit zero, and return the command envelope's session detail:

```bash
adp onboard resume --product "$PRODUCT_ID" --project "$PROJECT_ID" \
  --session "$SESSION_ID" --json
```

The adapter starts a session through the served UI, requests deterministic
guidance, confirms it did not change the Product, defers optional financials,
reloads the browser and compares the resumed session with installed CLI and
independent API readback. Record browser traces/screenshots privately alongside
its JSON receipts. The fixture owner retains responsibility for normal scoped
retirement and cleanup evidence. The adapter creates no tenant, Product,
membership, credential or provider resource, and performs no cleanup.

On a failure, preserve its session, original operation receipts, release binding
and evidence before fixing and publishing another RC. Do not mark a deployment
qualified from a prepared adapter or a partial run. This basic install check does
not qualify optional model calls, provider handoffs, repository creation or the
broader onboarding delivery plan.
