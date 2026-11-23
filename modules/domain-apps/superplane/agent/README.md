# Superplane GitHub requests and worker assets

Describe the workload you want in a GitHub issue, then mention
`@agent-superplane-operator` in a comment to invoke the configured agent. The
[Superplane request template](../../../../.github/ISSUE_TEMPLATE/superplane-request.md)
is optional; an ordinary-language request is sufficient. For example:

> Deploy my chosen model for 50 concurrent users in the research workspace.
> Use AWS Spot in Europe. Choose suitable GPU capacity, show me the plan and
> estimated cost, then deploy and test it within the approved budget. Post
> progress here and delete the test resources when finished.

Specify model/job, performance needs and any location, cost, time and retention
constraints you have. The agent should determine sizing and implementation from
the registered workspace, installed capabilities and connected providers, then
post a plan, progress and measured results. Required native approvals still
apply. Workspace discovery and execution depend on the installed runtime;
these instructions do not create missing connections or an execution profile.

## Build the optional assets

The shared worker image includes core personas and skills by default. To build a
worker with the existing Superplane operator and SkyPilot planning skill, run
this from the repository root with a Docker BuildKit-compatible builder:

```sh
docker build --build-context superplane-assets=modules/domain-apps/superplane \
  --build-arg DOMAIN_ASSETS=superplane-assets \
  -f modules/agent-factory/agent-worker-image/Dockerfile \
  -t superplane-worker:local .
```

The context root must be the Superplane **module**, not its `agent/` folder:
the worker copies `/agent/` from the selected context into the stager. Without
the build context and argument the core-only worker remains unchanged. This is
an image build, not a deployment or an authorization to run a GPU workload.
Selecting the optional context without the manifest, operator, skill, helper or
references fails staging rather than producing a core-only worker under a
Superplane label.

The selected image installs the files in `package-manifest.json` beneath
`/app/personas/` and `/app/skills/`. The builder in
`/app/skills/skypilot/scripts/capacity_task.py` uses only Python's standard
library; no optional Python dependencies are currently declared. The worker
does not install arbitrary domain requirement files from staging. If a future
skill needs packages, add an explicit opt-in dependency installation and test
it before declaring that package available in the selected image.
