# Superplane: workspace deployment and agent-driven training

Date: 2026-10-15

Status: Proposed architecture from the workspace and training discussion.

Users describe work through GitHub issues, ADP UI or ADP CLI. ADP agents turn
those requests into workspace and training plans. Workspace setup has four
stages: a multi-cloud account factory and environment baseline, private networking
across the selected regions, cluster provisioning, and bootstrap. Superplane
then provisions training capacity, submits training to the selected workspace
cluster, and reports progress and results through ADP. Users do not need Argo CD,
Kubeflow or MLflow dashboards.

This document describes the intended integration, including the work required
to deliver it. It does not claim that the complete flow is implemented or has
passed live acceptance. Existing Superplane identity, approval, budget and
resource-ownership contracts remain the foundation. Those contracts belong to
the [Superplane module](../../../modules/domain-apps/superplane/); this proposal
adds account-factory, networking, Argo and training integrations.

This is public, environment-neutral documentation. Example names are fictional.
Use placeholders for deployment inputs; never include actual cloud account,
subscription, project or tenant identifiers, cluster names, resource IDs,
endpoints, credentials or private operational records in this document or its
examples.

## 1. Architecture choices

| Area | Proposed choice |
| --- | --- |
| User experience | GitHub issues, ADP UI and ADP CLI all use the same Superplane APIs and workspace permissions. |
| Agents | Superplane agents run through the existing ADP agent infrastructure in the management cluster. |
| Account factory | Create or onboard an AWS account, Azure subscription, GCP project or neocloud environment through provider adapters, and establish a selected, versioned baseline. |
| Private networking | Use provider-specific private networks, service access and regional/cross-cloud transport. The AWS profile uses regional VPC Lattice with Transit Gateway peering or Cloud WAN between regions. |
| Cluster provisioning | Use reviewed Terraform/provider adapters for EKS, AKS, GKE or a compatible neocloud Kubernetes cluster, including initial nodes, identity and associated infrastructure. |
| Workspace bootstrap | Establish cluster access, register the Argo target, install selected applications and verify readiness through durable, resumable stages. |
| Kubernetes application deployment | Keep Argo central: AWS-managed Argo for EKS targets; a centrally operated standard Argo CD backend for other Kubernetes targets. Assign each target and Application one backend. |
| Deployment source | Publish versioned Helm charts or OCI manifest bundles to an approved registry, initially ECR; applications reference an approved, immutable release. |
| Machine provisioning | Keep the SkyPilot API service in the management cluster. It selects, provisions, observes and terminates eligible machines through provider APIs. |
| Node registration | An ADP bootstrap adapter connects each provisioned machine to its assigned workspace cluster and verifies node and GPU readiness. |
| Training execution | Install standalone Kubeflow Trainer v2, its JobSet dependency and Kueue on workspace clusters. |
| Individual training runs | Superplane submits a uniquely identified `TrainJob` through the workspace Kubernetes API. |
| Experiment tracking | Add MLflow for metrics, experiment comparison and model artifacts. Its placement is a separate decision. |
| Status | Superplane combines infrastructure, SkyPilot, Kubernetes, Argo and optional MLflow observations into one ADP view. |
| Later infrastructure option | Evaluate managed kro plus ACK separately; they are not prerequisites for the first Argo and training integration. |

AWS is the first concrete implementation described here. The account factory and
workspace lifecycle also target Azure, GCP and neocloud-hosted workspaces; their
adapters require implementation and acceptance. The management plane can remain
in its existing cluster while workspace infrastructure runs in another cloud.

One deployment profile includes SkyPilot-provisioned neocloud GPU machines
joining their assigned workspace EKS cluster. Another places the whole workspace
cluster on the selected neocloud. Both fit the same lifecycle, with networking,
identity, capacity and cleanup specific to the provider.

## 2. Component placement

For EKS targets, AWS runs the managed Argo CD service in its control plane. The
capability is associated with the management cluster, where its `Application`,
`ApplicationSet` and `AppProject` objects are stored.

For AKS, GKE and neocloud Kubernetes targets, the proposed backend is standard
Argo CD operated centrally by ADP, with private connectivity and scoped target
credentials. AWS's managed capability registers EKS targets by ARN; the standard
backend uses the target Kubernetes API and its configured authentication. ADP
records which backend owns each target and Application and isolates controller
scope so both backends cannot reconcile the same resources. This preserves a
central management model without requiring Argo in every workspace.

