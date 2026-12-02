variable "qualification_run_id" {
  description = "Optional private qualification run UUID. Use a separate run-owned backend and newly created groups; never change this on a product stack."
  type        = string
  default     = null
  validation {
    condition     = var.qualification_run_id == null ? true : can(regex("^[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}$", var.qualification_run_id))
    error_message = "Qualification requires its retained lowercase run UUID."
  }
}

variable "qualification_parent" {
  description = "Verified retained qualification parent from the original runner backend; required only for new fixture stacks."
  type        = object({ group_id = string, tenant_id = string })
  default     = null
  validation {
    condition = var.qualification_parent == null ? true : (
      can(regex("^[1-9][0-9]*$", var.qualification_parent.group_id)) &&
      can(regex("^gitlab-runner-qualification/[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}/[ab]$", var.qualification_parent.tenant_id))
    )
    error_message = "Select the exact numeric group and canonical qualification tenant owned by the retained runner backend."
  }
}

data "terraform_remote_state" "qualification_owner" {
  count   = var.qualification_run_id == null ? 0 : 1
  backend = "s3"
  config = {
    bucket = var.platform_state.bucket
    key    = "${var.environment}/modules/gitlab-runners/terraform.tfstate"
    region = var.aws_region
  }
}

locals {
  qualification_suffix = var.qualification_run_id == null ? "" : "-q-${substr(replace(var.qualification_run_id, "-", ""), 0, 16)}"
  qualification_tags   = var.qualification_run_id == null ? {} : { QualificationRunId = var.qualification_run_id }
}

resource "terraform_data" "qualification_scope" {
  count = var.qualification_run_id == null ? 0 : 1
  input = var.qualification_run_id
  lifecycle {
    precondition {
      condition = (
        var.deployment_role_arn == null && var.qualification_parent != null &&
        var.platform_state.bucket == "adp-terraform-state-${data.aws_caller_identity.current.account_id}" &&
        try(data.terraform_remote_state.qualification_owner[0].outputs.group_tenant_bindings[var.qualification_parent.group_id].tenant_id == var.qualification_parent.tenant_id, false) &&
        length(setintersection(toset(keys(var.groups)), toset(keys(try(data.terraform_remote_state.qualification_owner[0].outputs.group_tenant_bindings, {}))))) == 0
      )
      error_message = "The qualification backend owns only new fixture groups. Bind its verified parent from the original runner state and preserve all retained groups and the existing EKS access entry."
    }
  }
}
