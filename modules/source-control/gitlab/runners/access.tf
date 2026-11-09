variable "deployment_role_arn" {
  description = "Optional existing protected GitLab deployment role; bind namespace-only EKS administration after creating the inert namespaces."
  type        = string
  default     = null
  validation {
    condition = var.deployment_role_arn == null ? true : can(regex(
      "^arn:aws:iam::[0-9]{12}:role/adp-${var.environment}-gitlab-trusted-deployment$", var.deployment_role_arn
    ))
    error_message = "Bind the existing dedicated GitLab deployment role in this environment."
  }
}

variable "qualification_deployment_access" {
  description = "Optional two run-owned fixture namespaces added by the original EKS access owner. Remove after fixture cleanup; never set in the fixture backend."
  type = object({
    run_id          = string
    parent_group_id = string
    group_ids       = set(string)
  })
  default = null
  validation {
    condition = var.qualification_deployment_access == null ? true : (
      can(regex("^[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}$", var.qualification_deployment_access.run_id)) &&
      can(regex("^[1-9][0-9]*$", var.qualification_deployment_access.parent_group_id)) &&
      length(var.qualification_deployment_access.group_ids) == 2 &&
      alltrue([for id in var.qualification_deployment_access.group_ids : can(regex("^[1-9][0-9]*$", id))]) &&
      !contains(var.qualification_deployment_access.group_ids, var.qualification_deployment_access.parent_group_id)
    )
    error_message = "Bind one retained qualification UUID, its parent and exactly two distinct numeric child groups."
  }
}

locals {
  qualification_deployment_namespaces = var.qualification_deployment_access == null ? [] : [
    for id in var.qualification_deployment_access.group_ids : "gitlab-runner-${id}"
  ]
}

resource "terraform_data" "qualification_deployment_access" {
  count = var.qualification_deployment_access == null ? 0 : 1
  input = var.qualification_deployment_access
  lifecycle {
    precondition {
      condition = (
        var.qualification_run_id == null && var.deployment_role_arn != null &&
        length(setintersection(toset(keys(var.groups)), var.qualification_deployment_access.group_ids)) == 0
      )
      error_message = "Only the original product backend may extend its EKS access association to separate fixture groups."
    }
  }
}

resource "aws_eks_access_entry" "deployment" {
  count         = var.deployment_role_arn == null ? 0 : 1
  cluster_name  = data.terraform_remote_state.platform.outputs.eks_cluster_name
  principal_arn = var.deployment_role_arn
  type          = "STANDARD"
  tags          = { Component = "gitlab-runners", Environment = var.environment }
  lifecycle {
    precondition {
      condition     = split(":", var.deployment_role_arn)[4] == data.aws_caller_identity.current.account_id
      error_message = "The protected deployment role must belong to the runner account."
    }
  }
}

resource "aws_eks_access_policy_association" "deployment" {
  count         = var.deployment_role_arn == null ? 0 : 1
  cluster_name  = aws_eks_access_entry.deployment[0].cluster_name
  principal_arn = aws_eks_access_entry.deployment[0].principal_arn
  policy_arn    = "arn:aws:eks::aws:cluster-access-policy/AmazonEKSAdminPolicy"
  access_scope {
    type       = "namespace"
    namespaces = sort(concat([for group in local.group_bindings : group.manager_namespace], local.qualification_deployment_namespaces))
  }
  depends_on = [kubernetes_namespace_v1.manager, terraform_data.qualification_deployment_access]
}