```mermaid
flowchart TB
    User["GitHub issue / ADP UI / ADP CLI"] --> API
    User --> Agent

    subgraph Management["ADP management cluster"]
        Agent["ADP Superplane agent"] --> API["Superplane API and operation services"]
        API --> State["Durable runs, approvals and observations"]
        API --> Sky["Central SkyPilot API"]
        API --> Join["Node bootstrap adapter"]
        API --> Config["Argo Application resources"]
        Observer["Superplane status reconciler"] --> State
    end

    Argo["Selected central Argo backend"] -->|"reads desired configuration"| Config
    Registry["Versioned OCI packages; initially ECR"] --> Argo

    Sky -->|"provider API: provision machine"| Machine["Neocloud GPU machine"]
    Join -->|"configure networking, identity and cluster join"| Machine

    subgraph Workspace["Workspace cluster"]
        KAPI["Workspace Kubernetes API"]
        Platform["GPU components, Trainer, JobSet and Kueue"]
        Job["TrainJob and worker pods"]
        GPU["Joined GPU nodes"]
        KAPI --> Platform
        KAPI --> Job
        Platform --> Job
        Job -->|"scheduled onto"| GPU
    end

    Machine -->|"registers as node"| KAPI
    API -->|"submit and cancel training runs"| KAPI
    Argo -->|"deploy and reconcile platform applications"| KAPI
    Config -->|"application status"| Observer
    KAPI -->|"run status, node readiness and events"| Observer
    Job -->|"metrics and artifacts"| Tracking["Optional MLflow and artifact storage"]
    Tracking --> Observer
    State --> API
    API -->|"progress and results"| User
```

| Component | Placement and responsibility |
| --- | --- |
| Superplane API, agent tools and status reconciler | Management cluster; authorize requests, coordinate operations and expose workspace/run views. |
| ADP reasoning agents | Management cluster; interpret issues, prepare specifications, use authorized tools and explain outcomes. |
| Account factory adapters | Coordinated by Superplane; create or onboard provider environments using scoped organization/billing authority and observe baseline completion. |
| Infrastructure worker | Management execution path; obtain approved provider credentials and apply reviewed Terraform or provider operations for networking and clusters. |
| Workspace bootstrap services | Management execution path; establish access, install the selected platform profile and persist readiness observations. |
| SkyPilot API | Management cluster; retain machine and provider-request identity centrally. A workspace does not need another SkyPilot API server. |
| Managed Argo CD | AWS control plane, associated with the management cluster; deploy to registered workspace EKS targets. |
| Standard Argo CD backend | Central ADP management infrastructure; deploy to AKS, GKE and neocloud Kubernetes targets using isolated controller scope and scoped credentials. |
| Trainer, JobSet and Kueue controllers | Workspace cluster, normally on CPU nodes; coordinate training and admission. |
| GPU and networking components | Workspace cluster and relevant nodes, according to their installation requirements. |
| Training pods | Workspace GPU nodes; temporary workloads for an individual run. |
| Host bootstrap tooling | Provisioned machines; prepare the host and join the selected cluster. |
| MLflow | Optional shared service with explicit tenant isolation, or a workspace-local service. This choice remains open. |
| Datasets, checkpoints and model artifacts | Durable storage selected for the workspace and compute location; independent of agent and training-pod lifetimes. |

If multiple workspaces share a cluster, install compatible cluster-wide operators
once. Give each workspace its own execution namespace, queue, permissions and
resource allocation. Cluster-wide CRDs and controllers have cluster ownership;
one workspace must not remove them while other workspaces depend on them.

## 3. Workspace installation flow

### Management setup

1. Establish the existing ADP management infrastructure and Superplane services.
2. Configure provider adapters, approved environment baselines and networking
   profiles. Connect each enabled factory to its authorized organization,
   subscription/billing hierarchy or provider tenant.
3. Configure administrative identities. The AWS-managed Argo profile also
   requires AWS Identity Center.
4. Configure the selected central Argo backends and their deployment authority:
   the managed capability for EKS, and standard Argo CD for other cluster types.
5. Publish maintained workspace application packages to the selected OCI registry
   and grant each deployment backend scoped pull access.
6. Install Superplane's application-status watcher and workspace-to-Application
   mappings, and configure the central SkyPilot service.

The AWS capability and its configuration can be created through AWS APIs/CLI.
Applications, projects and target registrations can be managed through Kubernetes
APIs. Normal automation does not require a user to sign in to the Argo UI or
obtain an Argo UI token. Each backend's identity, connectivity and registry
configuration must be verified during installation.

### Four-stage workspace provisioning

The user selects AWS, Azure, GCP or a supported neocloud and can bring an existing
environment or request a new one through its factory adapter. Superplane resolves
that choice, the required baseline, allowed regions, networking, cluster type
and application profile through its existing plan and approval flow. Users select
requirements and approved profiles; mandatory organization controls continue to
apply. Provider selection does not change the ADP submission or status contract.

```mermaid
flowchart TB
    Request["Approved plan: provider and workspace requirements"] --> Account["1. Create or onboard provider environment; establish baseline"]
    Account --> Network["2. Provider-specific private networking"]
    Network --> Cluster["3. Provision EKS, AKS, GKE or neocloud Kubernetes"]
    Cluster --> Bootstrap["4. Bootstrap access and platform applications"]
    Bootstrap --> Ready["Verify workspace readiness"]
```

Each stage has its own durable identity, status and completion checks. A later
failure resumes from the recorded resources after revalidation, without creating
another provider environment, network or cluster.

### Stage 1: multi-cloud account factory and environment baseline

The account factory is a common ADP service with provider-specific adapters.
It creates the provider's environment boundary when requested, or onboards an
existing one, and establishes the selected baseline. A workspace binds to that
environment; several workspaces can share it where the isolation policy permits.

