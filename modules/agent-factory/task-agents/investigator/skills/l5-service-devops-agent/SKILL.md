---
name: l5-service-devops-agent
description: Investigate AWS DevOps Agent setup using selected Product code, live AWS deployment and capability-specific documentation. Populate evidenced settings; when explicitly authorized, configure and verify incident alarm routing through ADP.
---

# AWS DevOps Agent setup

Use the host's typed `l5-setup` contract. Ground behavior in AWS documentation
and values in the selected Product's evidence. Example resources and thresholds
are never Product defaults.

## Capability procedure

The host loads only the selected procedure:

| Selection | Procedure |
| --- | --- |
| `investigation` | [Autonomous incident response](references/incident-response.md) |
| `release_readiness` | [Code Change Risk Analysis](references/release-readiness.md) |
| `release_verification` | [Standalone Release testing](references/release-verification.md), which AWS is retiring |

Keep repository/branch, AWS environment and existing Agent Space as common
context, with separate settings for each capability. One Task handles one
capability. Preserve other settings and user edits. An account alone does not
identify a deployment; an unsupported resource adapter is an ADP gap, not a reason
to substitute another workload. Cite Product, repository path/commit, live AWS
observation or explicit user input for each value. Leave unknown values absent.

## Tools and execution

Incident `l5_setup.inspect` reads pinned repository files/directories, selected
Lambda/ECS deployment metadata and workload alarms. Discovery version 2 adds
path search, verified reader capabilities and a prepared inspection limit. Follow
code references and compare the observed deployment. Gateway keeps credentials
and rechecks current Product/source access on every operation.

Older incident and release Tasks receive only their supplied evidence. Shell,
arbitrary API calls and unrestricted web research are unavailable. Return
`setup-autofill.json` with typed values, source IDs and concise unresolved gaps.

The runtime supplies verified host capabilities. `l5_setup.inspect` and
`l5_setup.execute` are host-bridge operations; the model uses the typed JSON
response contract supplied in the prompt. For inspection, return an `inspect`
batch. When `execution.mode=configure_and_test` and the runtime confirms
`l5_setup.execute`, the host loads the [Task-owned setup](references/task-setup.md)
procedure and executes it after you return validated setup values. No separate
model tool call or execute JSON is needed. Otherwise populate fields only.
The host uses the ADP backend shared by UI/CLI,
preserves native gates and resumes recorded effects. Discovery alone does not
authorize budget, permission, pause or configuration changes. Keep follow-ups in
this Task; no additional agent or repeated review is needed.

Read back native setup before claiming readiness and the actual native report
before claiming execution success. For adapter implementation, the
[AWS delivery examples](references/incident-delivery.md) explain signing and
transport. AWS docs/examples were checked on 2026-11-23; preserve documented
capability/Region/retirement conflicts rather than guessing.
