# EKS preparation for strict network policy from Pod startup. Other Kubernetes
# providers must supply equivalently isolated capacity carrying this selector.
# No IAM role or policy is created: use the deployment's existing node role.
variable "product_parser_nodes" {
  type = object({
    node_role_name     = string
    subnet_ids         = list(string)
    security_group_ids = list(string)
  })
  default = null
  validation {
    condition = var.product_parser_nodes == null ? true : (
      length(var.product_parser_nodes.subnet_ids) > 0 &&
      length(var.product_parser_nodes.security_group_ids) > 0 &&
      length(var.product_parser_nodes.node_role_name) > 0
    )
    error_message = "Select the existing node role, private subnets and node security groups."
  }
}

resource "kubernetes_manifest" "product_parser_nodeclass" {
  count = var.product_structure_parser_prepared && var.product_parser_nodes != null ? 1 : 0
  manifest = {
    apiVersion = "eks.amazonaws.com/v1"
    kind       = "NodeClass"
    metadata   = { name = "${local.name_prefix}-parser" }
    spec = {
      role                       = var.product_parser_nodes.node_role_name
      subnetSelectorTerms        = [for id in var.product_parser_nodes.subnet_ids : { id = id }]
      securityGroupSelectorTerms = [for id in var.product_parser_nodes.security_group_ids : { id = id }]
      networkPolicy              = "DefaultDeny"
      networkPolicyEventLogs     = "Enabled"
      advancedCompute            = { kubelet = { podPidsLimit = 128 } }
      ephemeralStorage           = { size = "80Gi" }
    }
  }
}

resource "kubernetes_manifest" "product_parser_nodepool" {
  count = var.product_structure_parser_prepared && var.product_parser_nodes != null ? 1 : 0
  manifest = {
    apiVersion = "karpenter.sh/v1"
    kind       = "NodePool"
    metadata   = { name = "${local.name_prefix}-parser" }
    spec = {
      limits = { cpu = "4" }
      template = {
        metadata = { labels = { "adp.io/product-parser" = "isolated-v1" } }
        spec = {
          nodeClassRef = { group = "eks.amazonaws.com", kind = "NodeClass", name = kubernetes_manifest.product_parser_nodeclass[0].manifest.metadata.name }
          taints       = [{ key = "adp.io/product-parser", value = "only", effect = "NoSchedule" }]
          expireAfter  = "24h"
          requirements = [
            { key = "karpenter.sh/capacity-type", operator = "In", values = ["on-demand"] },
            { key = "kubernetes.io/arch", operator = "In", values = ["amd64"] },
            { key = "kubernetes.io/os", operator = "In", values = ["linux"] },
            { key = "node.kubernetes.io/instance-type", operator = "In", values = ["m6a.xlarge"] }
          ]
        }
      }
      disruption = { consolidationPolicy = "WhenEmpty", consolidateAfter = "60s" }
    }
  }
}