| Provider | Environment created or onboarded | Baseline mechanisms and cluster choice |
| --- | --- | --- |
| AWS | Member account in an authorized AWS organization/OU, or an existing account. | SCPs, IAM, audit/security configuration and budgets; EKS. |
| Azure | Subscription under an authorized billing agreement and management-group hierarchy, or a resource group in an existing subscription when that isolation level is selected. | Azure Policy assignments/initiatives, Azure RBAC, identity, diagnostics and budgets; AKS. |
| GCP | Project under the selected organization/folder with authorized billing linkage, or an existing project. | Organization Policy constraints, IAM, audit/security configuration and budgets; GKE. |
| Neoclouds | Provider tenant, organization, project or scoped allocation, according to its APIs; onboard an existing environment where creation is unavailable. | Available provider IAM, quotas, networking, audit and spend controls, complemented by ADP controls; provider-managed or ADP-provisioned Kubernetes. |

These are different resource and policy models. Each adapter maps the requested
isolation, allowed locations/services, identity, logging, encryption, ownership
and spending requirements to native controls and reports which requirements it
can enforce. SCPs apply to AWS; other adapters use their native policy systems.
An ADP submission check cannot substitute for a required provider-enforced
restriction on activity outside ADP. Record unmet requirements explicitly and
withhold readiness when a required baseline control cannot be satisfied.

Provider adapters declare their create, onboard, baseline, observe and retirement
capabilities. They use existing authorized organization and billing relationships;
creating a subscription or project does not create a new commercial billing
agreement or top-level identity organization. Persist provider, scope type,
resource binding, baseline version and provider operation handles behind the
same durable ADP operation. Keep credentials in private configuration and obtain
short-lived provider identity where available.

The factory establishes the governed environment. SkyPilot and cluster capacity
adapters provision compute within its authorized scope later in the lifecycle.
Onboarding skips environment creation, validates its baseline and deployment
access, and performs only approved remediation.

Across providers, this stage completes when environment creation, if requested,
has finished, billing linkage is verified where required, baseline checks pass,
and deployment identity is usable. A successful create response alone is
insufficient. Persist the factory request intent before dispatch and its provider
handle when returned. If the response is lost, reconcile the original request
with the provider service before considering another create call.

#### AWS account-factory implementation

The AWS adapter creates a member account in the configured organization and OU
when requested. Its baseline includes applicable SCPs, deployment-role trust,
audit logging, security services, encryption settings, ownership tags and budget
alerts. SCPs set permission limits; IAM policies and role trust grant the specific
access required by infrastructure and bootstrap workers.

The adapter can use AWS Control Tower Account Factory or Account Factory for
Terraform (AFT) where a landing zone provides them. An AWS Organizations-based
implementation needs its own baseline automation. Select one account-vending
owner for a deployment and keep its request identity across retries. AFT is an
account provisioning pipeline; workspace resources remain in the separately
owned networking and cluster provisioning stages.

Organization policy changes run through the account factory's authorized role,
separately from target-account deployment roles. An existing account outside the
connected organization can be onboarded through its owner's deployment access;
its organization retains control of its SCPs. ADP reports baseline requirements
it cannot establish or verify.

### Stage 2: private networking across regions and clouds

The networking profile defines participating provider environments and regions,
network and subnet layout, address allocation, private DNS, routing, endpoints,
traffic controls and permitted service access. It also records which networks
are shared and which resources belong to the workspace. Provision or attach the
selected network foundation before creating the cluster.

Adapters configure AWS VPCs, Azure VNets, Google Cloud VPCs or the selected
neocloud's network facilities. Where management and workspace services cross
cloud boundaries, configure the chosen private connection, such as a site-to-site
VPN or dedicated interconnect, together with routing, DNS and authenticated
service access. Record data-location and permitted traffic requirements in the
profile. Cross-cloud connectivity needs its own verification.

For AWS, use VPC Lattice for private service and resource connectivity within
each region, including cross-account sharing through AWS Resource Access Manager
where required. Configure service authentication and authorization, resource
access controls, and access logging according to the selected profile.

VPC Lattice service networks are regional. Connectivity between regions needs
an explicit transport, such as inter-region Transit Gateway peering or AWS Cloud
WAN. The design combines regional Lattice service networks with that transport
and supported service-network VPC endpoints where remote clients need access.
The chosen topology must also provide private DNS resolution and the routes
needed by each client. Lattice service connectivity does not itself provide the
node-to-node, pod, cluster API or distributed-training network.

Verify the required private paths from management services and workspace hosts,
plus the intended isolation between workspaces. Record transport readiness and
service-network readiness separately, including Lattice for the AWS profile.
Application-specific service registrations can be completed during bootstrap
after their backends exist. A multi-region network connects clusters at their
selected provider locations; each EKS cluster remains a regional resource.

### Stage 3: cluster provisioning

