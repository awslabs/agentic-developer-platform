# Verified authoring facts

Save `facts.json` inside the plan directory before issue publication. Obtain the
Product default home, ADP Project and budget through the ADP CLI. Honor the owner's selected provider and repository: `home_repository` is this flow's home, which may differ from the saved Product default. The current Product default-home API only accepts GitHub; no Product update is needed to use a registered GitLab flow home. For GitLab,
use `scripts/gitlab_repositories.py --product PRODUCT --project PROJECT` to read
the authoritative registered sources. Copy their exact repository connections;
never infer a Product binding from a repository name or GitLab group membership.

Example shape with fictional identifiers:

```json
{
  "product_id": "example-product",
  "project_id": "example-adp-project",
  "org_id": "example-org",
  "home_repository": "example/product/home",
  "spec_revision": "example-commit-sha",
  "emitted_at": "2026-11-17T12:00:00Z",
  "project_budget": {"available_usd": null},
  "repositories": {
    "example/product/home": {
      "provider_repository_id": 27,
      "repository_connection": {
        "provider": "gitlab",
        "instance": "https://gitlab.example.com/gitlab",
        "project_id": 27
      }
    },
    "example/product/component": {
      "provider_repository_id": 28,
      "repository_connection": {
        "provider": "gitlab",
        "instance": "https://gitlab.example.com/gitlab",
        "project_id": 28
      }
    }
  }
}
```

The top-level `project_id` is an **ADP Project ID**. The connection's numeric
`project_id` is a **GitLab project ID** and must equal `provider_repository_id`.
Use the canonical registered HTTPS instance, including any base path, without a
trailing slash. `spec_revision` is a nonempty string, typically the home checkout
commit SHA; it is not the Product's integer profile revision. `available_usd`
is the Project's remaining budget, or `null` for an uncapped, metered Project.

For GitHub, each repository instead has `provider_repository_id` and
`repository_connection: {"provider": "github", "installation_id": 201}`.
Existing facts with a flat `installation_id` remain supported. Do not mix
GitHub and GitLab in one authored flow.

GitLab publication verifies the ADP registry and each live project before any
issue creation. The existing `adp gitlab setup` configures `glab`; publication
checks its host, HTTPS protocol and base path. It keeps `GLAB_CONFIG_DIR` when
set, ignores ambient CI credential/host overrides and uses the owner's configured
credentials. An expired session must be refreshed through ADP, not replaced with
an unrelated token. No credential values belong in facts or publication receipts.

For an unpublished epic, use a stable temporary plan-directory name under
`docs/delivery-flow/plans/`. After publication, rename it to include the home
repository name and epic IID, retaining all facts and the issue ledger. The same
ledger must be used on every retry. Commit only material appropriate for the
delivery home's visibility; private Product identifiers do not belong in public
documentation.

An empty live registry result is rechecked twice, fifteen seconds apart, when
Product automation confirms repositories in the selected ADP Project. A still
unready registration stops publication with a synchronization message; the
skill never treats old automation metadata as current execution authority.

## Product defaults for prerequisites

Before asking for deployment details, read authenticated
`GET /v1/products/{product_id}/profile` and save the response as `product_profile`.
This is the shared Product profile, not the project-scoped `adp product show`
response. Preserve its `product_id`, `revision`, `resources` (including binding
Project IDs and health), and `environments` (including `deployment_target`).
Keep `facts.project_id` set to the selected ADP Project.

Add each verified repository's `default_branch` under `repositories`. Save the
effective engine deployment manifest for each repository under
`deployment_manifests[repository]`, retaining its `schema_version` and `entries`.
Use the gateway's packaged manifest for the legacy adapter or the manifest derived
from the node's reviewed generic `delivery_contract`; never invent or substitute
an unregistered workflow. The resolver joins the named Product environment to an
enabled manifest `entry_id` using `deployment_target`. It derives workflow and
connection IDs from that entry, not the profile resource's display name.

If the existing interview already selected an environment ID or class, record
`node_environment_selections`, for example `{"story-deploy": "development"}`.
No selection is needed for a unique compatible non-production environment.
Multiple matches return named choices. Explicit target/workflow/branch values
remain authoritative; incompatible saved facts are reported for reconciliation.

The writer automatically applies these defaults before validation and records
sources in `policy-intent.json` and `README.md`. Missing policy scope produces a
concrete suggested connection entry for the existing scope review, not an
automatic grant. See `_shared/prerequisites.md` for the common procedure used by
both authoring paths. These snapshots are authoring evidence, not proof that
live access will remain available at dispatch.
