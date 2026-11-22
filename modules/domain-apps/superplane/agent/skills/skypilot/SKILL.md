---
name: skypilot
description: >-
  Use for issue-driven GPU capacity requests: express workload requirements,
  let SkyPilot select and provision machines, and prepare those machines for
  Superplane EKS workloads through the hybrid networking and node-join path.
metadata:
  domain: superplane
  upstream: aws-innovate/AISuperPlane/.claude/skills/skypilot
  authentication: existing ADP run and workspace connection
---

# SkyPilot for Superplane

The user describes a workload in a GitHub issue and tags an ADP agent. Turn that
intent into GPU requirements, use SkyPilot for machine selection and provisioning,
connect the machines to the workspace EKS cluster, then submit the workload and
report its result to the issue. ADP provides the existing run, identity, credential
delivery and authorized limits. A separate UI workflow is not required.

## Start with the issue

Use the issue and existing workspace context to determine the model or program,
acceptable GPUs, node count, target EKS cluster, runtime, cost ceiling and whether
the result should remain running. Ask only for material missing inputs. Honor
authorization already recorded for this run; do not ask for the same permission
at every step. Exceeding its target, duration or spending envelope needs a new
decision. An issue tag alone does not grant cloud credentials or unlimited spend.

For workspace discovery use the maintained `adp superplane` commands described in
the sibling `superplane` skill. Do not use the old standalone `superplane` CLI or
bootstrap a new SkyPilot server on the worker. Use the installed runtime and
existing scoped connection. Missing tools or credentials are installation gaps;
never put keys, activation codes or WireGuard private keys in issue text or task
YAML. Source-only work does not authorize live commands.

## Let SkyPilot select machines

For a model request, record the model parameter count, weight precision, KV
cache per 1024 context tokens per concurrent request, context length, expected
concurrency, runtime overhead and each acceptable GPU's usable memory. The
bundled `references/model-workload.json` is a **synthetic, fixed example**, not
a measured model profile: 70 billion parameters at 16-bit precision require
140 GB for weights; 4096 tokens at two concurrent requests and 1 GB of KV
cache per 1024 tokens per request add 8 GB; 10 GB of runtime overhead yields
158 GB minimum GPU memory. With an assumed 80 GB usable per H100 or A100-80GB,
the minimum is two GPUs of either type. These are conservative inputs to
planning, not a capacity, throughput or price guarantee. Verify real workload
memory and supported tensor parallelism before approving execution.

When the user selects AWS Spot and allowed regions, repeat AWS and each allowed
region for **every** acceptable GPU alternative. Never replace an unavailable
Spot choice with on-demand or another provider. For the synthetic example:

```sh
python /app/skills/skypilot/scripts/capacity_task.py \
  --name issue-123-capacity --model-requirements /app/skills/skypilot/references/model-workload.json \
  --gpu H100:2 --gpu A100-80GB:2 --nodes 1 --disk-gb 100 --hold-seconds 900 \
  --cloud aws --region us-east-1 --region us-west-2 --spot > capacity.json
```

The builder rejects GPU alternatives below the calculated minimum. Use
model-specific validated assumptions rather than silently treating this example
as sizing for another model. Keep the source assumptions with the plan so the
execution owner can audit how the count was derived.