Select the cluster implementation from the workspace profile: EKS, AKS, GKE,
provider-managed neocloud Kubernetes, or ADP-provisioned Kubernetes on suitable
machines. The infrastructure worker uses the approved provider identity and
reviewed Terraform/provider adapter. Each implementation owns its control plane,
initial node capacity, identity, network integration and foundational components.
An ADP-provisioned cluster also needs an explicit control-plane lifecycle owner.

All implementations report a stable cluster binding and the same readiness
contract to Superplane. Azure, GCP and neocloud cluster adapters are proposed
extensions requiring separate implementation and validation.

This stage completes when the cluster is active, its private API is reachable
from the required management execution path, initial nodes are ready, and the
bootstrap identity can perform its scoped work. Training GPU capacity can be
added later through the selected capacity adapter. Argo application installation
begins after these infrastructure prerequisites are satisfied.

#### AWS EKS implementation

The infrastructure worker assumes the approved target-account role and applies
the reviewed Terraform configuration. It creates the EKS control plane in the
selected region and network, IAM roles, initial CPU node capacity, cluster access
entries, and explicitly assigned foundational add-ons and storage components.
Persist the Terraform state and resource bindings for the workspace generation.

### Stage 4: bootstrap and application installation

Bootstrap turns the provisioned cluster into a usable ADP workspace. It includes
API calls, access configuration, declarative application installation and
verification, with durable progress recorded outside the worker container.

1. Verify the workspace's provider environment, cluster generation, private
   connectivity and scoped bootstrap access against its approved plan.
2. Establish scoped target-cluster access for the assigned Argo backend. The
   AWS-managed backend uses EKS access entries and ARN registration; standard
   Argo uses the target API endpoint and configured provider authentication.
3. Create Argo Applications referencing the approved package versions and
   workspace-specific settings. Install the selected foundation, networking,
   observability and training components in dependency order.
4. Complete application-specific private service registrations, including Lattice
   for the AWS profile, after their backends are ready, using the assigned owner.
5. Observe application sync and health, and verify ADP access, isolation,
   connectivity, required platform services and workspace registration.
6. Release temporary bootstrap grants after verifying the ongoing service
   identities. Record workspace readiness only when its required checks pass.

Report GPU availability and training-platform readiness separately; an otherwise
ready workspace may currently have no GPU nodes. Host bootstrap for newly added
GPU machines is a separate, repeatable operation described in Section 4.

For all four stages, persist the approved input version, operation and provider
request identities, owned resource bindings, attempt outcome and verification
timestamps. On retry, reconcile actual state before continuing from the first
incomplete stage. Completed steps must be revalidated when their inputs or
dependencies change. A container restart must not erase progress or replay an
unobserved environment-creation request. These checkpointing contracts are
required implementation work, not a claim of completed acceptance.

Terraform establishes the infrastructure and initial access required for Argo
to operate. Argo then owns selected declarative Kubernetes resources. Assign
each resource one active owner so Terraform, bootstrap scripts and Argo do not
continually overwrite each other.

Argo needs ongoing, scoped deployment authority for the applications it owns.
Implement that as a distinct service permission model. Existing temporary
bootstrap grants retain their original cleanup lifecycle; they must not be
repurposed as permanent administrator access. Application sources and release
changes must remain bound to the workspace's authorized configuration.

AWS manages the capability's connectivity to registered private EKS targets.
Superplane's direct workspace observations and SkyPilot's machine access still
need their own authenticated connectivity; the Argo connection is not a general
network tunnel for ADP services. Standard Argo's access to targets in other clouds
uses the explicitly configured private networking and provider authentication.

### Multiple applications per workspace

Use separate Applications for components that need independent versions,
configuration, health reporting or removal. Illustrative groups are:

| Application group | Examples |
| --- | --- |
| Workspace foundation | Workspace namespaces, policies and required ADP components. |
| GPU enablement | GPU operator/device plugin and associated node components. |
| Networking integrations | Required in-cluster networking and hybrid-node integrations. |
| Training platform | Kubeflow Trainer, JobSet, Kueue and approved training runtimes. |
| Observability | Log/metric collectors and GPU telemetry. |
| Experiment tracking | MLflow components when workspace-local tracking is selected. |

These are proposed groupings, not existing application names or packaged charts.
Use resource ordering and readiness checks within an Application. Dependencies
between separate Applications need explicit orchestration and health gates;
sync-wave annotations alone do not provide global ordering across independent
Applications. A failure in an optional component should not hide the health of
the rest of the workspace.

ApplicationSets can later generate repeated configurations across eligible
clusters. Initial deployment can use explicit Applications for clearer ownership.

Use the selected backend's supported Helm, Kustomize and YAML paths. For its
managed capability, AWS currently documents a fixed 120-second sync timeout and
no custom config-management plugins.
Keep long-running infrastructure provisioning and training execution in their
asynchronous operation paths, and verify the selected chart hooks and readiness
behavior against the managed capability version.

### Versioned OCI packages, initially in ECR

Maintain chart/manifests source in the existing ADP repository. CI publishes
versioned packages to the approved registry, initially ECR, and each workspace
Application references a pinned release plus its configuration. Configure registry
connectivity and pull authentication for every selected backend and target cloud.
Enforce immutable artifact identity rather than following an editable `latest`
tag. A release update changes the approved Application reference and is observed
through the same rollout path.

