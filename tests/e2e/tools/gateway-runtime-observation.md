# Observe an installed gateway release

`gateway-runtime-qualification.yml` collects fresh evidence for the gateway
already serving an authorized development environment. It is useful when an
old deployment's artifacts have expired or its historical completion does not
include a native runtime receipt. It performs reads through the existing
protected deployment identity; it does not deploy, migrate, reconcile resources,
or change delivery-flow history.

Select the currently installed source revision and image digest independently
from the gateway deployment and ECR. Dispatch the workflow from `main` with
those values, the target account and cluster, and the reviewed observer commit.
The observer must belong to main history and contain the same workflow bytes
as the dispatch commit. Select the expected Product admission settings explicitly.

| Check | Evidence required |
| --- | --- |
| Target and source | AWS identity and kubeconfig select the requested account/cluster; the source's ECR tag resolves to the installed digest; the separate source checkout is unchanged. |
| Gateway rollout | Every serving replica belongs to the deployment, runs the selected digest and is ready. Pod UIDs, container IDs and deployment generation remain unchanged during observation. |
| Schema, CLI and health | Every serving pod reports the selected migration head and CLI manifest hash, expected Product settings and a healthy local endpoint. Database queries run in a read-only transaction with time limits. |
| Other gateway writers | The existing writer helper, in `--verify-only` mode, checks the configured writer inventory, source hashes and worker trust. |
| Scheduled engine | The existing engine helper, in `--verify-only` mode, checks the installed image and admission configuration. |

On success, the `observe` job publishes
`gateway-runtime-observation-{run_id}-{run_attempt}/observation.json`. A rollout
or failed check produces no passing artifact. Wait for the current deployment
to finish before selecting a fresh target; do not restore an old image to make
an observation pass. Temporary checkout, kubeconfig and output files are removed
even when a job step fails. No provider fixture is created.

The artifact keeps two sources distinct:

- `source_revision` and `definition_revision` identify the authenticated workflow
  run. `collector_revision` records its reviewed collector checkout.
- `runtime_revision` and `image_digest` identify the observed installed gateway.

A repository evaluation must pin the actual workflow source/definition and
check the observed runtime revision, image, account, environment, resource and
all five named check outcomes. Do not treat this artifact as a deployment receipt
for an old execution or enable a provenance rule that equates observer code with
installed code. Any change to an accepted evaluation must use supported plan
amendment and retain its other deployment and acceptance requirements.

This report sets `live_acceptance=false`. It proves gateway runtime health and
source parity only. The installed Claude/Codex tool matrix, real provider calls,
identity isolation, failure recovery, cleanup, shared Jira verification and
Forge setup still require their own evidence.
