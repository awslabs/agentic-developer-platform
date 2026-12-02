# Node prerequisites for new flow proposals

Use this contract in both adp-flow and AI-DLC. During the existing interview or
planning stage, inspect the repository, deployment manifest, workflow definition
and registered environment connections. Record each prerequisite on the node
that consumes it; do not leave executable requirements only in story prose.
Ask the owner only for unresolved decisions. Never invent a target, permission,
credential, workflow, revision or successful check. Store credential references,
never credentials.

## Fill known facts before asking

Read the shared Product profile with authenticated
`GET /v1/products/{product_id}/profile`, as well as the selected ADP Project's
source bindings. The project-scoped `adp product show` response alone is not this
shared profile. Use the current ADP session transport or hosted worker's existing
authenticated API access. Never ask the owner to transcribe values already saved
there. In hosted AI-DLC, run the bundled `adp-flow-context`: its `product_profile`
is this shared profile, and `project_profile` carries the selected Project and
source bindings. It uses the existing run/pod proofs, not a user CLI login; do
not configure an `adp` deployment or ask for login credentials in the worker.
Save a fresh snapshot as `facts.product_profile`; save verified repository
`default_branch` values and the effective engine deployment manifests in
`facts.deployment_manifests`, keyed by repository identity. For the legacy adapter
this is the gateway's packaged manifest; for generic delivery it is the manifest
from the node's reviewed `delivery_contract`. Do not substitute an arbitrary
workflow file for the effective deployment contract.

Resolve defaults in this order: explicit story/owner choice, compatible saved
Product configuration, then verified repository/manifest facts. Existing Product
code-repository defaults and delivery-home bindings seed repository selection;
respect the requested provider and affected repository. Use named environments'
`deployment_target` references, never their display labels as engine IDs.

`prerequisite_defaults.py` in this directory fills missing release target,
repository, workflow, component, evidence, environment input and default branch
when exactly one compatible, healthy, Project-bound environment/manifest matches.
It preserves substantive explicit values and returns named candidates when there
are several matches. Start with an explicit operate executor and a release binding
containing the planned predecessor/build references; the resolver fills missing
environment facts, not story intent or future SHAs. A unique exact component
selector can supply the component; wildcard selectors cannot invent one.

`facts.node_environment_selections` can map a node to an already chosen profile
environment ID or environment class (for example `development`). adp-flow accepts
story aliases; AI-DLC uses full addresses. Do not silently select production when
no target or environment scope was chosen. Configured-but-unhealthy sources need
discovery/verification, not a question asking the user to retype their IDs.

The resolver records applied values and their sources. Include a compact summary
in the existing interview/plan review, for example: “Using Development → service
workflow from Product configuration.” It suggests required environment policy
entries without changing authority itself; incorporate only scope-compatible
entries in the proposed policy during that same review. No extra approval gate.
Unresolved choices block the adp-flow writer before it writes plan artifacts. The
standalone resolver retains the draft and report but exits nonzero; resolve those
choices before submission, even if the draft passes structural validation.
For multiple matches, ask one choice using the actual environment names and the
recommended option justified by the story's scope. Ask for new configuration only
after automatic discovery cannot supply it. Re-run validation after filling facts.

For every story, identify its executor, completion evidence and required inputs.
Use the existing `LoopProposal` fields: `executor`, `required_inputs`, `criteria`,
`evidence_expectations`, `operational_release_binding` and `delivery_mode`.
`required_inputs` entries have distinct `name`, resolvable `source` and optional
`description`. Supported references are `repository:<identity>`,
`environment_connection:<connection-id>` (`environment:` is also supported),
and `node:<producer-address>`. Repository and environment references must be
within the proposed policy. An operations story needs an explicit operate
executor and named prerequisites. A generic operational investigation does not
need a deployment workflow; a deployment does.

For a deployment, verify and record:

- An agent executor with `role: operate` and persona `operations` or
  `agent-codex-operations`; the proposed policy must permit `operate`.
- The registered GitHub repository binding and named environment connection.
  Resolve the manifest target to that connection; a target ID is not a connection ID.
- Exactly one `deployment_workflow:<filename.yml>` input and exactly one
  `runtime_verified:<component>` evidence expectation. Inspect that workflow's
  dispatch inputs, execution permissions, verification artifacts and recovery path.
- An `operational_release_binding` with repository, manifest target, component,
  workflow, default branch, predecessor receipt types and build prerequisites.
  Each predecessor needs a named `node:` input. Build prerequisites must produce
  verified merges in the release repository. Do not mark a deployment `code_only`.

Bind future builds to their producer nodes, without requiring a SHA or receipt
that cannot exist yet. The engine resolves the receipts at execution. For work
against an already existing build, the engine also supports three explicit inputs:
`deployment_source_revision:<40-character lowercase SHA>`,
`deployment_definition_revision:<40-character lowercase SHA>` and
`deployment_branch:<branch>`. Require exactly one of each; never mix literal pins
with a release binding. Prefer release bindings for new delivery flows.

For adp-flow, put the fields above in the interview's `node_contracts` mapping,
keyed by story alias. The writer resolves aliases in `node:` sources, predecessor
addresses, `build_prerequisites` and `definition_predecessor`. AI-DLC writes these
fields directly on proposal nodes, using full four-segment addresses.
For example, this adp-flow contract consumes a future build:

```json
{
  "story-deploy": {
    "executor": {"schema_version": 1, "kind": "agent", "role": "operate", "persona": "agent-codex-operations"},
    "required_inputs": [
      {"name": "build", "source": "node:story-build"},
      {"name": "environment", "source": "environment_connection:example-connection"},
      {"name": "workflow", "source": "deployment_workflow:deploy.yml"}
    ],
    "evidence_expectations": ["runtime_verified:service"],
    "operational_release_binding": {
      "repository": "example/service", "target": "example-target", "component": "service",
      "workflows": ["deploy.yml"], "default_branch": "main",
      "predecessors": [{"address": "story-build", "receipt_kind": "verified_merge"}],
      "build_prerequisites": ["story-build"]
    }
  }
}
```

Run `check_proposal.py` from this shared directory along with the gateway schema
validator before submitting a new proposal, and again after materialization edits.
The checker names incomplete nodes and rejects impossible references, cycles,
policy mismatches and incomplete deployment contracts. The adp-flow writer runs
it before writing any plan artifacts. A human readiness gate does not satisfy
these mechanical prerequisites. Keep incomplete work as an authoring draft;
resolve missing facts or split independent code work from blocked live work
before emitting it for acceptance.

These are static authoring checks. They do not prove that a connection is live,
a workflow exists at the eventual revision, credentials have sufficient access,
or a feature flag is enabled. Inspect those facts during authoring where access
allows; use the gateway preview and retain runtime rechecks for changes after
authoring. Do not describe a successful structural preview as live verification.
Existing accepted plans are not revalidated by this authoring checker.