Argo does not need a dedicated Git repository for each workspace, and ECR sources
avoid introducing a GitHub connection as a cluster-bootstrap prerequisite. The
GitHub issue workflow uses ADP's existing GitHub integration independently.

## 4. GPU capacity and node registration

The capacity adapter selects the mechanism supported by the workspace's cluster
profile: provider node-pool APIs for managed node pools, or SkyPilot and host
bootstrap for profiles that join provisioned machines as Kubernetes nodes. The
following sequence describes the SkyPilot/host-bootstrap path. Provider node-pool
implementations must preserve the same allocation, readiness and cleanup contract.

SkyPilot and Argo have separate responsibilities:

1. Superplane derives a capacity request from the training requirements and the
   workspace's permitted providers, GPU types, locality and budget.
2. Central SkyPilot selects and provisions eligible machines. Superplane retains
   the original provider handles, request identities and workspace allocation.
3. The node bootstrap adapter configures host dependencies, scoped identity,
   connectivity and registration into the workspace's bound cluster.
4. Verify Kubernetes node identity, node readiness, GPU resources, networking and
   the allocation-specific placement rules before making the capacity available.
5. Argo maintains the Kubernetes components required on that cluster. It does not
   replace machine provisioning or the host setup needed before a node can join.

Kueue does not automatically provision machines through SkyPilot. An ADP capacity
adapter must connect authorized queued demand to provisioning and later cleanup.
It must preserve one allocation identity while provisioning and observing nodes,
so repeated demand observations do not create duplicate machines.

Distributed training plans specify compatible GPU resources and communication
locality. The fact that nodes belong to one Kubernetes cluster is not sufficient
to choose them arbitrarily for the same distributed run.

## 5. GitHub issue to training run

### User request and agent responsibilities

An issue might ask:

> In workspace `research-gpu`, fine-tune the selected model using the dataset
> version linked below and the training code at the specified commit. Use two
> GPU workers, finish within two hours and the stated spend limit, save resumable
> checkpoints, and report validation metrics and the resulting model artifact.

The Superplane agent uses domain skills and tools to:

- Resolve the requester, organization, workspace, issue and repository identity.
- Select or prepare training code and a reproducible container image.
- Resolve model and dataset versions, GPU requirements, parameters, runtime
  limits, checkpoint storage, output locations and success criteria.
- Ask for missing requirements and present the concrete plan through ADP's
  existing approval policy. Issue text alone is not execution authority.
- Submit, observe or cancel a run through Superplane's authorized interfaces.
- Explain failures and report results through the issue and ADP surfaces.

Skills describe how to use the tools; execution authority comes from the existing
ADP identity, workspace grants, plan approval and budget contracts. Agents do not
receive independent cluster-administrator or provider credentials for this flow.

### Execution sequence

```mermaid
sequenceDiagram
    participant U as User / GitHub issue
    participant A as ADP Superplane agent
    participant S as Superplane API and operation services
    participant C as Capacity adapter / SkyPilot
    participant K as Workspace Kubernetes / Kueue
    participant T as Kubeflow Trainer / JobSet
    participant P as Training pods
    participant M as MLflow / artifact storage

    U->>A: Describe training request
    A->>S: Resolve workspace and preview concrete training plan
    S-->>A: Requirements, estimate and approval state
    A-->>U: Resolve missing inputs and obtain required plan decision
    A->>S: Submit approved plan with idempotency key
    S->>S: Persist run ID and durable dispatch intent
    S->>K: Create or reconcile the run's suspended TrainJob
    S-->>A: Durable run ID and current state
    A-->>U: Run accepted; link to ADP run view
    Note over A,S: The reasoning agent may exit; execution and observation continue
    opt Additional GPU capacity required and authorized
        S->>C: Request capacity under the original allocation
        C->>C: Provision machine and perform node bootstrap
        C-->>S: Provider handles and verified node/GPU readiness
    end
    K->>K: Admit TrainJob when quota and admission checks pass
    K->>T: Release admitted TrainJob for execution
    T->>P: Coordinate distributed worker jobs
    P->>M: Write checkpoints, metrics and model artifacts
    K-->>S: Job/pod status, events and queue state
    M-->>S: Metrics and artifact references
    S->>S: Persist outcome and result-verification state
    S-->>A: Durable progress/completion event for follow-up
    A-->>U: Explain outcome and link results
```

Argo has installed and maintains the training platform before this sequence.
The individual `TrainJob` is submitted by Superplane, outside Argo's application
reconciliation. This keeps a completed or intentionally removed training run
from being recreated merely because a deployment manifest still declares it.

Queued demand can exist before all required machines are available. The new
capacity integration must define how Kueue admission checks and actual node
readiness interact; nominal quota alone is not proof of available GPUs.

The Superplane operation path performs admission and durable dispatch using the
existing execution services. The API handler is not a new unrestricted cluster
mutation path. ADP UI, CLI and agent tools share this same submission contract.

