# Shared Product Profile

The Profile tab belongs to a Product. Switching the workspace Project changes
Build, budgets and execution scope; it does not change the Profile resource list
or section completion.

The Profile contains Product details, Code repositories, Environments, Backlog,
Plans & timelines and Knowledge. Repository purpose is Product code or Reference; a Product may
choose one default code repository. This is separate from the delivery home
repository used for epics. Named environments have a type, a connected account
or deployment application, and an optional deployment target. Dev and Prod can
share an account while identifying different namespaces, stacks or applications.

Use **Add repository** to choose GitHub or ADP GitLab. GitHub lists repositories
from an authorized organization. ADP GitLab offers existing repositories in the
Product's managed space and **Create repository**, which opens GitLab's native
form in another tab with that space preselected. After creating, refresh the list
and add the repository to the Product. ADP sign-in and team membership supply
GitLab access; no separate token is requested. Creation requires a ready space
and a team role mapped to GitLab Developer or higher. Native repository listing,
linking and access verification work independently of the optional DevLake
module. Product source admission, team membership and verification requirements
still apply; DevLake enrichment and collection retain their separate controls.

Use **Add AWS account** in Environments to select an existing verified account
or connect a new one, then name its environment. Setup returns to account
selection. Additional environments can share the same account. Product additions
use the Base Project automatically. **Other tools and advanced settings** retains
the full connection manager, workflows, repository templates and explicit Project
selections. Knowledge opens the existing Product team collection; personal
knowledge remains separate.

Use **Add backlog link** to name each place where the Product's work is planned.
Each entry has a unique label, a source (**Jira**, **GitHub Projects** or **GitLab**)
and an HTTPS link to a project, board or issue list. A Product can have several
backlogs, including several from the same provider. Provider icons and labels
keep them easy to distinguish. Edit or remove one entry without changing the
others. Existing connected trackers remain in the same Backlog list, and
**Connect Jira** remains available when an ADP connection is wanted.

Backlog links do not require an ADP provider connection. Users open them with
their existing provider sign-in. Agents can read the links from the Product
Profile and use the user's available, authorized provider identity on a Dev Box
or local machine. Saving a link does not sign in, fetch its contents, create a
credential, verify provider access or authorize a tool operation. Do not put
credentials in a link.

Use **Add plan link** in **Plans & timelines** for roadmaps, project plans and
release milestones. Each entry has **Name**, **Source** (a dropdown with **Jira**,
**GitHub** and **GitLab**) and **Link**. Add multiple entries, including several
from the same system, and edit or remove each independently. These links are
shared Product context across its Projects. They do not change Backlog entries.
Agents can discover the links through the Product API and CLI and read the plans
using their existing authorized provider access. Dates and milestones remain in
the linked plans; saving a link does not fetch or synchronize their contents.

The GitLab creation handoff requires both the updated Gateway and the GitLab
SSO validator installed by
[`configure-portal-sso.py`](../../modules/source-control/gitlab/scripts/configure-portal-sso.py).
Roll out the validator before enabling the new Gateway/frontend journey; an
older validator rejects the signed native-form query. The validator accepts
only `/projects/new?namespace_id=<positive integer>` under GitLab's configured
relative root, in addition to existing home paths. Arbitrary return URLs and
queries remain rejected. Validate the native form and Product binding on the
target deployment after rollout; local fixtures do not establish live acceptance.

## Persistence and API

Migration `183_product_profile_config` adds nullable
`products.profile_configuration`. Existing Products need no data rewrite.
Repository settings use a stable identity derived from source kind, provider,
namespace and native ID. The Product catalogue groups matching bindings across
active Projects. Existing named environment selections are included until
explicitly edited or removed. Labels are display metadata, never source authority.

