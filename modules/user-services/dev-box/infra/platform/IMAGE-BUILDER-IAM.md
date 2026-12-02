# Dev Box image-builder permissions

The platform's CodeBuild role builds the base and optional Crew AMIs with Packer
1.12.0 and Amazon plugin **1.3.10**. The templates pin that plugin because the
policy depends on its request lifecycle. This policy belongs to the builder;
operator provisioning exceptions are separate and must never enter this state.

`image/buildspec.yml` obtains the current STS `UserId` and passes it as
`build_caller`. Both templates set `adp:builder-caller` to that value and
`adp:image-builder` to `adp-<environment>-dev-box-image`. IAM compares the caller
tag to `${aws:userid}`. The environment's normal Dev Box tags alone confer no
builder access. A later CodeBuild session cannot mutate an earlier session's
resources, even if it supplies the earlier tag value.

## Request and permission compatibility

| Operation | Request from the pinned plugin | IAM restriction |
| --- | --- | --- |
| CreateKeyPair | `run_tags` in `TagSpecifications` | Both ownership request tags; account and region key-pair ARN. |
| RunInstances | `run_tags` on instance and interface; `run_volume_tags` on volumes, all in `TagSpecifications` | Ownership request tags on new resources; existing key must already belong to this caller. Exact subnet, SG, instance profile, `t3.small`, IMDSv2, no public IPv4, encrypted volumes. |
| CreateImage | `run_tags` in image **and snapshot** `TagSpecifications` | Existing instance ownership plus separate request-tag checks on new image/snapshot resources. |
| ModifyImageAttribute | Typed `Description.Value` and `ImdsSupport.Value` in separate requests | Existing ownership and exact permitted typed values; any `ec2:Attribute` selector must agree with the typed field. No instance-attribute permission is needed: templates leave ENA unset. |
| Stop/terminate, delete key/volume/snapshot, deregister image | Packer's normal and failed-build cleanup | Existing ownership, explicit regional resource types. No untagged or other-session cleanup permission. |
| CreateTags | Atomic create authorization, then final image/snapshot metadata | `ec2:CreateAction` only for RunInstances, CreateKeyPair and CreateImage. Standalone calls require existing ownership **and** matching requested ownership, so they cannot claim or transfer resources. |
| StartSession | Exact `AWS-StartPortForwardingSession` document and build instance | Both `ssm:resourceTag` ownership values, `BoolIfExists` document-access check on both allows, separate exact AWS document ARN. |
| Resume/terminate session and OpenDataChannel | Session Manager client lifecycle | Regional/account session ARN plus SSM's system `aws:ssmmessages:session-id` tag equal to `${aws:userid}`. This tag identifies the caller, not a guessed session ARN prefix. |
| PassRole / GetInstanceProfile | Supplied platform builder profile | Exact generated role, EC2-only PassRole; profile read is a separate exact-resource statement. |

Discovery calls use `Resource: *` because EC2 does not support resource-level
permissions for them; they are read-only and region-limited. Launch authorization
for existing AMIs/snapshots allows use of the selected accessible base image. It
does not authorize mutation of those input resources. KMS permissions remain on
the exact workspace key. Image/snapshot EC2 ARNs have an empty account segment;
other listed EC2 resource ARNs include the platform account.

## Session Manager conditions

The pinned plugin's [session input](https://github.com/hashicorp/packer-plugin-amazon/blob/v1.3.10/builder/common/ssm/session.go)
explicitly sets `DocumentName` to `AWS-StartPortForwardingSession`. Both the
instance and that AWS-owned document must be authorized. The instance statement
uses `ssm:resourceTag/adp:image-builder` and `ssm:resourceTag/adp:builder-caller`,
matching AWS's tag-scoped Session Manager examples. Their values are unchanged
from the EC2 ownership conditions. The SSM authorization reference lists both
global and service tag keys for StartSession; this is not a claim that the global
key is unsupported for every SSM request.

