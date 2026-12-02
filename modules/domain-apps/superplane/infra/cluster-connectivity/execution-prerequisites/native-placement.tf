# Native SkyPilot chooses AWS regions/images/networks. This optional policy adds
# no VPC, subnet, node role or GPU, and leaves installed regional bindings intact.
variable "aws_native_placement" {
  description = "Enable native SkyPilot AWS placement using an existing global node profile and public image publishers."
  type = object({
    product_role_name         = string
    node_role_arn             = string
    node_instance_profile_arn = string
    image_owner_ids           = set(string)
  })
  default = null
  validation {
    condition = var.aws_native_placement == null ? true : (
      can(regex("^ADP-Agent-[A-Za-z0-9+=,.@_-]+$", var.aws_native_placement.product_role_name)) &&
      can(regex("^arn:aws:iam::[0-9]{12}:role/[A-Za-z0-9+=,.@_/-]+$", var.aws_native_placement.node_role_arn)) &&
      can(regex("^arn:aws:iam::[0-9]{12}:instance-profile/[A-Za-z0-9+=,.@_/-]+$", var.aws_native_placement.node_instance_profile_arn)) &&
      length(var.aws_native_placement.image_owner_ids) > 0 &&
      length(var.aws_native_placement.image_owner_ids) <= 8 &&
      alltrue([for owner in var.aws_native_placement.image_owner_ids : can(regex("^[0-9]{12}$", owner))])
    )
    error_message = "Native placement requires an existing ADP product role, exact node role/profile and explicit public image publishers."
  }
}

resource "aws_iam_policy" "native_placement" {
  count = var.aws_native_placement == null ? 0 : 1
  name  = "adp-superplane-${var.connection_name}-native-aws"
  policy = jsonencode(jsondecode(templatefile("${path.module}/native-placement-policy.json.tftpl", {
    account_id       = var.account_id
    node_profile_arn = var.aws_native_placement.node_instance_profile_arn
    node_role_arn    = var.aws_native_placement.node_role_arn
    image_owner_ids  = jsonencode(sort(tolist(var.aws_native_placement.image_owner_ids)))
  })))
  lifecycle {
    precondition {
      condition = (
        startswith(var.aws_native_placement.node_role_arn, "arn:aws:iam::${var.account_id}:role/") &&
        startswith(var.aws_native_placement.node_instance_profile_arn, "arn:aws:iam::${var.account_id}:instance-profile/")
      )
      error_message = "Native node role and profile must belong to the connected AWS account."
    }
  }
}

resource "aws_iam_role_policy_attachment" "native_placement" {
  count      = var.aws_native_placement == null ? 0 : 1
  role       = var.aws_native_placement.product_role_name
  policy_arn = aws_iam_policy.native_placement[0].arn
}

output "aws_native_placement_binding" {
  description = "Native execution identity only; SkyPilot discovers region, image and network."
  value = var.aws_native_placement == null ? null : {
    account_id           = var.account_id
    product_role_name    = var.aws_native_placement.product_role_name
    instance_profile_arn = var.aws_native_placement.node_instance_profile_arn
    node_role_arn        = var.aws_native_placement.node_role_arn
    image_owner_ids      = sort(tolist(var.aws_native_placement.image_owner_ids))
  }
}