### Training execution components

| Component | Role |
| --- | --- |
| Kubeflow Trainer v2 | Expose `TrainJob` and reusable `TrainingRuntime` / `ClusterTrainingRuntime` configurations; coordinate framework-specific distributed execution. |
| JobSet | Coordinate the underlying groups of Kubernetes Jobs used by the selected Trainer runtime. |
| Kueue | Enforce queues, GPU quota, priorities and workload admission; integrate required capacity checks. |
| Kubernetes scheduler | Place admitted worker pods onto eligible nodes using resources and placement constraints. |
| Training container | Run the model code, communicate with peer workers, save/restore checkpoints and emit training metrics. |
| MLflow, when enabled | Track parameters, metrics, experiment comparisons, model metadata and artifact references. |

The first integration targets standalone Kubeflow Trainer v2. It does not require
the full Kubeflow platform or its UI. The v2 `TrainJob` API differs from the legacy
`PyTorchJob` API; pin and test a compatible Trainer, JobSet, Kueue, Kubernetes and
training-runtime release set.

## 6. Durable identity, retries and checkpoints

Superplane assigns a durable run ID before execution. Persist the mapping from
that ID to the issue/repository, authenticated requester, workspace and cluster
generation, provider environment binding, approved plan revision, training image
digest, dataset/model versions, Kubernetes object name and UID, provider
allocations and optional MLflow run ID.

Use an idempotency key for submission. Record dispatch intent before creating the
Kubernetes object; use deterministic identity and an ownership check to reconcile
a lost create response. Duplicate webhook deliveries or an agent restart must
recover the existing run. A changed issue or revised plan must not silently
replace a running job. An intentional new experiment receives a new run ID.

There are three distinct recovery mechanisms:

| Layer | What persists and how recovery works |
| --- | --- |
| Platform applications | Argo retains desired configuration and reconciles application resources. A sync retry is not an infrastructure transaction rollback. |
| Training execution | Kubernetes, Trainer and ADP retain job identity and observed execution state. Any retry policy must keep original ownership and configured runtime/spend limits. |
| Model progress | Training code saves model, optimizer and other required state to durable storage, and explicitly resumes from an identified checkpoint. Restarting a pod alone does not restore progress. |

Agent lifetime is independent of training lifetime. A training run continues
under its admitted execution policy after the reasoning agent exits. Durable
events can launch a follow-up agent turn or update the same issue without
resubmitting the training job. A temporary loss of observation reports unknown
or stale state; it does not by itself authorize a replacement run or machine.

## 7. Visibility through ADP UI and CLI

Superplane owns the user-facing view. A backend watcher observes Application
objects through the assigned Argo backend's control-cluster API, while workspace
observers and provider adapters collect execution and infrastructure state.
Persist the latest facts, timestamps and stable resource mappings, and serve both
UI and CLI from the same API. Use watches with reconnect/relist handling and
bounded polling where a source has no watch interface.

| Information | Programmatic source |
| --- | --- |
| Environment creation and baseline compliance | Factory operation status and provider observations: AWS Organizations/Control Tower, Azure subscription and policy APIs, GCP project and policy APIs, or neocloud APIs. |
| Private networking readiness | Selected provider network/transport APIs, including VPC Lattice for AWS, plus DNS/configuration observations and connectivity checks. |
| Cluster provisioning and bootstrap progress | Infrastructure-operation and Terraform/provider records, cluster-service APIs, durable stage checkpoints and cluster verification results. |
| Argo backend status, version and service health issues | AWS EKS `DescribeCapability` for the managed capability; controller/deployment health for centrally operated Argo. |
| Installed/requested application revision, sync, health, errors and resource status | Kubernetes `Application` resources and status from the recorded backend's control cluster and namespace. |
| Longer-term deployment history | Argo observations retained in ADP; do not rely on unlimited history in an Application object. |
| Machine provisioning and provider cleanup | SkyPilot request/status APIs plus provider observations tied to the allocation. |
| Node readiness and usable GPU capacity | Workspace Kubernetes node, device and workload observations. |
| Queue position/reason, quota and admission | Kueue workload and queue status; show reasons when an exact position is not meaningful. |
| Training phase and worker failures | Trainer, JobSet, Job and Pod conditions and events. |
| Pod logs and resource/GPU utilization | Kubernetes and the installed logging/metrics system. |
| Loss, accuracy, training steps and model artifacts | Instrumented training code, MLflow APIs and artifact storage. |

The AWS capability API reports the managed service's health; application-level
detail is exposed through Kubernetes APIs. The documented Kubernetes interface
also supports Application creation and sync requests. No browser automation or
end-user Argo credentials are required. Implement ADP notifications from the
observations rather than depending on the managed Argo notifications controller,
which is not available.

Every observation must be scoped to an authorized workspace and its recorded
resources. Filter sensitive configuration and credentials from logs, manifests
and error messages before returning them through user or agent interfaces.

Keep these statuses distinct:

- **Workspace readiness:** infrastructure, connectivity, identity and required
  platform checks have passed. Show provider environment/baseline, networking,
  cluster and bootstrap progress separately, including a skipped creation step
  when an existing environment is used.
