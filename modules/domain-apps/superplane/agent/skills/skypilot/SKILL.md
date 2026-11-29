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

In a hosted ADP worker, this skill is installed at
`/app/skills/skypilot/SKILL.md`; use its sibling `scripts/` and `references/`.
A staged repository copy may also exist under `.claude/skills/skypilot/`.
If that copy is absent, use the installed path above.

The user describes a workload in a GitHub issue and tags an ADP agent. Turn that
intent into GPU requirements, use SkyPilot for machine selection and provisioning,
connect the machines to the workspace EKS cluster, then submit the workload and
report its result to the issue. ADP provides the existing run, identity, credential
delivery and authorized limits. A separate UI workflow is not required.

## When execution inputs are already prepared

If the issue or run supplies a registered workspace, installed profile, operation
UUID, handoff file and workload settings, use those inputs directly with the
hosted [preview/create flow](#execute-from-the-original-github-agent). Verify the
workspace readiness and that the inputs match the requested workload and existing
authorization, including the [node image choice](#research-the-node-image-for-the-workload).
Reuse current image research when it covers the same workload and hardware;
do not silently replace an image already bound to an approved plan.
For batch, use the supplied batch-options file; for serving, use
the supplied model settings. Preserve the operation UUID and inputs through
preview and create, and reuse only an owner approval for that exact plan.

A serving profile with `request_configurable: true` installs a reusable runtime
and a capacity ceiling. Its returned `model_options` are defaults, not a list of
permitted models. Supply the user's model, replica count, GPU count, tensor
parallelism and context length through the normal preview arguments. Size the
handoff's node count for that request, up to `max_node_count`; the preview binds
the concrete model, argv, selected nodes and cost before execution. Do not ask
an operator to install another profile merely because the model or replica count
changed. GPU fit and actual model/runtime compatibility still require validation.

For independent serving replicas across available providers or markets, use the
[shared capacity request](references/flexible-serving.md).
Choose suitable installed provider/market profiles and create independent child
allocations under one approved total cost and deadline. Keep successful children
while filling the remaining count. They serve one model through one private
endpoint; do not make the user choose a fixed placement before discovery.

Use the installed CLI and sibling helpers. A repository checkout, local `sky`
binary or newly generated sizing plan is not a prerequisite for this hosted API
path. Inspect source only when an actual missing capability or failure requires
it. If required inputs are missing or conflict with the request, resolve that
specific gap before execution. If a deployment already exists, observe its
original execution rather than creating another one.

## Start with the issue

The issue is a requirements request, not an execution runbook. Accept a short
description such as "Serve this model for 50 concurrent users on AWS Spot in
Europe; choose the capacity and show me the plan." The user supplies desired
outcomes and constraints; you own sizing, generated task files, supported
execution parameters and progress reporting. Do not require the developer-story
template for a workload request. Use the operator persona's GitHub workload
conversation: acknowledge, inspect, post a concrete plan before provisioning,
execute within the recorded approval, publish stage updates, validate and report
retention or cleanup. Keep technical receipts private.

Use the issue and existing workspace context to determine the model or program,
acceptable GPUs, node count, target EKS cluster, runtime, cost ceiling and whether
the result should remain running. Ask only for material missing inputs. Honor
authorization already recorded for this run; do not ask for the same permission
at every step. Exceeding its target, duration or spending envelope needs a new
decision. An issue tag alone does not grant cloud credentials or unlimited spend.

For a finite run with cleanup, reserve at least 15 minutes of the already
authorized runtime for shutdown, resource-absence checks and final bookkeeping.
Confirm before launch that provisioning and the workload fit before that reserve.
Start cleanup when the reserve begins, even if the workload has not completed.
The reserve does not extend the approved deadline or spending limit; if the
authorized window cannot cover it, resolve that constraint before launching.

Keep the original issue agent alive while approval, provisioning, node joining,
the workload or cleanup is pending. This worker ends when you return a final
answer; scheduled wakeups and detached tasks cannot continue it. Use foreground
Bash calls with explicit timeouts. For manual status polling, use short batches
(at most 60 seconds per call), then inspect the response and continue the same
deployment. The packaged network setup runner can instead sequence and poll in
one foreground call, bounded by its explicit timeout and the worker's tool limit,
while writing heartbeat/progress events. If the tool limit interrupts it, resume
the same command and deployment; do not manually recreate its network steps.
Do not use `run_in_background`, `&`, `nohup`, `ScheduleWakeup`,
`CronCreate` or `Monitor` to wait. Publish progress between batches. A pending
status is not completion: continue to the next approved step when ready, start
cleanup at the reserved time, and end only after the required final observation
or a concrete authorization/deadline failure. Never resubmit launch to poll it.
Answer live status requests briefly, then continue the original task and its
cleanup obligations unless the user explicitly stops or changes that task.

For workspace discovery use the maintained `adp superplane` commands described in
the sibling `superplane` skill. Do not use the old standalone `superplane` CLI or
bootstrap a new SkyPilot server on the worker. Use the installed runtime and
existing scoped connection. Missing tools required by the selected execution
path, or missing credentials, are installation gaps;
never put keys, activation codes or WireGuard private keys in issue text or task
YAML. Source-only work does not authorize live commands.

## Research the node image for the workload

Before proposing capacity, research and recommend a suitable host image for the
actual workload: inference, training or another batch program. Consider the
runtime's driver/CUDA requirements, CPU architecture, GPU type and topology,
cluster-join OS support and storage needs. Check NVSwitch/Fabric Manager for
hardware that needs it, and EFA/NCCL compatibility for distributed workloads
that use them. Separate the host AMI from the workload's container image: a
container already carrying PyTorch does not need host PyTorch just to run it.

Use current provider image catalogs and official release notes. For AWS, follow
[AMI discovery and selection](references/aws-hybrid-issue-execution.md#research-and-select-an-ami).
Include the image family/release, why it fits, sources and uncertainty in the
normal capacity proposal, then select it through supported execution inputs.
Keep compatible regions and machines eligible; do not hardcode one AMI, OS or
framework for all workloads or add a separate approval round for image research.

After launch, verify the actual provider image and GPU runtime before downloading
large model artifacts or starting the full job. Run a small real CUDA operation
on the allocated GPUs; enumeration alone does not prove CUDA readiness. Diagnose
and correct a mismatch or failure through the original operation before proceeding.

## Let SkyPilot select machines

Before proposing AWS capacity or asking for its approval, run the read-only
`scripts/aws_capacity_check.py` through the registered AWS connection. Supply
candidate instance types and counts from discovery, the actual account, purchase
market and any allowed regions. Omit regions to inspect all enabled regions.
This applies to inference, training and batch workloads alike. For example:

```sh
adp-cred assume --service aws --label "$CONNECTION_LABEL" --exec \
  python /app/skills/skypilot/scripts/aws_capacity_check.py \
  --account-id "$ACCOUNT_ID" --market spot --instance p5.48xlarge:1
```

Check independent children separately; pass multiple `--instance` arguments when
checking their combined demand in one region. The JSON reports regional vCPU
limits, existing instances/open Spot requests, requested vCPUs and any shortfall.
Prefer placements with observed headroom. Missing permissions or unsupported
families are `unknown`, never zero usage or a reason to retry blindly. Report the
specific gap without introducing a new approval step or changing quotas. A
positive report is advisory: Spot availability, concurrent requests and unfilled
fleet targets can still prevent a launch. SkyPilot keeps placement ownership.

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
Spot choice with on-demand or another provider unless the user authorizes it.
When both Spot and On-Demand are authorized, settle the original attempt, then
create a separate preview and approval for the other purchase mode using its
matching installed native profile. Never change the mode of an existing approval.

For registered AWS hybrid execution, use the
[AWS execution path](references/aws-hybrid-issue-execution.md). For unrestricted
AWS requests, prefer the installed `native-aws-v1` profile and omit region,
AMI and networking overrides that this path does not accept; SkyPilot chooses
placement. This does not waive image research: verify its image-selection
capability against the recommendation as described in the AWS reference.
Use regional profiles
for a user-imposed hard regional restriction or as an explicitly approved
shared-parent alternative when native placement is unavailable. A catalog entry
does not override an actual admission refusal. The
multi-region YAML below illustrates explicitly restricted capacity planning;
it does not override installed profile constraints or transfer an earlier
plan's approval. Any new attempt follows settlement of the original attempt.
Use `--cloud aws --spot` for Spot; omit `--spot` for On-Demand. Native
On-Demand needs an explicitly installed On-Demand profile and leaves region,
instance type and AMI selection to SkyPilot. Regional profiles remain Spot-only.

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
`model-workload.json` is a 70B, 16-bit example with two accelerator alternatives,
not a default for other models. Write the actual workload's assumptions to a new
file, with `gpu_memory_gb` keys matching the requested `--gpu` names exactly.
Each `TYPE:COUNT` is GPUs **per node**: `--gpu H100:1 --nodes 2` means two nodes
with one GPU each; `--gpu H100:2 --nodes 2` means four GPUs in total.
For the parent `adp superplane capacity preview`, use the request JSON described
in [flexible serving](references/flexible-serving.md); this task/handoff builder
is only needed when constructing an individual deployment or child handoff.

When the issue specifies a workspace EKS target, spending limit, deadline and
retain-or-cleanup preference, write a separate planning handoff; these limits are
**not** SkyPilot task YAML fields. Add to the command above before redirecting
stdout: `--handoff-output handoff.json --workspace example-workspace
--target example-cluster --eks-region us-east-1 --budget-usd 20.00
--deadline-utc 2030-01-01T00:00:00Z --retention cleanup` (replace all example
values with the actual authorized operation's inputs). The task remains on
stdout; `handoff.json` records those exact preferences, model assumptions,
estimated sizing and a `planned-not-submitted` status. Do not submit that file
as a SkyPilot task. The preview API validates it against the current
authorization and the explicit installed execution profile.
For hosted `--execution-mode issue-agent`, render the task and handoff **without
`--require-runtime`**, including when they will be executed. The helper uses only
Python's standard library; the Superplane API submits to the installed SkyPilot
service, so this worker does not need a local `sky` binary. Check the workspace's
readiness and selected execution profile through the maintained ADP commands,
then use the authenticated preview and execution responses to verify that path.
Rendering a handoff alone does not prove remote readiness or authorization.

Use `--require-runtime` only to check an intentionally configured local CLI
environment. It checks whether `sky` and `adp` binaries exist before writing the
handoff; it does not check the remote service, credentials or operation routes.
Omit it for offline planning as well. An installed binary alone does not prove
readiness or authorization.

For each offered region, the handoff identifies the **required** placement
path relative to the workload EKS cluster: same-region EC2 joins natively;
cross-region EC2 needs the selected hybrid join path. This is a planning
requirement, not evidence that a hybrid path is installed or an instruction to
activate it from this skill. The execution adapter owns activation secrecy,
exact-node checks and cleanup; never embed activation codes or provider secrets
in the task or handoff.

For an installed AWS execution profile, carry the generated `handoff.json` into the
preview/create flow below. Keep any remote-region request pending when its
hybrid join path is unavailable.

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

The output is JSON, which SkyPilot accepts as YAML. In an authorized direct
SkyPilot CLI environment with its configured connection, review it with
`sky launch --dryrun -c issue-123-capacity capacity.json` using the installed
version. A dry run's choice and
price are estimates; launch may encounter different availability. Execution must
stay within the approved provider/resource/runtime/cost constraints even during
SkyPilot fallback. Do not turn a review into an unbounded retry loop.
For hosted issue-agent execution, use the API preview below instead of this
local CLI dry run.

## Execute from the original GitHub agent

Use `adp superplane deploy preview` and `create` with
`--execution-mode issue-agent`, the explicit registered workspace UUID,
`--profile-id`, `--operation-id` and `--handoff-file`. Serving is the default;
supply its actual model inputs. For a batch program, use `--workload-kind batch`
and `--batch-options-file` without `--model`. Keep one operation UUID
and identical inputs from preview through create. Inside the protected issue
worker, the CLI derives the Product run from that worker and uses its signing
proxy; it does not use a saved human login. An explicitly supplied
`--product-run-id` must match that run.

Post the preview and exact approval request as a progress comment to the owner.
Keep the original worker alive while awaiting the decision using the bounded
foreground polling described above; posting a preview is not a final answer.
Reuse an approval
already granted for this exact plan; the agent cannot approve it for the owner.
Once approved, call `create` with the returned `--plan-revision`, `--approval-id`
and `--yes`. Keep the returned deployment UUID with the issue and original run.
For batch, create returns `job_id`; use it as the deployment UUID in execution
commands. Creation records the approved request; the same GitHub agent then sequences
launch, workload validation and cleanup. It does not start a second paid worker.

### Small CUDA batch check

Use this only when a CUDA GPU check matches the authorized request. Fill the
variables from the registered workspace and issue's limits. This single T4
request checks CUDA execution; it does not size or serve a language model.

```sh
python /app/skills/skypilot/scripts/capacity_task.py \
  --workload-kind batch --name "$CAPACITY_NAME" --gpu T4:1 --nodes 1 \
  --disk-gb 80 --cpus 4 --memory-gb 16 --hold-seconds 600 \
  --cloud aws --region "$EKS_REGION" --spot \
  --handoff-output handoff.json --workspace "$WORKSPACE_ID" \
  --target "$EKS_CLUSTER" --eks-region "$EKS_REGION" \
  --budget-usd "$BUDGET_USD" --deadline-utc "$DEADLINE_UTC" \
  --retention cleanup > capacity.json
cat > batch-options.json <<'JSON'
{
  "image": "nvcr.io/nvidia/k8s/cuda-sample@sha256:9855f4c8500addf185360474184b9efdaf4384284779aa9173dcd70164a4ae6f",
  "command": ["/cuda-samples/sample"],
  "args": [],
  "gpu_count": 1,
  "cpu": "1000m",
  "memory": "1Gi"
}
JSON
adp superplane deploy preview --workspace "$WORKSPACE_ID" \
  --operation-id "$OPERATION_ID" --profile-id "$PROFILE_ID" --name "$CAPACITY_NAME" \
  --workload-kind batch --batch-options-file batch-options.json \
  --handoff-file handoff.json --execution-mode issue-agent --json
```

Batch handoffs contain `status`, `task` and `operation`; do not invent model
assumptions or sizing for a CUDA program. After the owner approves the returned
exact plan, run the same command with `create` instead of `preview`, adding
`--approval-id "$APPROVAL_ID" --plan-revision "$PLAN_REVISION" --yes`.

### Before launch: verify the registered connection

Read the admitted execution's `management_namespace` flag before choosing
Kubernetes credentials. For management namespaces, export the short-lived
namespace kubeconfig using [node preparation](references/node-preparation.md).
Use it for workload apply, status, logs/exec and cleanup; the execution API owns
Node labels, serving CSR approval and Node deletion. Do not run the dedicated
cluster's `prepare_nodes.py` commands or request cluster-wide Node credentials.
The Product AWS connection still supplies provider credentials.

For dedicated registered clusters, discover the existing connection with
`adp-cred list` and use `adp-cred assume
--service aws --label "$CONNECTION_LABEL" --exec aws sts get-caller-identity`.
Match the actual account and role to the registered target before paying for
capacity. Use that brokered connection for target AWS and Kubernetes calls, with
a private kubeconfig; never use the management node role as a substitute. A
denial from that role does not establish that the brokered path is unavailable.

For hybrid nodes, follow [registered access and node preparation](references/node-preparation.md)
before launch and during finalization. Read the execution reference for **every
selected provider**: [AWS](references/aws-hybrid-issue-execution.md) or
[Nebius](references/nebius-issue-execution.md). A multi-provider serving request
still needs each provider's join and cleanup sequence.

### Launch and verify

Use the existing execution command for the approved allocation:

```sh
adp superplane deploy execution --workspace "$WORKSPACE_ID" --id "$DEPLOYMENT_ID" \
  --action launch --yes --json
adp superplane deploy execution --workspace "$WORKSPACE_ID" --id "$DEPLOYMENT_ID" --json
```

The first command asks the API to submit the approved task to the installed
SkyPilot service. The API retains the service credential and records the SkyPilot
request ID. The second reads that original request's progress. Poll it while the
run is authorized; after an uncertain reply, read the same deployment rather than
creating another operation. A successful launch request means the SkyPilot job
was submitted, not that the EKS workload finished. For each hybrid action,
require `observed: true` before its dependent action; native `SUCCEEDED` alone
is insufficient. Start finalization before waiting for a node receipt, then
prepare the original returned nodes so the GPU plugin and serving TLS can work.
Never resubmit an action merely to poll it.

For management namespace hybrid executions, submit the approved launch once,
then use the packaged setup runner instead of selecting each networking action:

```sh
python /app/skills/skypilot/scripts/setup_network.py \
  --workspace "$WORKSPACE_ID" --deployment "$DEPLOYMENT_ID" \
  --progress-file /tmp/network-setup.jsonl --timeout-seconds 1800
```

Run it in the original issue's foreground tool context with sufficient tool time.
It uses the existing CLI identity and execution API, follows the admitted node
sequence and polls until **every** finalization is observed. It does not launch
new capacity, change approval/deadline limits, deploy workloads or perform cleanup.
Read its JSON progress stream for per-node phases, original request IDs, elapsed
and unchanged time, waiting reasons and exact API failures. `heartbeat` means a
call is still waiting; `stalled: true` reports unchanged observations, not failure.
After interruption, rerun the same command/deployment to resume from server state.
Exit zero plus `event: ready` is the handoff to workload deployment. A nonzero
exit leaves capacity owned by the original operation; inspect the reported step
and resume or follow its existing cleanup path. Do not infer success from a GPU
count, provider `SUCCEEDED`, or the presence of workload manifests. Detailed
`setup_progress` requires the API version that exposes hybrid setup milestones;
on older APIs the runner reports request-level progress and the same finalization gate.

Advance independent admitted children in interleaved bounded polling batches.
While one child waits on setup or image loading, progress another child's next
ready action. Preserve each node's action order and recorded identities; do not
leave acquired VMs idle behind one child's entire workflow. Start independent
serving replicas as soon as their original nodes are usable, using the shared
workload path for a capacity group. Coupled distributed jobs still require all
their requested ranks to be ready.

While workloads download models, initialize or run benchmarks, continue reading
**every original child execution** at least once per minute. Kubernetes Pod polls
alone do not renew execution leases. The grouped-serving status helper refreshes
all supplied `--execution-file` children on each status call, including children
whose Pods are not Ready. Use real UTC time for deadlines; never estimate the clock
by adding intended sleep durations. On setup failure, inspect its specific stage
and error, repair the original node where supported and retry within the existing
runtime and budget. If repair fails, tear down the original allocation and verify
absence before requesting a replacement; do not leave it running while starting over.

For a native EKS profile, the approved task already contains its join setup.
Observe its result (hybrid profiles use the provider sequence above):

1. Find EC2 instances by the original `superplane-capacity` tag. Verify their
   actual region, approved purchase lifecycle, image, network and count against the plan.
2. Find target EKS nodes by `superplane.ai/capacity`. Match each node's provider ID
   to those exact instance IDs, wait for Ready and verify `nvidia.com/gpu` and the
   installed NVIDIA device plugin. Another healthy cluster node is not proof.
3. Use the approved workload manifest returned by the execution API, in the
   registered namespace and constrained to this allocation. Do not rebuild it
   from guessed model options or scheduling labels. Retain returned object UIDs and capture actual workload logs and
   result. For a CUDA check, require exit zero and `Test PASSED`; for serving,
   make the requested inference call using the
   [installed serving authentication and measurement contract](references/serving-inference.md).
   CUDA success is not model-inference proof.

When the plan requires cleanup, remove only the workload objects this operation
created, using their original UIDs, and request teardown even after a failed
workload check:

```sh
adp superplane deploy execution --workspace "$WORKSPACE_ID" --id "$DEPLOYMENT_ID" \
  --action down --yes --json
adp superplane deploy execution --workspace "$WORKSPACE_ID" --id "$DEPLOYMENT_ID" --json
```

Keep this original issue agent running through cleanup. A SkyPilot teardown
request can report `SUCCEEDED` while EC2 is still `shutting-down`; that is an
intermediate state. Before requesting teardown, retain the exact instance,
attached volume/interface IDs, workload UIDs and node UIDs so disappearance from
a tag listing does not lose the identities that must be checked.

Poll the same deployment's execution command without `--action` every 30 seconds,
serially, while this run remains authorized. After a transient timeout or 503,
save the error and read the same deployment again; do not create another
operation or resubmit launch/down to obtain status. Do not stop after a short
fixed number of polls or solely because the SkyPilot request finished.

Positively verify the original EC2 instances are terminated and owned
volumes/interfaces are absent. Delete only the original Kubernetes node UIDs
after termination; an already-absent original node needs no replacement or
deletion. Preserve pre-existing DaemonSets, namespaces and shared networking.
Then continue the same execution GET until it returns a settled operation state.
Successful execution settles `succeeded`; a cleaned failed attempt can settle
`failed`. Require `cleanup_confirmed: true`, and record `budget_released`
separately; a failed state alone does not prove cleanup. This authenticated
observation records provider absence and
settles the operation; external resource checks alone do not perform that step.
Save that terminal response with the workload and cleanup evidence before ending
the agent or posting the final result. Keep the original issue identity alive for
this path. If it has already ended, use the existing authenticated owner
cancellation path for that original operation; it still requires verified cleanup.

If authority expires, an explicit refusal requires intervention, or the approved
deadline is reached, preserve the original IDs and latest status and report the
remaining gap. Do not claim settlement when `operation_state` is still `running`,
and distinguish independently verified physical cleanup from pending bookkeeping.
For retained serving requests, preserve the service according to the approved
plan. Keep the whole sequence within its runtime and spending limits.

## Join, run and observe

Read [the placement handoff](references/eks-hybrid.md) for EKS-targeted requests.
The bundled [hybrid node scripts](references/hybrid-node-scripts.md) reuse the
upstream nodeadm/NVIDIA and WireGuard/DNAT steps for one approved existing
allocation. Keep the original agent as sequencer, select the exact existing
gateway and use private stdin for activation material. These scripts do not add
Nebius support to an AWS-only execution profile or prove a live hybrid deployment.
Existing regional profiles select native EKS joining for same-region EC2 or the
authorized hybrid path for cross-region EC2. The `native-aws-v1` placement profile
uses its installed hybrid path in whichever region SkyPilot selects, including
the EKS region. Kubernetes schedules the workload. SkyServe and a command run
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

The direct issue-agent path supports installed AWS-native EKS, AWS hybrid and
Nebius hybrid profiles. AWS hybrid includes native SkyPilot placement when the
`native-aws-v1` profile and matching runtime capability are installed.
Nebius/WireGuard requires its installed hybrid profile and current
personal-credential consent; selecting direct execution does not install
credentials or networking. Use only the capabilities
actually installed for the run. If a requested hybrid path is unavailable,
retain the prepared task and report that exact gap rather than changing the
user's provider or target.