When the issue specifies a workspace EKS target, spending limit, deadline and
retain-or-cleanup preference, write a separate planning handoff; these limits are
**not** SkyPilot task YAML fields. Add to the command above before redirecting
stdout: `--handoff-output handoff.json --workspace example-workspace
--target example-cluster --eks-region us-east-1 --budget-usd 20.00
--deadline-utc 2030-01-01T00:00:00Z --retention cleanup` (replace all example
values with the actual authorized operation's inputs). The task remains on
stdout; `handoff.json` records those exact preferences, model assumptions,
estimated sizing and a `planned-not-submitted` status. Do not submit that file
as a SkyPilot task. The owner of #10281 must validate it against the current
authorization and select an installed execution profile before dispatch.
If an execution environment is expected, add `--require-runtime` to refuse
missing SkyPilot or ADP CLI binaries before writing the handoff. Omit that flag
for source-only/offline planning; a successful plan without this check never
claims the execution adapter, its credentials or required operation routes are
available. An installed binary alone does not prove readiness or authorization.

For each offered region, the handoff identifies the **required** placement
path relative to the workload EKS cluster: same-region EC2 joins natively;
cross-region EC2 needs the selected hybrid join path. This is a planning
requirement, not evidence that a hybrid path is installed or an instruction to
activate it from this skill. The execution adapter owns activation secrecy,
exact-node checks and cleanup; never embed activation codes or provider secrets
in the task or handoff.

For a registered, installed AWS Spot serving profile, carry the generated
`handoff.json` into `adp superplane deploy preview` with `--handoff-file` and an
explicit registered workspace UUID. Inside a protected issue worker, the CLI
uses the installed signing proxy and derives the run ID from that worker;
`--product-run-id`, if supplied, must match. It never falls back to a saved human
session. First use binds the real invocation to the registered Product/project
after current owner, workspace, Product, consent and source checks; an existing
conflicting binding is refused. Review the returned
deployment plan and obtain its separate human approval before calling
`adp superplane deploy create` with the same handoff file, Product run,
operation UUID, profile and model inputs, plus the exact approval ID and plan
revision. The CLI accepts only a bounded regular handoff file and does not
print its contents in a create dry run. If the file changes, re-review rather
than retrying with new data under an old approval. These commands do not grant
the worker or provider an installed hybrid join path; keep any remote-region
request pending when that path is unavailable.

Express accelerators and resource constraints. Leave the instance type, cloud and
region unspecified unless the user or workspace policy restricts them. Do not
rank a manually scraped GPU catalogue or write a replacement allocator.

SkyPilot's `any_of` expresses acceptable alternatives; `ordered` expresses an
explicit preference. A multi-node SkyPilot launch chooses a placement for that
cluster: it does **not** mean one node on every alternative provider. A request
for AWS **and** Nebius capacity needs separate named allocations to the same EKS
cluster. Never silently satisfy it with two AWS nodes.

The bundled task builder writes an ordinary SkyPilot capacity task without cloud
calls. Use it when preparing machine requests from an issue:

```sh
python /app/skills/skypilot/scripts/capacity_task.py \
  --name issue-123-capacity --gpu H100:1 --gpu A100-80GB:1 \
  --nodes 1 --disk-gb 100 --hold-seconds 900 > capacity.json
```

This requests either GPU and leaves cloud/region/machine choice to SkyPilot.
`--cloud aws --cloud nebius` restricts eligible providers without ranking them.
`--region` requires exactly one selected cloud; multiple allowed regions require
AWS Spot. `--cpus` and `--memory-gb` express
minimums. The hold command gives the separate join/workload steps a finite window;
it is not a bill cap, cleanup confirmation or a workload completion signal.

The output is JSON, which SkyPilot accepts as YAML. On an authorized runtime with
its configured SkyPilot connection, review it using the installed version's
`sky launch --dryrun -c issue-123-capacity capacity.json`. A dry run's choice and
price are estimates; launch may encounter different availability. Execution must
stay within the approved provider/resource/runtime/cost constraints even during
SkyPilot fallback. Do not turn a review into an unbounded retry loop.

## Join, run and observe

Read [the placement handoff](references/eks-hybrid.md) for EKS-targeted requests.
The executor selects native EKS joining for same-region EC2 or the authorized
hybrid path for cross-region EC2; Kubernetes schedules the workload. SkyServe and a command run
directly on the VM do not prove that a requested EKS workload ran.

Keep the SkyPilot cluster/request identity, original EKS node/Pod IDs and issue/run
association. Repeated issue delivery should observe the existing allocation
before proposing a new one. After a lost launch reply, inspect the original
request; do not start a replacement simply because its reply was missing.

Report actual placement and workload output, not just Ready nodes. For mixed
providers, show a successful GPU workload on each. For serving, make a real
authenticated inference request. Preserve a service the issue asked to retain;
when cleanup is requested, verify owned resources rather than reporting success
from `sky down` submission alone. Distinguish estimates from provider bills.

## Current installation boundary

The maintained controller's launch path still accepts AWS-native EKS profiles
only. This skill and its builder restore agent-side resource planning; they do
not enable Nebius credentials, WireGuard execution or unrestricted launch access.
Use only the capabilities actually installed for the run. If the hybrid path is
unavailable, retain the prepared task and report that exact gap; do not downgrade
the user's request to AWS-only or bypass the controller's authorization boundary.
