# Product agent integration status

This report separates implemented Product integration from native AWS acceptance.
It covers the November 2026 integration work for AWS Transform, AWS
Well-Architected Agent, AWS FinOps Agent, and Security vulnerability remediation
with AWS Continuum. An accepted ADP request is not evidence of a successful native
run or published findings.

| Service | Product integration | Remaining native prerequisites |
| --- | --- | --- |
| Transform | Adopted binding lifecycle, UI and CLI triggers, scheduled admission, isolated worker execution, retained result access, and a bounded operator qualification path | Gateway access to the exact operator-candidate object; current installed-image isolation observations; immutable definition, node, image and test-policy pins; successful native qualification and Product run |
| Well-Architected | Source-role and archive validation, existing Profile selection, setup/update/resume, UI and CLI review triggers, retained request replay, and scheduled review support | Supported AWS Support eligibility; current native Profile and qualification; successful generation and registered recommendations |
| FinOps | Existing-agent adoption, manual trigger source selection, monthly inquiry dispatch, current authorization checks, request replay, native-answer and independent billing evidence readback | Supported and permitted native execution surface, verified agent identifier and billing scope, installed qualified executor, current owner consent and inquiry budget |
| Security / Continuum | Explicit vulnerability remediation capability with native scan, issue and patch handling, validated-change Task handoff, and exact-revision verification | Verified native Continuum integration, installed provider permissions, successful native scan and patch processing, independently validated published change, and a confirming rescan |

## Deployment and acceptance

Gateway hosts Product APIs, UI and CLI support. Its protected runtime archive
selection must match the independently installed L5 worker archive. Transform
also needs its protected artifact and immutable qualification references. Worker
installation, worker code rollout and native qualification are separate release
steps; unqualified consumers remain disabled.

The existing selected AWS account must be used throughout. Provider source roles
are installed through the [normal Product source installer](product-source-setup.md)
and service-owned Terraform modules under `modules/L5-services/infra/`. The
standard fresh/update launcher accepts the same selected Product manifest.
Initial operator provisioning authority remains necessary; the installer does
not change its own permissions.

The selected deployment now has the Well-Architected source role and connection
policy, with matching live readback and a clean follow-up plan. Continuum source
IAM resources and the native S3 integration are now installed and verified.
The same Terraform root supplied the required bucket-list permission; an
explicitly reviewed new request token then completed native integration after
AWS retained the original rejected token. No scan or vulnerability fix is
established by this source setup. Transform connection and private endpoint policies are installed; its
remaining exact Gateway artifact-read policy update requires operator authority.
These source prerequisites do not establish native run acceptance.

For each service, acceptance requires a Product-scoped ADP UI/CLI request,
readback of its original ADP run ID, attributable native execution evidence,
terminal provider success and registered results or findings visible through the
same Product. A queued request, passing offline test, installed worker or empty
finding list does not establish this acceptance. Continuum additionally requires
the validated published revision and rescan evidence before a vulnerability is
reported fixed.

## Provider-specific evidence

The current Well-Architected SDK exposes Agent Profiles through its Agent
endpoint. Successful Profile discovery does not establish Support eligibility or
generation readiness. AWS documents the supported plans in
[Agent prerequisites](https://docs.aws.amazon.com/wellarchitected/latest/userguide/agent-getting-started.html).

The FinOps public interaction guide documents its console and web application;
CloudTrail operation names alone are insufficient to establish a supported
request protocol. If protected deployment policy disables AWS console
automation, do not replace native FinOps output with Cost Explorer output or an
inferred private endpoint. See [monthly inquiries and native prerequisites](finops/scheduled-inquiries.md).

Continuum provides a documented SDK/API for scans, validated issues and patch
artifacts. Native completion or patch availability alone does not prove a fix.
See the [Continuum API reference](https://docs.aws.amazon.com/continuum/latest/APIReference/Welcome.html).

Private target selections, native receipts and operational identifiers belong in
the protected deployment environment or operator evidence store. They must not
be added to this public report. Live acceptance remains unverified until the
above evidence exists for each service.
