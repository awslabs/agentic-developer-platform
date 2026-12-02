# EKS Auto Mode tracks DNS answers for these exact admitted HTTPS hosts. Static
# snapshots of API Gateway / CloudFront addresses cannot survive DNS rotation.
# This optional release requires the installed ApplicationNetworkPolicy CRD;
# it never replaces namespace default-deny, DNS, STS or S3 rules.
resource "kubernetes_manifest" "continuous_https" {
  count = var.insights_source_refresh_enabled ? 1 : 0
  manifest = {
    apiVersion = "networking.k8s.aws/v1alpha1"
    kind       = "ApplicationNetworkPolicy"
    metadata = {
      name      = "insights-continuous-https"
      namespace = "adp-insights"
    }
    spec = {
      podSelector = {
        matchExpressions = [{ key = "app", operator = "In", values = ["insights-emitter", "insights-worker"] }]
      }
      policyTypes = ["Egress"]
      egress = [for origin in sort(tolist(local.registry_https_origins)) : {
        ports = [{ protocol = "TCP", port = tonumber(try(regex(":([0-9]+)$", origin)[0], "443")) }]
        to    = [{ domainNames = [regex("^https://([^:]+)", origin)[0]] }]
      }]
    }
  }
  lifecycle {
    precondition {
      condition     = length(local.registry_https_origins) > 0 && alltrue([for origin in local.registry_https_origins : contains(keys(var.registry_https_addresses), origin)])
      error_message = "Continuous DNS egress requires the existing explicit HTTPS-origin admission."
    }
  }
  depends_on = [kubernetes_namespace_v1.insights, kubernetes_network_policy_v1.deny, kubernetes_network_policy_v1.allowed]
}