- **Application status:** requested configuration is synced and relevant health
  checks have passed. `Synced` alone does not establish workspace readiness.
- **Training run status:** preparing, queued, waiting for capacity, starting,
  running, succeeded, failed or cancelled, with cancellation progress where
  relevant. Final state derives from observed execution, not successful submission.
- **Result status:** expected metrics, checkpoints and artifacts have been
  recorded and verified against the run's success criteria.
- **Observation freshness:** source, last observation time and stale/unknown
  state. A previous successful observation is not evidence of current health.

## 8. Completion, cancellation and removal

On completion, record training outcome, artifact locations, metrics and any
verification failures. Send one deduplicated result update to the originating
issue and expose the same result in ADP. A successfully completed process with
missing required artifacts must retain that distinction in its result status.

Cancellation first prevents further execution, then observes termination of
workers and releases capacity under the workspace policy. Preserve checkpoints,
results and audit history according to their retention settings. SkyPilot and
the provider adapter verify release of owned machines and attached resources;
deleting a Kubernetes Node does not prove that its cloud machine was terminated.

Workspace removal requires coordination across the owners:

1. Stop admitting new work and disable reconciliation that would recreate
   resources being removed.
2. Complete or cancel active jobs and retain required results.
3. Drain and release workspace-owned GPU allocations, preserving shared capacity
   still needed elsewhere.
4. Remove workspace-owned Kubernetes applications in dependency order. Keep
   required controllers and access available until their resource cleanup finishes.
5. Remove Argo target registration and access after application cleanup and its
   required observations finish.
6. Remove workspace-owned service registrations and network attachments while
   preserving shared networks, routes and services still used elsewhere. Destroy
   owned infrastructure through its infrastructure owner in dependency order,
   retaining connectivity until all cleanup operations that require it finish.
7. Verify remaining provider inventory and retain operation/resource history.

An account, subscription, project or provider tenant can outlive a workspace and
contain other workspaces or resources. Its closure/deletion has a separate
authorized lifecycle after inventory and retention checks, following the
provider's semantics. Workspace removal must preserve shared organization
baselines and policies. A factory-created environment is not automatically
closed when a workspace is removed.

Deleting an Argo capability or Application is not equivalent to deleting a
workspace's cloud resources. Removal must also handle partial workspace
creation before Ready; it cannot depend solely on successful final registration.
Include partial-creation cleanup in the maintained lifecycle implementation and
its acceptance criteria.

## 9. Role of kro and ACK

Managed kro and ACK are a possible later replacement for the AWS workspace
infrastructure portion:

- **kro** defines a reusable workspace resource graph and dependency relationships.
- **ACK** reconciles supported AWS resources represented by Kubernetes objects.
- **Argo** deploys and maintains the Kubernetes applications in the resulting cluster.

They could be associated with the management cluster and compose a workspace
request into AWS resources plus Argo registration/Application objects. kro works
with objects in its associated cluster; Argo supplies the remote application
deployment path. Neither kro nor ACK replaces SkyPilot's neocloud provisioning.

Before choosing this migration, map all current Terraform resources and settings
to supported ACK resources, define approval and ongoing service authority, and
test creation, interruption, adoption and deletion. Transfer ownership explicitly;
Terraform and ACK must not manage the same resource concurrently. The management
cluster still needs an initial provisioning path of its own.

## 10. Implementation scope and delivery sequence

The proposal distinguishes existing building blocks from integration work:

| Area | Implementation scope |
| --- | --- |
| Multi-cloud account factory and baselines | Common create/onboard/observe contract with AWS, Azure, GCP and neocloud adapters; provider-specific baseline mappings and durable verification need implementation. |
| Private networking across regions and clouds | Provider-specific networking and explicit private transport, DNS, isolation and connectivity verification; VPC Lattice is part of the AWS profile. |
| Cluster and bootstrap stages | Build on the Terraform and Python worker path for AWS, then add and validate AKS, GKE and neocloud cluster adapters against the same readiness contract. |
| Central SkyPilot placement | Reuse the centrally deployed service and its provider integrations; connect its lifecycle to training demand. |
| Bootstrap ownership transfer | Transfer ownership of selected Kubernetes components to Argo explicitly. |
| Managed Argo interfaces | AWS documentation confirms capability APIs, Kubernetes Application APIs, ECR sources and remote EKS targets. ADP integration is proposed. |
| Argo for other cloud targets | Add the central standard Argo backend, scoped provider authentication, private connectivity and backend-aware observation; assign each Application one owner. |
| Neocloud node joins | Complete and validate provider-specific provisioning, node registration, GPU readiness and cleanup. |
| Trainer v2 and Kueue | Their upstream integration is documented. ADP installation, run submission and observation need implementation. |
| MLflow | Recommended optional tracking integration; production placement and tenant/storage design remain open. |
| GitHub issue to training result | Target experience requiring end-to-end implementation and acceptance. |

Deliver in increments:

