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
The source now includes the bundled `adp mcp` stdio shim and client setup commands. Local fake-gateway
and fresh-install tests exercise the CLI, but neither the published installer nor a deployed tools
façade has been verified for laptops here. The commands below require an authorized gateway release;
`claude mcp list` and live tool results still need client and L1 acceptance checks.

### Gateway Lambda tools (source checkpoint, not live availability)

The single user/workload gateway now has source-level Lambda target schemas for
`websearch___search`, public `code_interpreter___*` and `browser___*`. The façade maps
the public interpreter name to AgentCore's `code-interpreter___*` name. The separate
Web Search connector gateway is an upstream provider, not a second sign-in. A
verified search forwards the query to that provider and returns the original
user/tenant receipt; local tests use a synthetic provider response. The façade's
signed decision reaches the Lambda through the interceptor and cannot be replaced
by a client-supplied principal. Existing Task REST routes remain in place.

Search now records its signed, owner-bound request before calling the connector; retries
return the original result or truthful unknown state without repeating a query. Interpreter
Gateway start, execute and read-only result polling now bind provider IDs to owned sessions
and retain unknown outcomes after lost responses. Read-only result polling uses the original
execute `request_id` and provider task ID, not a new request ID. Bounded interpreter file reads keep a
recoverable byte hash; close fences new work before stopping the owned provider and reports
termination only after confirmation. The Browser Gateway route now claims owner-bound
start, step, inspect and close operations before FIFO dispatch. The consumer checks the
signed, short-lived assertion again before dispatch, fences the current session and view,
and stores bounded JSON evidence with a SHA-256 receipt. Polling reads the existing
operation; an interrupted action or unconfirmed stop remains unknown, not replayed or
mistaken for provider termination. The original Task REST browser route is unchanged.
The façade now binds an interpreter session across its tool names using the original
owner, run and initially visible grants, while reauthorizing each new paid operation. A
browser session likewise retains its initial operation grants while checking each new
call's authority. Lost responses can be polled without rerunning code or browser actions.
Browser Gateway admission must fail closed by default and remain off until independently verified
live revocation and owned cleanup reconcile expiry, ambiguous starts and interrupted
closes. The consumer's signed-assertion check alone is not a fresh live-grant check.
These behaviors and deployed `tools/list`/search results still require a protected
release and live evaluation. An `unknown` receipt is not permission to replay paid work.

