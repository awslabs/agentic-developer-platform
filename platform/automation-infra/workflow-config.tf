# Additive migration of non-secret workflow values from GitHub to AWS.
# OIDC subjects, role trust and native deployment approval remain unchanged.
variable "superplane_workflow_values" {
  type    = map(map(string))
  default = {}
  validation {
    condition     = alltrue([for key in keys(var.superplane_workflow_values) : contains(["superplane-build", "superplane-deploy", "superplane-infra"], key)])
    error_message = "Use only the existing Superplane build, deployment and infrastructure profiles."
  }
}
module "superplane_workflow_config" {
  source      = "../../modules/domain-apps/superplane/infra/automation/workflow-config"
  environment = var.environment
  aws_region  = var.aws_region
  account_id  = data.aws_caller_identity.current.account_id
  repository  = var.repository
  configurations = { for key, values in var.superplane_workflow_values : key => {
    role_arn = "arn:aws:iam::${data.aws_caller_identity.current.account_id}:role/${var.name_prefix}-${lookup({ superplane-build = "trusted-build", superplane-deploy = "skypilot-trusted-deployment", superplane-infra = "trusted-deployment" }, key)}"
    values   = values
  } }
}
variable "checks_workflow_values" {
  type        = map(string)
  default     = null
  description = "Null retains the old configuration source; an explicit map installs AWS-owned check settings."
  validation {
    condition     = var.checks_workflow_values == null ? true : alltrue([for key in keys(var.checks_workflow_values) : contains(["ADP_SMOKE_REFRESH_TOKEN_ARN", "ADP_PRODUCT_SMOKE_FIXTURE_ARN"], key)])
    error_message = "Only non-secret smoke credential/fixture references may be supplied."
  }
}
resource "aws_ssm_parameter" "checks_workflow_config" {
  count       = var.checks_workflow_values == null ? 0 : 1
  name        = "/adp/${var.environment}/automation/workflow-config/checks"
  description = "Non-secret configuration for the existing checks OIDC workflow."
  type        = "String"
  value = jsonencode({
    schema_version = 1
    profile        = "checks"
    environment    = var.environment
    account_id     = data.aws_caller_identity.current.account_id
    region         = var.aws_region
    repository     = var.repository
    role_arn       = "arn:aws:iam::${data.aws_caller_identity.current.account_id}:role/${var.name_prefix}-trusted-checks"
    values         = var.checks_workflow_values
  })
}
resource "aws_iam_role_policy" "checks_workflow_config_read" {
  count = var.checks_workflow_values == null ? 0 : 1
  name  = "checks-workflow-config-read"
  role  = "${var.name_prefix}-trusted-checks"
  policy = jsonencode({ Version = "2012-10-17", Statement = [{
    Effect = "Allow", Action = ["ssm:GetParameter"], Resource = aws_ssm_parameter.checks_workflow_config[0].arn
  }] })
}
