variable "enable_insights_release_read" {
  type        = bool
  default     = false
  description = "Install reviewed get-only RBAC for the existing Insights namespace and release prerequisites. Requires the cluster bootstrap operator."
}
variable "insights_collector_cell_id" {
  type    = string
  default = ""
}
variable "insights_gateway_workload" {
  type        = string
  default     = ""
  description = "Exact existing Gateway namespace/deployment; no default target is inferred."
}

data "aws_eks_cluster" "insights_bootstrap" {
  # Retain provider connectivity while removing optional RBAC. Remove RBAC
  # before disabling the deployment identity (see the bootstrap runbook).
  count = var.enable_insights_deployment || var.enable_insights_release_read ? 1 : 0
  name  = var.cluster_name
  lifecycle {
    precondition {
      condition     = !var.enable_insights_release_read || var.enable_insights_deployment
      error_message = "Prerequisite reads require the Insights deployment identity and its EKS group binding."
    }
  }
}

provider "kubernetes" {
  alias                  = "insights_bootstrap"
  host                   = try(data.aws_eks_cluster.insights_bootstrap[0].endpoint, null)
  cluster_ca_certificate = try(base64decode(data.aws_eks_cluster.insights_bootstrap[0].certificate_authority[0].data), null)
  exec {
    api_version = "client.authentication.k8s.io/v1beta1"
    command     = "aws"
    args        = ["eks", "get-token", "--cluster-name", var.cluster_name, "--region", var.aws_region]
  }
}

module "insights_release_read" {
  count     = var.enable_insights_release_read ? 1 : 0
  source    = "../../modules/insights/bootstrap/release-read"
  providers = { kubernetes = kubernetes.insights_bootstrap }

  collector_cell_id = var.insights_collector_cell_id
  gateway_workload  = var.insights_gateway_workload
  depends_on        = [module.insights_bootstrap]
}
