# ADP tools

Tools, knowledge, credentials and third-party connections for agents — on laptops (Claude Code, Codex),
in Chief-of-Staff pods and in engine workers — through one authenticated layer.

| Read | For |
|---|---|
| [architecture.md](architecture.md) | end-to-end design: identity, authorization, execution lifecycle/recovery, tools, credentials, deployment and live gates — epic [#7245 `TLS-E1`](https://github.com/aws-e/adp/issues/7245) |
| [shared-agentcore-tools.md](shared-agentcore-tools.md) | the three REST tools as built today for engine workers (`POST /tools/*`) |
| [agentcore-integration.md](agentcore-integration.md) | AgentCore Browser / Code Interpreter / Web Search integration notes |

## Using the tools

**Deployed availability is not yet verified.** Existing Task-based REST tools remain the known
engine-worker path. The repository now includes a separate tools façade, but its image and policy
configuration must be deployed and L1 evaluated before laptops or Chief-of-Staff pods can use it.
The laptop `adp mcp` shim is separate work; the commands below are planned, not tested setup steps.

The [gateway foundation pipeline](architecture.md#gateway-foundation-pipeline-tls-c02) is a separate
deployment step: PRs plan the AgentCore gateway without applying; reviewed main pushes deploy to dev,
and production requires a protected dispatch. A release records the single internal gateway URL, ARN,
caller role and KMS key in SSM; a drift job flags unreviewed infrastructure changes. The foundation enables
semantic search, sessions and streaming, but an interceptor is attached only when a later release supplies
its Lambda ARN. This does not add a second login, client ID or direct AgentCore URL for laptops or pods.
Its code or an open PR does not mean the gateway is deployed, or that laptop tools work; those journeys
require the façade, interceptor and live L1 verification. The façade asks the gateway's internal
plane for each tool decision and receives a human-rooted principal and receipt ID only if policy,
consent and budget allow it; there is no production policy writer yet. The façade signs the
tenant-and-tool-bound assertion for AgentCore. AgentCore's IAM resource policy permits only the
façade role, and the interceptor verifies the signature and binding. None of these source checks
establishes a deployed two-user proof or durable authorization-audit storage.

The implemented but not yet live routes behind the same ADP domain are `GET /agent/tools` for
entitled discovery and `POST /agent/tools/call` for named tool calls. Laptops send the existing `adp login` bearer through
CloudFront `/api/*`; EKS agents use SigV4 through API Gateway with a human-rooted run credential
and workload proof. Existing `POST /tools/{tool}` paths remain as façade compatibility routes;
the gateway denies an expired or ended run before the façade forwards another call. Clients never
receive the AgentCore URL or signing key.

An approved call now returns an opaque `execution_id`. Passing it on a later call requires
the same canonical user, tool and (for pods) verified run and workload; a refreshed login token
can resolve to the same user. Calls require a stable UUID `request_id`. The façade atomically
records the request and a receipt before forwarding: repeating the same ID and payload returns
the original receipt without invoking the provider again; changing the payload returns 409.
A receipt with `unknown` status means the provider outcome is uncertain, **not** that the
operation is safe to resubmit. Retrying with a new ID may repeat paid work. The source now exposes
`GET /agent/tools/executions/{execution_id}/operations/{request_id}?tool={tool}` for the original
receipt and `GET /agent/tools/executions/{execution_id}/operations/{request_id}/artifacts/result?tool={tool}`
for bounded chunks of the stored JSON result (base64 bytes, default/max 8192 bytes, full SHA256).
Both require fresh bearer or verified run identity and the original owner, tenant, tool, execution
and run binding; confirmed receipts remain readable when an execution closes. Recovery does not
dispatch provider work or require a new paid-tool grant. External provider files are not yet
materialized as artifacts; owned provider cleanup is also future work. This source behavior has
not been evaluated on a deployed target.

The separate source-level deadline worker can fence an execution after its stored deadline;
its cleanup status remains unknown without provider stop or independently verified expiry.
This is not evidence that a provider session has stopped. Early revocation cleanup and a
provisioned provider-stop path remain outstanding.
The authenticated owner can also request `POST /agent/tools/executions/{execution_id}/close?tool={tool}`
with a current bearer identity or verified run binding, even after the paid-tool policy is
revoked. Close conditionally fences new dispatch and repeated owner requests return the stored
state with `cleanup_status=unknown`; an already dispatched call may still be in flight. Close
does not prove that the provider stopped, and other users or runs cannot close the execution.

An admission-off checkpoint in the execution table blocks **new** claims and final dispatch
without deleting that table. A trusted operator can persist the reserved `CONTROL#admission-off`
row (key `execution_id`); absence of the row means admission is on. A compatible façade checks
the row in the same durable transaction as each new claim or dispatch, including across restarts.
Recovery reads, stored-result chunks, owner close, late result recording and the separate deadline
worker continue while admission is off. A claim made before the switch can remain `pending`, and a
dispatch committed before it can remain `unknown`; neither receipt is cleared or replayed. This
source-level check does not make an older, admission-unaware image safe to roll back to: preserve
the compatible recovery/cleanup runtime and verify rollout ordering before any live rollback.

For operators, the [tools module entry point](architecture.md#gateway-foundation-pipeline-tls-c02) now
selects guarded deploy stages, and `platform/scripts/deploy-all.sh --tools-only --ci` checks prerequisites
without applying. The protected workflows still own releases. Tool-Lambda publication, the façade
image/Deployment and authenticated `tools/list` smoke are not available from the current script;
its full run fails closed rather than claiming those stages succeeded. Use
`platform/scripts/undeploy.sh --tools-only --dry-run` only with the confirmed target and original
private Terraform inputs to inspect tools removal; real removal requires typing the account ID and is
not an alias rollback. These commands do not establish that laptop tools are live.

**After `TLS-E1` wave 1–2 (planned; commands will be verified at the L2 live gate and this section replaced by
`TLS-D02`):**

```sh
adp login                                         # the one sign-in you already do for the model proxy
adp claude setup                                  # or adp codex setup: wires models AND the ADP tools MCP server
claude mcp list                                   # shows adp-tools
```

There is no separate tools login and no second URL: `adp claude setup` registers an MCP server whose command is `adp mcp` (shipped inside the adp CLI — nothing else to install). The shim talks to the same ADP gateway you use for models with your `adp login` token. `adp logout` ends the shared login and revokes its refresh credential; already-issued access tokens follow the gateway's revocation/expiry behavior. Logging out does not prove that an active provider session has stopped.

Then ask your agent to search the web, run code, drive a browser, query the knowledge layer, or use a
credential you consented to in Settings → Credentials. Every call appears in your ADP activity with its cost.

Chief-of-Staff pods and engine workers get the same tools automatically in wave 3, through the same ADP endpoint (`/agent/tools/*`, run-bound to you); nothing on the platform talks to AgentCore except the tools façade;
third-party connections (GitHub, Jira, Slack) arrive with consent in wave 4.

## Interrupted work and recovery (planned)

The [execution lifecycle](architecture.md#5-execution-lifecycle-and-recovery-target) is required by the
2026-10-10 amendment to [#7245](https://github.com/aws-e/adp/issues/7245); it is not yet a live-support claim.

- Keep the operation reference returned or persisted by the client. After a timeout or reconnect, recover
  that operation's status instead of submitting the same work as a new request. An unknown result may have
  incurred a provider charge.
- Recovery tools expose owned status and bounded artifact reads with full-content SHA256, plus idempotent
  session close. Other users/runs cannot adopt those handles; a valid refreshed owner can recover within
  the execution's original authority.
- Closing fences new work. The independent cleanup service handles expired, revoked or abandoned sessions
  even when the client is gone. A session stays pending/unknown until provider termination or expiry is
  confirmed; receipts and artifacts remain under their retention policy.

The final tool names and runnable recovery examples ship with TLS-S04/S05/D02. L2 must prove each tool
through CLI, Claude Code and Codex, including interruption, recovered artifacts and cleanup; L3 adds crew
and engine-worker lease-loss cases. L5 repeats the lifecycle scenarios SCN-TLS-0050–0059.
