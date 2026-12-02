# AWS compute uses an empty EC2 role. The existing SSM activation identity owns
# EKS joining; sharing its role with EC2 would change that trust boundary.
resource "aws_iam_role" "aws_native_node" {
  count = var.aws_native_placement == null ? 0 : 1
  name  = "${var.name_prefix}-aws-spot-node"
  assume_role_policy = jsonencode({
    Version   = "2012-10-17"
    Statement = [{ Effect = "Allow", Principal = { Service = "ec2.amazonaws.com" }, Action = "sts:AssumeRole" }]
  })
  tags = local.tags
  lifecycle {
    precondition {
      condition = try(
        var.hybrid_execution.product_role_name == var.aws_native_placement.product_role_name &&
        var.aws_native_placement.node_role_arn == "arn:aws:iam::${var.account_id}:role/${var.name_prefix}-aws-spot-node" &&
        var.aws_native_placement.node_instance_profile_arn == "arn:aws:iam::${var.account_id}:instance-profile/${var.name_prefix}-aws-spot-node",
        false
      )
      error_message = "Native AWS compute must use this installation's empty EC2 role/profile and existing hybrid Product identity."
    }
  }
}

resource "aws_iam_instance_profile" "aws_native_node" {
  count = var.aws_native_placement == null ? 0 : 1
  name  = aws_iam_role.aws_native_node[0].name
  role  = aws_iam_role.aws_native_node[0].name
  tags  = local.tags
}
