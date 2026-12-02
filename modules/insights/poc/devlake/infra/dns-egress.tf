# Keep collection running when AWS rotates DNS answers. This augments the
# existing default-deny and DNS rules; it does not admit arbitrary destinations.
resource "kubernetes_manifest" "worker_dns_egress" {
  count = var.enabled && var.enable_dns_egress ? 1 : 0
  manifest = {
    apiVersion = "networking.k8s.aws/v1alpha1"
    kind       = "ApplicationNetworkPolicy"
    metadata = {
      name      = "cell-worker-dns-egress"
      namespace = local.namespace
    }
    spec = {
      podSelector = { matchLabels = { app = "devlake-${var.cell_id}-worker" } }
      policyTypes = ["Egress"]
      egress = [for destination in [
        { host = "${var.gateway_api_id}.execute-api.${var.aws_region}.amazonaws.com", port = 443 },
        { host = "sts.${var.aws_region}.amazonaws.com", port = 443 },
        { host = var.existing_db_endpoint, port = 5432 },
        ] : {
        ports = [{ protocol = "TCP", port = destination.port }]
        to    = [{ domainNames = [destination.host] }]
      }]
    }
  }
  depends_on = [kubernetes_namespace_v1.collection, kubernetes_network_policy_v1.deny, kubernetes_network_policy_v1.worker_egress]
}