The [gateway foundation pipeline](architecture.md#gateway-foundation-pipeline-tls-c02) is a separate
deployment step: PRs plan the AgentCore gateway without applying; reviewed main pushes deploy to dev,
and production requires a protected dispatch. A release records the single internal gateway URL, ARN,
caller role and KMS key in SSM; a drift job flags unreviewed infrastructure changes. The foundation enables
semantic search, sessions and streaming, but an interceptor is attached only when a later release supplies
its Lambda ARN. This does not add a second login, client ID or direct AgentCore URL for laptops or pods.
Its code or an open PR does not mean the gateway is deployed, or that laptop tools work; those journeys
require the façade, interceptor and live L1 verification. The façade asks the gateway's internal
plane for each tool decision and receives a human-rooted principal and receipt ID only if policy,
consent and budget allow it; there is no production entitlement-policy creator yet. The façade signs the
tenant-and-tool-bound assertion for AgentCore. AgentCore's IAM resource policy permits only the
façade role, and the interceptor verifies the signature and binding. None of these source checks
establishes a deployed two-user proof or durable provider-outcome and denial receipts.

The implemented but not yet live routes behind the same ADP domain are `GET /agent/tools` for
entitled discovery and `POST /agent/tools/call` for named tool calls. Laptops send the existing `adp login` bearer through
CloudFront `/api/*`; EKS agents use SigV4 through API Gateway with a human-rooted run credential
and workload proof. Existing `POST /tools/{tool}` paths remain as façade compatibility routes;
the gateway denies an expired or ended run before the façade forwards another call. Clients never
receive the AgentCore URL or signing key.

## Choosing what agents can use

In Settings → Credentials, switch “Available to agents” on only for personal
credentials you want agents to use. The Tools tab on the same page lists tools
your organization permits; turn on the ones you allow. New and existing credentials
start off. A tool or credential must also meet all organization and run policy checks;
turning on a switch does not grant a new entitlement. If no tool policy has been
configured, the tab has no tools to enable. A failed save leaves the switch unchanged.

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

**After a verified tools release (example only; not a live acceptance transcript):**

```sh
adp login
adp claude setup           # or adp codex setup; retains existing model settings
claude mcp list            # expected: adp-tools; verify with your installed client
adp tools status           # inspect the shared login token's expiry
```

If the client was configured elsewhere, run `adp mcp configure --client claude-code` or
`adp mcp configure --client codex` to add only its tool entry. Each entry runs `adp mcp`
from the installed CLI bundle; no MCP URL, additional package, token file or second browser login
is needed. The stdio shim obtains a fresh `adp token` per request and sends it only to the
selected ADP gateway's `/agent/tools/*` façade. Pods use the existing SigV4 proxy instead.
Claude's user-scoped MCP entry lives in `~/.claude.json`; its model settings stay in
`~/.claude/settings.json`. Proxy-mode `adp mcp` needs no laptop login or tenant selection.

`adp tools logout` first asks the gateway to revoke the current CLI refresh credential, then
removes local tokens and the `adp-tools` entries while preserving other client settings. If
revocation cannot be confirmed, the command fails and keeps the credential so it can be retried.
Legacy `adp logout` clears local tokens only; it does **not** revoke Cognito credentials remotely.
Already-issued access tokens follow the gateway's revocation/expiry behavior, and neither logout
command proves an active provider session has stopped.

After an authorized release, ask your agent to search the web, run code or drive a browser.
`knowledge___*` (including `knowledge___search`) is **not yet available** through the shared gateway:
the optional private Door target has no supported signed identity forwarding path. Engine workers
keep their existing knowledge route. Do not configure a private Door ingress or enable its target
as a working user feature until signing, connectivity and deployed allow/deny behavior have been
verified. Credential tools are implemented as an **optional** target, not yet a verified live user
feature. Once the owner-consent flow [TLS-S08] and the target have been released, an agent can
list approved credential metadata (`credentials___list`), ask the broker to make an HTTP call with
a stored key (`credentials___proxy_request`), request a tagged AWS session valid for no more than
900 seconds (`credentials___assume_role`), or obtain a short-lived URL for an approved file
(`credentials___materialize`). The broker rechecks current owner consent and rejects a selected
credential without it (`not_consented`); `raw-read` is not a gateway tool. Do not paste stored keys
into tool arguments. The AWS session response itself contains temporary credentials; it is not
the stored role configuration. The gateway limits each tool by user and tenant RPM and checks its
configured cost ceiling against budget caps before
dispatch. A cap returns 429 with a reason and `Retry-After` without invoking the provider. Approved
calls appear in ADP activity with the tool name, authorization receipt and **estimated** cost, not
a settled provider charge or proof of completed work. This source behavior is not yet live-verified.

Chief-of-Staff pods and engine workers get the same tools automatically in wave 3, through the same ADP endpoint (`/agent/tools/*`, run-bound to you); nothing on the platform talks to AgentCore except the tools façade;
third-party connections (GitHub, Jira, Slack) arrive with consent in wave 4.

## Interrupted work and recovery (planned)

The [execution lifecycle](architecture.md#5-execution-lifecycle-and-recovery-target) is required by the
2026-10-10 amendment to [#7245](https://github.com/aws-e/adp/issues/7245); it is not yet a live-support claim.

The source-level shim saves each generated request ID and its exact input in a private local
operation record **before** sending a tool call. `adp mcp operations` lists saved references without
calling the gateway, even after a lost response or shim restart. When the gateway is available,
`adp___operations_list` exposes those references to MCP clients; an explicit
`adp___operation_retry` with a saved `request_id` reads the original receipt when its execution
ID is known; if that ID was lost with the first reply, an explicitly requested retry reuses the
saved input and ID. The record also binds the original login, gateway/deployment and, for pods,
run identity before dispatch. A different account, tenant, deployment or run cannot resubmit it;
refreshing the same identity is allowed. Records without a saved binding cannot be resubmitted
safely; retain their reference and use read-only status when the execution ID is known.
Repeating the original call after its execution ID was learned reads the existing receipt.
Nothing retries a paid action automatically after a timeout. An explicit retry may submit a call for the first
time if the original request never reached the gateway; the façade deduplicates calls that did.
This mechanism has local fake-gateway tests, not a deployed lifecycle acceptance result.

`adp___operation_status` reads an owned receipt by the saved request ID without retrying a call.
`adp___artifact_read` returns at most 8192 bytes of a confirmed result per request as base64,
with the full-result SHA256; for larger results, concatenate the chunks in offset order before
checking the hash. `adp___execution_close` fences the owned execution and returns its actual
cleanup state; `closing`/`unknown` is **not** confirmed termination. All three use the
same gateway and refreshed `adp login` credential, and require a known execution ID.
Without that ID, they return an unknown outcome instead of dispatching a new operation.
The façade, not the local operation record, authorizes ownership on each read and close.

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
