variable "environment" {
  type        = string
  description = "Environment containing the operator-registered group runners."

  validation {
    condition     = can(regex("^[a-z][a-z0-9-]{0,31}$", var.environment))
    error_message = "Environment must be a lowercase, DNS-safe name."
  }
}

variable "groups" {
  description = "Verified tenant-parent group bindings from the isolated registrar; no token values."
  type = map(object({
    tenant_id        = string
    path             = string
    tags             = list(string)
    access_level     = string
    token_secret_arn = string
  }))

  validation {
    condition = length(var.groups) > 0 && alltrue([
      for group_id, group in var.groups :
      can(regex("^[1-9][0-9]*$", group_id)) &&
      length(group.tenant_id) > 0 && length(group.tenant_id) <= 256 &&
      group.path == "tenant-${substr(sha256(group.tenant_id), 0, 24)}" &&
      length(group.tags) > 0 && length(group.tags) == length(distinct(group.tags)) &&
      contains(group.tags, "adp-group-${group_id}") &&
      alltrue([for tag in group.tags :
        can(regex("^[A-Za-z0-9_-]{1,64}$", tag)) &&
        (!startswith(tag, "adp-group-") || tag == "adp-group-${group_id}")
      ]) &&
      contains(["not_protected", "ref_protected"], group.access_level) &&
      can(regex("^arn:aws(-us-gov|-cn)?:secretsmanager:[a-z0-9-]+:[0-9]{12}:secret:adp/${var.environment}/gitlab-runner/${group_id}-[A-Za-z0-9]{6}$", group.token_secret_arn))
    ])
    error_message = "Each group needs a numeric ID, the canonical tenant path and tag, a registrar-supported access level and its exact environment/group secret ARN."
  }
}

variable "aws_region" {
  type        = string
  description = "Region of the platform cluster and GitLab discovery parameters."

  validation {
    condition     = can(regex("^[a-z]{2}(-gov)?-[a-z]+-[1-9][0-9]*$", var.aws_region))
    error_message = "Use an AWS region name."
  }
}

variable "platform_state" {
  description = "Read-only location of the existing platform state; not a dependency on GitLab instance state."
  type = object({
    bucket = string
    key    = string
    region = string
  })

  validation {
    condition     = var.platform_state.bucket != "" && var.platform_state.key == "${var.environment}/platform/terraform.tfstate" && var.platform_state.region == var.aws_region
    error_message = "Platform state must use the selected environment and AWS region."
  }
}

variable "gitlab_private_zone" {
  type        = string
  description = "Private certificate DNS zone; the runner URL must remain inside it."

  validation {
    condition     = can(regex("^([a-z0-9]([a-z0-9-]*[a-z0-9])?\\.)+[a-z0-9]([a-z0-9-]*[a-z0-9])?$", var.gitlab_private_zone))
    error_message = "Use a lowercase DNS zone without a trailing dot."
  }
}
