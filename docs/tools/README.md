# ADP tools

Tools, knowledge, credentials and third-party connections for agents — on laptops (Claude Code, Codex),
in Chief-of-Staff pods and in engine workers — through one authenticated layer.

| Read | For |
|---|---|
| [architecture.md](architecture.md) | end-to-end design: identity, authorization, execution lifecycle/recovery, tools, credentials, deployment and live gates — epic [#7245 `TLS-E1`](https://github.com/aws-e/adp/issues/7245) |
| [shared-agentcore-tools.md](shared-agentcore-tools.md) | the three REST tools as built today for engine workers (`POST /tools/*`) |
| [agentcore-integration.md](agentcore-integration.md) | AgentCore Browser / Code Interpreter / Web Search integration notes |

## Using the tools

**Today** the tools are reachable only by engine workers (IAM roles with a live Task). There is no laptop or
Chief-of-Staff path yet.

The [gateway foundation pipeline](architecture.md#gateway-foundation-pipeline-tls-c02) is a separate
deployment step: PRs plan the AgentCore gateway without applying; reviewed main pushes deploy to dev,
and production requires a protected dispatch. A release records the single internal gateway URL, ARN,
caller role and KMS key in SSM; a drift job flags unreviewed infrastructure changes. The foundation enables
semantic search, sessions and streaming, but an interceptor is attached only when a later release supplies
its Lambda ARN. This does not add a second login, client ID or direct AgentCore URL for laptops or pods.
Its code or an open PR does not mean the gateway is deployed, or that laptop tools work; those journeys
require the façade, interceptor and live L1 verification. The interceptor code verifies a
KMS-signed, tenant-and-tool-bound assertion only after AgentCore's IAM resource policy restricts
the gateway caller role; it does not create entitlements or receipts. Its signer in the façade
and deployed two-user proof remain part of the later integration and L1 evaluation.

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
