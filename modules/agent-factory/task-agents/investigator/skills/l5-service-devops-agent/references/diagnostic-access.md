# Diagnostic access

Inspect selected repository deployment definitions and live `deployment` and
`reader` evidence. Distinguish missing permissions from missing resources and
empty results. An investigation's access warning identifies a gap; it does not
authorize arbitrary IAM changes.

The setup card selects `access_profile=diagnostics`. Copy it, the workload/logs
and `reader_mode=managed` from the same evidenced candidate. The backend owns
the policy template. Do not output IAM actions or substitute another account.
The selected profile adds:

- Lambda `GetFunctionEventInvokeConfig` for the exact selected function, to read
  asynchronous retry/destination configuration. This is not synchronous retry
  behavior. The verifier reports `not_configured` on the documented 404 after
  verifying the function exists; it does not invent explicit retry settings.
- CloudTrail `LookupEvents` with `aws:RequestedRegion` fixed to the selected
  region. AWS requires `Resource: "*"` for this action: authorization covers
  that account's regional event history, not just the selected workload.
  ResourceName and time filters narrow queries, not the IAM permission.

The owner-prepared `execution.mode=configure_access` contains the exact
`resource_selection`, expiry and installation prerequisite inputs. Execute it
using `l5_setup.execute action=run` after discovery. ADP creates the deterministic
reader, verifies the real API reads and updates only a pinned existing AWS
association. The old role is not overwritten; run history stays intact.
Follow the same operation journal through pending readback. A changed prior
association or unconfirmed mutation stops execution; do not recreate the space
or retry under broader credentials.

An IAM denial is a missing installation prerequisite. Report the original
operation's exact gap and prepared `installation_inputs` for ADP's
`devops-resource-provisioning` Terraform root. Do not modify guardrails or claim
access ready based on policy simulation. Success means the reader and selected
diagnostic reads were verified. It does not mean an investigation ran.

AWS sources checked 2026-11-28:

- [Lambda GetFunctionEventInvokeConfig](https://docs.aws.amazon.com/lambda/latest/api/API_GetFunctionEventInvokeConfig.html): asynchronous configuration, function ARN and ResourceNotFoundException.
- [CloudTrail LookupEvents](https://docs.aws.amazon.com/awscloudtrail/latest/APIReference/API_LookupEvents.html): regional management events from the past 90 days, one lookup attribute, maximum 50 results and two calls per second per account/region.
- [CloudTrail IAM action table](https://docs.aws.amazon.com/service-authorization/latest/reference/list_awscloudtrail.html): LookupEvents has no resource-level ARN scope.
- [UpdateAssociation](https://docs.aws.amazon.com/devopsagent/latest/APIReference/API_UpdateAssociation.html): supplied fields replace those fields; omitted fields remain unchanged.
- [DevOps Agent IAM action table](https://docs.aws.amazon.com/service-authorization/latest/reference/list_devops-agent.html): UpdateAssociation uses the agentspace resource and supports aidevops:ServiceType.