AWS's [document-check guidance](https://github.com/awsdocs/aws-systems-manager-user-guide/blob/main/doc_source/getting-started-sessiondocumentaccesscheck.md)
uses `BoolIfExists`, and requires it on every StartSession allow. A plain `Bool`
also requires the context key to exist, so it can reject an otherwise authorized
explicit-document request. `BoolIfExists` permits an absent key but still rejects
a present `false`. It does not grant a different document or bypass either
ownership tag. The [current guide](https://docs.aws.amazon.com/systems-manager/latest/userguide/getting-started-sessiondocumentaccesscheck.html)
also requires explicit permission for the default shell document, which this
builder policy does not grant.

Session resume, termination and OpenDataChannel retain
`ssm:resourceTag/aws:ssmmessages:session-id == ${aws:userid}`. Both the SSM and
[message gateway](https://docs.aws.amazon.com/service-authorization/latest/reference/list_amazonmessagegatewayservice.html)
references support this AWS-supplied caller identity tag. Changing it to a global
tag key or guessing a session ARN prefix would not preserve the same contract.

Offline authorization cases render the actual Terraform policy and cover absent,
true and false document-check contexts, missing/wrong caller or project tags,
other documents, another account/region and another caller's sessions. These
cases validate the policy's conditions; they do not discover which context keys
SSM supplied for a particular denied live request. The canonical image build is
the live acceptance check.

## Typed image attributes

Amazon plugin 1.3.10 sends the typed `Description` and `ImdsSupport` objects
without setting the separate SDK `Attribute` property. That does not mean the
authorization context omits `ec2:Attribute`: a decoded EC2 request with
`Description.Value` supplied both `ec2:Attribute/Description` and the normalized
`ec2:Attribute=Description`. Its exact description values are:

- Base: `Clean Dev Box Linux base, source ${var.source_revision}`, where the
  template validates `source_revision` as 40 lowercase hexadecimal characters.
- Crew: `Pinned Crew profile on approved private Dev Box base`.

The description grant matches the fixed Crew string and the base prefix followed
by exactly 40 characters (`?` in IAM `StringLike`); source validation supplies the
hexadecimal constraint. It does not claim to bind the suffix to a particular
commit in IAM. Both grants require the current builder/caller ownership tags.
The IMDS grant permits only the typed value `v2.0`.

The [EC2 attribute-key guide](https://docs.aws.amazon.com/AWSEC2/latest/UserGuide/iam-policies-for-amazon-ec2.html#attribute-key)
documents both typed `ec2:Attribute/Description` / `ec2:Attribute/ImdsSupport`
and `ec2:Attribute`. Each grant requires its typed value, and uses
`StringEqualsIfExists` so a present selector must equal `Description` or
`ImdsSupport`, respectively. Requiring the selector to be absent rejects the
observed valid typed request. The optional selector cannot grant access by
itself: the typed value and both ownership tags remain mandatory. Each grant
also requires the other supported typed field to be absent using `Null`, so
mixed Description/ImdsSupport requests and mismatched selectors receive no allow.

Complex `LaunchPermission` has no supported attribute condition key; this policy
does not invent one. A standalone sharing request has neither permitted typed
field and receives no allow. For a request that tries to combine a permitted
field with complex sharing, the [ModifyImageAttribute API contract](https://docs.aws.amazon.com/AWSEC2/latest/APIReference/API_ModifyImageAttribute.html)
states **"You can specify only one attribute at a time"**; `Attribute`,
`Description`, `ImdsSupport` and `LaunchPermission` are alternatives. That service
validation prevents such a combined mutation. This is a service-level exclusion,
not a claim that IAM independently detects unsupported complex fields. Offline
checks do not establish the exact live error ordering or code for invalid calls.

## Encryption and cleanup

The build reads the exact source AMI's `RootDeviceName` before **each** Packer
invocation. `launch_block_device_mappings` encrypts that root with the workspace
key and sets delete-on-termination. CreateImage preserves this encryption.
Top-level `encrypt_boot` / `kms_key_id` are deliberately unset: plugin 1.3.10
otherwise makes an extra CopyImage request which cannot atomically tag the copied
snapshots. This path needs no CopyImage, RegisterImage, standalone volume creation,
attach/detach, security-group editing, or snapshot sharing permissions.

Packer can clean up its owned temporary resources in the current build session.
An interrupted build can still leave resources if the process stops before
cleanup or before receiving a created resource ID. Such resources remain an
operator reconciliation obligation; neither a new build session nor this source
change authorizes deleting retained images or another build's resources. Preserve
original platform/foundation state and failed-build evidence for that review.

## References and checks

Request audit: pinned [instance launch](https://github.com/hashicorp/packer-plugin-amazon/blob/v1.3.10/builder/common/step_run_source_instance.go),
[key creation](https://github.com/hashicorp/packer-plugin-amazon/blob/v1.3.10/builder/common/step_key_pair.go),
[CreateImage](https://github.com/hashicorp/packer-plugin-amazon/blob/v1.3.10/builder/ebs/step_create_ami.go),
[copy](https://github.com/hashicorp/packer-plugin-amazon/blob/v1.3.10/builder/common/step_ami_region_copy.go),
and the plugin's [launch-encryption guidance](https://github.com/hashicorp/packer-plugin-amazon/blob/v1.3.10/builder/common/ami_config.go).
Conditions and resource types follow the AWS [EC2](https://docs.aws.amazon.com/service-authorization/latest/reference/list_amazonec2.html)
and [SSM](https://docs.aws.amazon.com/service-authorization/latest/reference/list_awssystemsmanager.html)
authorization references and [SSM caller-owned sessions](https://docs.aws.amazon.com/systems-manager/latest/userguide/getting-started-restrict-access-examples.html).

`terraform test` checks rendered permissions, the inline-policy size limit and
ownership/network/session restrictions, typed attribute keys, mutual exclusion,
and agreement with the actual template descriptions. The representative decoded
description-context fixture reproduces the selector-absence regression without
private identities. Offline image cases also cover IMDS values, optional and
wrong selectors, missing typed values, mixed fields and missing/wrong ownership;
they do not claim a live IMDS mutation has succeeded. Image tests check atomic tag wiring and
execute the build commands with fake AWS/Packer executables to prove both builds
use the authenticated caller and fail before launch on AMI lookup errors. Packer
validation checks the actual pinned plugin schema. These are offline checks;
effective account guardrails, key policy, real image creation and cleanup still
require the authorized canonical build and its retained-health verification.