`GET /v1/products/{product_id}/profile` returns the shared resources, environments,
section completion and Base Project. `PATCH` accepts Product fields and a partial
`profile_configuration` update. It uses the existing `If-Profile-Revision` and
`Idempotency-Key` contract, product-wide audit history and stale-write responses.
Repository map entries update individually. Environment map entries upsert by ID;
`null` removes that named environment without unlinking its account. A default
repository must be accessible Product code. Optional section applicability is
saved separately and never deletes linked resources.

`profile_configuration.backlog_links` is a partial map keyed by a stable link ID.
Each value has `label`, `provider` (`jira`, `github` or `gitlab`) and `url`;
`null` removes that entry. Labels must be distinct within the Product. The map
supports up to 200 entries and uses the existing Product revision, receipt and
history contracts. It is stored in the existing JSON configuration, so no new
database migration is needed. Self-hosted Jira, GitHub and GitLab URLs are
supported; only HTTPS links without embedded credentials are accepted.

`profile_configuration.plan_links` uses the same entry structure, partial-map
updates, 200-entry limit and revision/history contracts. Names are unique within
the Plans & timelines section; a plan and a backlog may have the same name.
Reads return a `plan_links` array alongside `backlog_links`. Both lists are
stored in the existing Product JSON configuration.

For example, the shared Profile read and `adp product show --json` return:

```json
{
  "backlog_links": [
    {
      "id": "engineering",
      "label": "Engineering",
      "provider": "github",
      "url": "https://github.example.test/orgs/example/projects/1"
    },
    {
      "id": "support",
      "label": "Customer support",
      "provider": "jira",
      "url": "https://jira.example.test/projects/SUPPORT"
    }
  ]
}
```

In CLI output this list is under `detail.shared_profile.backlog_links`:

```bash
adp product show --product "$PRODUCT_ID" --project "$PROJECT_ID" --json \
  | jq '.detail.shared_profile.backlog_links'
```

To discover the Product's project and release plans:

```bash
adp product show --product "$PRODUCT_ID" --project "$PROJECT_ID" --json \
  | jq '.detail.shared_profile.plan_links'
```

Each returned plan has `id`, `label`, `provider` and `url`, for example:

```json
{
  "plan_links": [
    {
      "id": "release-plan",
      "label": "Release 2.0 plan",
      "provider": "gitlab",
      "url": "https://gitlab.example.test/example/platform/-/milestones/2"
    }
  ]
}
```

Audit receipts retain raw `profile_configuration`; responses derive the authorized
`shared_profile`. Its `revision` identifies the saved settings, while
`catalogue_revision` identifies the current Product resource catalogue. Source
permissions and health are always checked at read time, including historical reads.

The existing project profile read (including `adp product show --json`) also
returns `shared_profile`. This gives agent and service consumers the same saved
repository purposes and environment definitions alongside project configuration.
The standalone Product read includes the Knowledge store's saved asset count;
project reads mark this cross-store completion check unavailable when not read.
An unavailable Knowledge store is not reported as an empty collection.

## Completion and authority

Completion counts five sections, not individual resources. Product details need
name, purpose and owner. Code requires a Product code repository; environments
require a named connected target; backlog requires a named link or linked tracker; Knowledge
requires a shared asset or linked document. Optional sections can be marked not
applicable. Missing sections link directly to their card. Connection verification
and ingestion health are separate from saved configuration completion.
Plans & timelines is optional reference context and does not change the five
completion sections. Its navigation link is always available in the Profile.

Product team and platform-admin visibility checks remain in effect. Resource
metadata is redacted when the actor cannot access the underlying connection.
Service projections include only bindings permitted by the current source grant.
The product's saved completion does not drop because connection access or health
changes, although an inaccessible resource's details remain hidden.

The catalogue retains source binding IDs, generations and revisions, and Product
Project relationship IDs and revisions for Engineering Insights lineage. Shared
settings do not widen grants, copy credentials, rewrite project selections or
change run attribution. Execution continues to resolve an explicit Project or
the Product's Base Project and apply existing source permissions. The engine
requires no Product-specific rules or new readiness gates.
