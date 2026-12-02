# Conditional If-Match writes require read access to the same progress object.
# This optional grant is separate from the seven original builder prerequisites.
variable "enable_paid_progress_read" {
  type    = bool
  default = false
}
resource "aws_iam_role_policy" "paid_progress_read" {
  count = var.enabled && var.enable_paid_progress_read ? 1 : 0
  name  = "superplane-paid-build-progress-read"
  role  = var.dispatcher_role_name
  policy = jsonencode({ Version = "2012-10-17", Statement = [{
    Sid      = "ReadPaidBuildProgressForConditionalWrite"
    Effect   = "Allow"
    Action   = ["s3:GetObject"]
    Resource = ["arn:aws:s3:::${local.bucket}/superplane/releases/paid-worker/dispatch/*/child.json"]
  }] })
}
