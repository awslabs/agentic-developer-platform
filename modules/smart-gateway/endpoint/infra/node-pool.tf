resource "kubernetes_manifest" "von_node_class" {
  manifest = {
    apiVersion = "eks.amazonaws.com/v1"
    kind       = "NodeClass"
    metadata   = { name = "smart-gateway-von-gpu" }
    spec = {
      role                       = var.node_role_name
      subnetSelectorTerms        = [for id in var.subnet_ids : { id = id }]
      securityGroupSelectorTerms = [for id in var.security_group_ids : { id = id }]
      # DefaultDeny left von unreachable for the kubelet's probes and for the
      # gateway (no PolicyEndpoint was ever materialised for the namespace's
      # NetworkPolicy, so the classifier silently fell back on every request;
      # #9709). Match the cluster's other node classes and scope von with the
      # NetworkPolicy in k8s/von-networkpolicy.yaml instead.
      networkPolicy          = "DefaultAllow"
      networkPolicyEventLogs = "Enabled"
      advancedCompute        = { kubelet = { podPidsLimit = 128 } }
      ephemeralStorage       = { size = "80Gi" }
    }
  }
}

resource "kubernetes_manifest" "von_node_pool" {
  manifest = {
    apiVersion = "karpenter.sh/v1"
    kind       = "NodePool"
    metadata   = { name = "smart-gateway-von-gpu" }
    spec = {
      limits = { "nvidia.com/gpu" = "1" }
      template = {
        spec = {
          nodeClassRef = { group = "eks.amazonaws.com", kind = "NodeClass", name = "smart-gateway-von-gpu" }
          taints       = [{ key = "nvidia.com/gpu", value = "present", effect = "NoSchedule" }]
          requirements = [
            # capacity resilience: g5.xlarge-only, on-demand-only left von stuck for
            # 15+ minutes retrying the same unavailable pool during a live AWS
            # capacity shortage in us-east-1a/1b (confirmed via kubectl: repeated
            # Karpenter InsufficientCapacityError). Von needs exactly one GPU and
            # has no node-level GPU-architecture selector (k8s/von-deployment.yaml
            # only requests nvidia.com/gpu: 1), so it is portable across single-GPU
            # families. Widening both the instance-type and capacity-type pools
            # lets Karpenter fail over to whichever pool actually has capacity,
            # the same problem it already solves for every other NodePool here --
            # this NodePool was just narrowed to a single SKU/market by accident.
            { key = "karpenter.sh/capacity-type", operator = "In", values = ["on-demand", "spot"] },
            { key = "kubernetes.io/arch", operator = "In", values = ["amd64"] },
            { key = "kubernetes.io/os", operator = "In", values = ["linux"] },
            { key = "node.kubernetes.io/instance-type", operator = "In", values = ["g5.xlarge", "g5.2xlarge", "g4dn.xlarge", "g6.xlarge"] }
          ]
        }
      }
      disruption = {
        consolidationPolicy = "WhenEmpty"
        consolidateAfter    = "60s"
      }
    }
  }
  depends_on = [kubernetes_manifest.von_node_class]
}
