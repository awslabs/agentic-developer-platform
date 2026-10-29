variable "environment" { type = string }
variable "gateway_role_name" { type = string }
data "aws_partition" "current" {}
locals {
  prefix   = "arn:${data.aws_partition.current.partition}"
  services = ["security", "devops", "transform", "well_architected", "finops"]
}
# One managed attachment avoids consuming five inline policy slots in gateway.
resource "aws_iam_policy" "gateway_transport" {
  name = "adp-${var.environment}-l5-transport"
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Effect   = "Allow"
        Action   = ["sqs:SendMessage"]
        Resource = [for service in local.services : "${local.prefix}:sqs:${var.aws_region}:${var.aws_account_id}:adp-${var.environment}-l5${service == "security" ? "" : "-${replace(service, "_", "-")}"}-work"]
      },
      {
        Effect   = "Allow"
        Action   = ["ssm:GetParameter"]
        Resource = [for service in local.services : "${local.prefix}:ssm:${var.aws_region}:${var.aws_account_id}:parameter/adp/${var.environment}/l5-services/${service}/work-queue-url"]
      }
    ]
  })
}
resource "aws_iam_role_policy_attachment" "gateway_transport" {
  role       = var.gateway_role_name
  policy_arn = aws_iam_policy.gateway_transport.arn
}
output "gateway_transport_policy_arn" { value = aws_iam_policy.gateway_transport.arn }
