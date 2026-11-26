mock_provider "aws" {
  mock_resource "aws_iam_role" {
    defaults = { arn = "arn:aws:iam::000000000000:role/example-build" }
  }
  mock_resource "aws_iam_instance_profile" {
    defaults = { arn = "arn:aws:iam::000000000000:instance-profile/example-build" }
  }
  mock_resource "aws_kms_key" {
    defaults = { arn = "arn:aws:kms:us-east-1:000000000000:key/00000000-0000-0000-0000-000000000000" }
  }
  mock_data "aws_prefix_list" {
    defaults = { id = "pl-0123456789abcdef0" }
  }
}

variables {
  account_id          = "000000000000"
  region              = "us-east-1"
  environment         = "example"
  vpc_id              = "vpc-0123456789abcdef0"
  vpc_cidr_block      = "10.0.0.0/16"
  endpoint_subnet_ids = ["subnet-0123456789abcdef0", "subnet-0123456789abcdef1"]
  build_subnet_id     = "subnet-0123456789abcdef0"
  state_bucket        = "adp-terraform-state-000000000000"
}

run "endpoints_key_and_builder" {
  command = apply

  assert {
    condition     = length(aws_vpc_endpoint.ssm) == 3 && alltrue([for endpoint in aws_vpc_endpoint.ssm : endpoint.private_dns_enabled && endpoint.vpc_endpoint_type == "Interface"])
    error_message = "ssm, ssmmessages and ec2messages interface endpoints with private DNS are required for Session Manager without NAT."
  }
  assert {
    condition     = aws_vpc_security_group_ingress_rule.endpoints_https[0].cidr_ipv4 == var.vpc_cidr_block && aws_vpc_security_group_ingress_rule.endpoints_https[0].from_port == 443
    error_message = "The endpoints accept HTTPS from the platform VPC only."
  }
  assert {
    condition     = aws_kms_key.workspace.enable_key_rotation && aws_kms_alias.workspace.name == "alias/adp-example-dev-box-workspace"
    error_message = "The workspace key rotates and has a stable alias."
  }
  assert {
    condition     = aws_codebuild_project.image[0].name == "adp-example-dev-box-image" && aws_codebuild_project.image[0].source[0].buildspec == "modules/user-services/dev-box/image/buildspec.yml" && !aws_codebuild_project.image[0].environment[0].privileged_mode
    error_message = "The image project runs the module buildspec without Docker privileges."
  }
  assert {
    condition     = aws_vpc_security_group_egress_rule.image_builder_ssm[0].referenced_security_group_id == aws_security_group.endpoints[0].id
    error_message = "The build instance reaches the SSM endpoints."
  }
  assert {
    condition     = aws_vpc_security_group_egress_rule.image_builder_s3[0].prefix_list_id == "pl-0123456789abcdef0" && aws_vpc_security_group_egress_rule.image_builder_s3[0].from_port == 443 && aws_vpc_security_group_egress_rule.image_builder_s3[0].to_port == 443 && aws_vpc_security_group_egress_rule.image_builder_s3[0].ip_protocol == "tcp"
    error_message = "The build instance's only other egress is HTTPS to the S3 gateway endpoint prefix list (Crew bundle fetch)."
  }
  assert {
    condition     = length([for statement in jsondecode(aws_iam_role_policy.image_builder_instance_inputs[0].policy).Statement : statement if statement.Sid == "ReadCrewBundleInputs" && statement.Action[0] == "s3:GetObject" && statement.Resource == "arn:aws:s3:::adp-terraform-state-000000000000/dev-box/image-inputs/*"]) == 1 && length(jsondecode(aws_iam_role_policy.image_builder_instance_inputs[0].policy).Statement) == 1
    error_message = "The build instance may read only the digest-addressed Crew bundle inputs."
  }
  assert {
    condition     = length([for statement in jsondecode(aws_iam_role_policy.image_builder[0].policy).Statement : statement if statement.Sid == "PublishImageIdentity" && length(statement.Resource) == 7]) == 1
    error_message = "CodeBuild may publish only the five image identity parameters and the two Crew bundle parameters."
  }
  assert {
    condition     = length([for statement in jsondecode(aws_iam_role_policy.image_builder[0].policy).Statement : statement if statement.Sid == "PublishCrewBundleInputs" && statement.Action[0] == "s3:PutObject" && statement.Resource == "arn:aws:s3:::adp-terraform-state-000000000000/dev-box/image-inputs/*"]) == 1
    error_message = "The bundle build may write only under the digest-addressed image-inputs prefix."
  }
  assert {
    condition     = aws_ssm_parameter.ssm_endpoint_security_group_id.value == aws_security_group.endpoints[0].id && aws_ssm_parameter.kms_key_arn.name == "/adp/example/dev-box/kms-key-arn"
    error_message = "The foundation stack reads the endpoint group and key from SSM."
  }
  assert {
    condition     = length(aws_iam_role_policy.image_builder[0].policy) <= 10240
    error_message = "The fully rendered inline build policy must fit IAM's 10240-character role limit."
  }
  assert {
    condition = alltrue([
      for statement in jsondecode(aws_iam_role_policy.image_builder[0].policy).Statement :
      alltrue([for action in statement.Action : startswith(action, "ec2:Describe")])
      if try(statement.Resource == "*", false)
    ])
    error_message = "Only EC2 discovery may use a wildcard resource; no EC2 mutation or SSM session may do so."
  }
  assert {
    condition = length(setintersection(toset(flatten([
      for statement in jsondecode(aws_iam_role_policy.image_builder[0].policy).Statement : statement.Action
      ])), toset([
      "ec2:CopyImage", "ec2:RegisterImage", "ec2:CreateVolume", "ec2:AttachVolume", "ec2:DetachVolume",
      "ec2:ModifySnapshotAttribute", "ec2:ModifyInstanceAttribute", "ec2:AuthorizeSecurityGroupIngress", "ec2:DeleteTags",
    ]))) == 0
    error_message = "The fixed amazon-ebs build must not gain copy, sharing, network mutation, arbitrary volume or ownership-removal permissions."
  }
  assert {
    condition = alltrue([
      for statement in jsondecode(aws_iam_role_policy.image_builder[0].policy).Statement :
      try(statement.Condition.StringEquals["aws:ResourceTag/adp:builder-caller"] == "$${aws:userid}" && statement.Condition.StringEquals["aws:ResourceTag/adp:image-builder"] == "adp-example-dev-box-image", false)
      if length(setintersection(toset(statement.Action), toset([
        "ec2:StopInstances", "ec2:TerminateInstances", "ec2:DeleteKeyPair", "ec2:DeleteSnapshot",
        "ec2:DeleteVolume", "ec2:DeregisterImage", "ec2:ModifyInstanceAttribute", "ec2:ModifyImageAttribute",
      ]))) > 0
    ])
    error_message = "Every lifecycle mutation must require both this builder and the current authenticated caller; missing or another caller's tags must not pass."
  }
  assert {
    condition = alltrue([
      for statement in jsondecode(aws_iam_role_policy.image_builder[0].policy).Statement :
      try(statement.Condition.StringEquals["aws:RequestTag/adp:builder-caller"] == "$${aws:userid}" && statement.Condition.StringEquals["aws:RequestTag/adp:image-builder"] == "adp-example-dev-box-image", false)
      if contains(["LaunchBuilderInstance", "LaunchBuilderVolumes", "LaunchPrivateBuilderInterface", "CreateBuilderKey", "CreateBuilderImageAndSnapshots", "AtomicBuilderTags"], statement.Sid)
    ])
    error_message = "New instances, ENIs, volumes, keys, AMIs and snapshots must have caller ownership in the creation request, before cleanup can run."
  }
  assert {
    condition = one([
      for statement in jsondecode(aws_iam_role_policy.image_builder[0].policy).Statement :
      toset(statement.Resource) == toset([
        "arn:aws:ec2:us-east-1::image/*", "arn:aws:ec2:us-east-1::snapshot/*",
        "arn:aws:ec2:us-east-1:000000000000:subnet/subnet-0123456789abcdef0",
        "arn:aws:ec2:us-east-1:000000000000:security-group/${aws_security_group.image_builder[0].id}",
      ]) if statement.Sid == "LaunchImageAndNetwork"
    ])
    error_message = "Input images/snapshots are launch-only; network access is limited to the exact builder subnet and security group."
  }
  assert {
    condition = one([
      for statement in jsondecode(aws_iam_role_policy.image_builder[0].policy).Statement :
      statement.Condition.StringEquals["ec2:InstanceType"] == "t3.small" &&
      statement.Condition.StringEquals["ec2:InstanceProfile"] == aws_iam_instance_profile.image_builder_instance[0].arn &&
      statement.Condition.StringEquals["ec2:MetadataHttpTokens"] == "required"
      if statement.Sid == "LaunchBuilderInstance"
      ]) && one([
      for statement in jsondecode(aws_iam_role_policy.image_builder[0].policy).Statement :
      statement.Condition.Bool["ec2:AssociatePublicIpAddress"] == "false" &&
      statement.Condition.StringEquals["ec2:Subnet"] == "arn:aws:ec2:us-east-1:000000000000:subnet/subnet-0123456789abcdef0"
      if statement.Sid == "LaunchPrivateBuilderInterface"
      ]) && one([
      for statement in jsondecode(aws_iam_role_policy.image_builder[0].policy).Statement :
      statement.Condition.Bool["ec2:Encrypted"] == "true" if statement.Sid == "LaunchBuilderVolumes"
    ])
    error_message = "The launch must remain small, private, encrypted, IMDSv2-only and use the exact build instance profile."
  }
  assert {
    condition = one([
      for statement in jsondecode(aws_iam_role_policy.image_builder[0].policy).Statement :
      toset(statement.Condition.StringEquals["ec2:CreateAction"]) == toset(["RunInstances", "CreateKeyPair", "CreateImage"])
      if statement.Sid == "AtomicBuilderTags"
      ]) && one([
      for statement in jsondecode(aws_iam_role_policy.image_builder[0].policy).Statement :
      statement.Condition.StringEquals["aws:RequestTag/adp:builder-caller"] == "$${aws:userid}" &&
      statement.Condition.StringEquals["aws:ResourceTag/adp:builder-caller"] == "$${aws:userid}" &&
      statement.Condition.StringEquals["aws:RequestTag/adp:image-builder"] == statement.Condition.StringEquals["aws:ResourceTag/adp:image-builder"]
      if statement.Sid == "RetagBuilderResources"
    ])
    error_message = "Tag-on-create authorization must not permit standalone ownership claims; later tagging must preserve already-owned caller and builder tags."
  }
  assert {
    condition = toset([
      for statement in jsondecode(aws_iam_role_policy.image_builder[0].policy).Statement : statement.Sid
      if contains(statement.Action, "ec2:ModifyImageAttribute")
    ]) == toset(["BuilderImageDescription", "BuilderImageImdsSupport"])
    error_message = "Only the two typed AMI field requests used by the pinned Packer plugin may be authorized."
  }
  assert {
    condition = one([
      for statement in jsondecode(aws_iam_role_policy.image_builder[0].policy).Statement :
      toset(statement.Condition.StringLike["ec2:Attribute/Description"]) == toset([
        "Clean Dev Box Linux base, source ${join("", [for index in range(40) : "?"])}",
        "Pinned Crew profile on approved private Dev Box base",
      ]) &&
      statement.Condition.Null["ec2:Attribute"] == "true" &&
      statement.Condition.Null["ec2:Attribute/ImdsSupport"] == "true"
      if statement.Sid == "BuilderImageDescription"
      ]) && one([
      for statement in jsondecode(aws_iam_role_policy.image_builder[0].policy).Statement :
      statement.Condition.StringEquals["ec2:Attribute/ImdsSupport"] == "v2.0" &&
      statement.Condition.Null["ec2:Attribute"] == "true" &&
      statement.Condition.Null["ec2:Attribute/Description"] == "true"
      if statement.Sid == "BuilderImageImdsSupport"
    ])
    error_message = "Typed Description/ImdsSupport keys must match Packer values and reject mixed typed fields or primitive selectors; the primitive ec2:Attribute key cannot authorize typed requests."
  }
  assert {
    condition = (
      regex("ami_description[[:space:]]*=[[:space:]]*\"([^\"]+)\"", file("${path.module}/../../image/base.pkr.hcl"))[0] == "Clean Dev Box Linux base, source $${var.source_revision}" &&
      regex("ami_description[[:space:]]*=[[:space:]]*\"([^\"]+)\"", file("${path.module}/../../image/crew.pkr.hcl"))[0] == "Pinned Crew profile on approved private Dev Box base" &&
      alltrue([for template in ["base", "crew"] :
        regex("imds_support[[:space:]]*=[[:space:]]*\"([^\"]+)\"", file("${path.module}/../../image/${template}.pkr.hcl"))[0] == "v2.0" &&
        strcontains(file("${path.module}/../../image/${template}.pkr.hcl"), "regex(\"^[0-9a-f]{40}$\", var.source_revision)") &&
        !can(regex("(?m)^[[:space:]]*ena_support[[:space:]]*=", file("${path.module}/../../image/${template}.pkr.hcl")))
      ])
    )
    error_message = "Template description, revision, IMDS or ENA changes must update the matching IAM grants before a build can be released."
  }
  assert {
    condition = one([
      for statement in jsondecode(aws_iam_role_policy.image_builder[0].policy).Statement :
      statement.Resource == "arn:aws:ec2:us-east-1:000000000000:instance/*" &&
      statement.Condition.StringEquals["ssm:resourceTag/adp:builder-caller"] == "$${aws:userid}" &&
      statement.Condition.StringEquals["ssm:resourceTag/adp:image-builder"] == "adp-example-dev-box-image" &&
      statement.Condition.BoolIfExists["ssm:SessionDocumentAccessCheck"] == "true"
      if statement.Sid == "SessionManagerBuilder"
      ]) && one([
      for statement in jsondecode(aws_iam_role_policy.image_builder[0].policy).Statement :
      statement.Resource == "arn:aws:ssm:us-east-1::document/AWS-StartPortForwardingSession" &&
      statement.Condition.BoolIfExists["ssm:SessionDocumentAccessCheck"] == "true"
      if statement.Sid == "SessionManagerForwardingDocument"
      ]) && one([
      for statement in jsondecode(aws_iam_role_policy.image_builder[0].policy).Statement :
      statement.Resource == "arn:aws:ssm:us-east-1:000000000000:session/*" &&
      statement.Condition.StringEquals["ssm:resourceTag/aws:ssmmessages:session-id"] == "$${aws:userid}"
      if statement.Sid == "SessionManagerOwnSessions"
    ])
    error_message = "Session Manager must use the exact forwarding document, caller-owned build instances and only sessions started by this STS caller."
  }
  assert {
    condition = alltrue([
      for statement in jsondecode(aws_iam_role_policy.image_builder[0].policy).Statement :
      try(statement.Condition.BoolIfExists["ssm:SessionDocumentAccessCheck"] == "true" &&
      !can(statement.Condition.Bool["ssm:SessionDocumentAccessCheck"]), false)
      if contains(statement.Action, "ssm:StartSession")
    ])
    error_message = "Every StartSession allow must check document access without requiring the optional context key to exist."
  }
  assert {
    condition = one([
      for statement in jsondecode(aws_iam_role_policy.image_builder[0].policy).Statement :
      statement.Resource == aws_iam_role.image_builder_instance[0].arn &&
      statement.Condition.StringEquals["iam:PassedToService"] == "ec2.amazonaws.com"
      if contains(statement.Action, "iam:PassRole")
    ])
    error_message = "PassRole must require EC2 and the exact generated build instance role."
  }

}

run "existing_endpoints_without_builder" {
  command = apply
  variables {
    create_ssm_endpoints                    = false
    existing_ssm_endpoint_security_group_id = "sg-22222222222222222"
    image_builder_enabled                   = false
  }

  assert {
    condition     = length(aws_vpc_endpoint.ssm) == 0 && aws_ssm_parameter.ssm_endpoint_security_group_id.value == "sg-22222222222222222"
    error_message = "An existing endpoint group is handed through unchanged."
  }
  assert {
    condition     = length(aws_codebuild_project.image) == 0 && aws_ssm_parameter.image_builder_project.value == " " && length(aws_vpc_security_group_egress_rule.image_builder_s3) == 0 && length(aws_iam_role_policy.image_builder_instance_inputs) == 0
    error_message = "The image builder is optional, including its S3 egress and bundle read grant."
  }
}