1. **Account factory:** define the common adapter contract, integrate the first
   AWS path, then add Azure, GCP and neocloud adapters. Prove create/onboard,
   native baseline enforcement and recovery for every enabled provider.
2. **Private networking:** implement each enabled provider's regional, inter-region
   and cross-cloud topology, and verify private reachability, service access and
   isolation.
3. **Clusters and bootstrap:** verify EKS first, then the additional cluster
   implementations, including durable checkpoints, scoped access and recovery.
4. **Argo foundation:** package workspace applications, configure the central
   backends and matching target types, and prove create/update/recovery and ADP
   status reads without overlapping ownership.
5. **Training platform:** install a compatible Trainer/JobSet/Kueue release,
   submit a small job through the governed Superplane path, and verify logs,
   terminal state, outputs and cancellation.
6. **Capacity integration:** connect queued demand to SkyPilot, complete node join
   and GPU readiness, and verify cleanup after both success and failure.
7. **Agent experience:** add training tools and skills, map issue identity to
   durable runs, and implement progress/completion feedback without duplicate jobs.
8. **Experiment tracking:** integrate MLflow metrics, comparisons and artifact
   references through ADP, with the selected storage and tenant model.
9. **Lifecycle acceptance:** exercise workspace removal, partial creation cleanup,
   shared-component preservation and recovery across service restarts.

Acceptance must include duplicate issue delivery, a lost submission response,
agent exit during training, missing GPU capacity, failed training workers,
checkpoint resume, stale observations and confirmed provider cleanup. These are
implementation acceptance criteria, not tests reported as passing today.

Workspace acceptance also includes an interrupted account-vending request,
provider-specific baseline failures, existing-environment onboarding, unavailable
creation APIs, loss of inter-region or cross-cloud connectivity, partial cluster
creation, bootstrap resume without duplicate resources, and cleanup that preserves
shared environments and networks. Validate each provider and Argo backend
independently; passing the AWS path does not establish readiness for other clouds.

## 11. References

AWS:

- [AWS Control Tower Account Factory](https://docs.aws.amazon.com/controltower/latest/userguide/account-factory.html)
- [Account Factory for Terraform overview](https://docs.aws.amazon.com/controltower/latest/userguide/aft-overview.html)
- [AWS Organizations service control policies](https://docs.aws.amazon.com/organizations/latest/userguide/orgs_manage_policies_scps.html)
- [VPC Lattice overview](https://docs.aws.amazon.com/vpc-lattice/latest/ug/what-is-vpc-lattice.html)
- [VPC Lattice regional scope and cross-region connectivity](https://aws.amazon.com/vpc/lattice/faqs/)
- [Transit Gateway inter-region peering](https://docs.aws.amazon.com/vpc/latest/tgw/tgw-peering.html)
- [Managed Argo CD overview](https://docs.aws.amazon.com/eks/latest/userguide/argocd.html)
- [Create Argo through the AWS CLI](https://docs.aws.amazon.com/eks/latest/userguide/argocd-create-cli.html)
- [Register target clusters](https://docs.aws.amazon.com/eks/latest/userguide/argocd-register-clusters.html)
- [ECR and other deployment sources](https://docs.aws.amazon.com/eks/latest/userguide/argocd-configure-repositories.html)
- [Create, sync and inspect Applications](https://docs.aws.amazon.com/eks/latest/userguide/argocd-create-application.html)
- [Managed Argo compatibility and limitations](https://docs.aws.amazon.com/eks/latest/userguide/argocd-comparison.html)
- [EKS DescribeCapability API](https://docs.aws.amazon.com/eks/latest/APIReference/API_DescribeCapability.html)
- [Managed kro](https://docs.aws.amazon.com/eks/latest/userguide/kro.html) and [managed ACK](https://docs.aws.amazon.com/eks/latest/userguide/ack.html)

Other provider adapters and central Argo:

- [Azure subscription vending](https://learn.microsoft.com/en-us/azure/cloud-adoption-framework/ready/landing-zone/design-area/subscription-vending)
- [Azure Policy overview](https://learn.microsoft.com/en-us/azure/governance/policy/overview)
- [Google Cloud project creation and management](https://docs.cloud.google.com/resource-manager/docs/creating-managing-projects)
- [Google Cloud Organization Policy overview](https://docs.cloud.google.com/organization-policy/overview)
- [Argo CD declarative cluster registration](https://github.com/argoproj/argo-cd/blob/master/docs/operator-manual/declarative-setup.md#clusters)

Training:

- [Kubeflow Trainer overview](https://www.kubeflow.org/docs/components/trainer/overview/)
- [Kueue integration with Trainer v2 TrainJobs](https://kueue.sigs.k8s.io/docs/tasks/run/trainjobs/)
- [MLflow tracking and programmatic access](https://mlflow.org/docs/latest/ml/tracking/)

ADP source:

- [Superplane module](../../../modules/domain-apps/superplane/)
- [Superplane agent hosting](../../../modules/domain-apps/superplane/agent/hosting/README.md)
- [Superplane MCP tools](../../../modules/domain-apps/superplane/tools/superplane-mcp/README.md)
