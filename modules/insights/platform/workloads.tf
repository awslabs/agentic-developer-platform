resource "kubernetes_namespace_v1" "insights" {
  metadata {
    name = "adp-insights"
    labels = {
      "pod-security.kubernetes.io/enforce" = "restricted"
      "pod-security.kubernetes.io/warn"    = "restricted"
    }
  }
}

resource "kubernetes_resource_quota_v1" "insights" {
  metadata {
    name      = "insights-budget"
    namespace = kubernetes_namespace_v1.insights.metadata[0].name
  }
  spec {
    hard = {
      pods              = "4"
      "requests.cpu"    = "2"
      "requests.memory" = "4Gi"
      # Two reader pods during rollout plus the existing 500m services/jobs.
      "limits.cpu"    = "5"
      "limits.memory" = "8Gi"
    }
  }
}

resource "kubernetes_service_account_v1" "service" {
  for_each = aws_iam_role.service
  metadata {
    name      = "insights-${each.key}"
    namespace = kubernetes_namespace_v1.insights.metadata[0].name
    annotations = {
      "eks.amazonaws.com/role-arn"               = each.value.arn
      "eks.amazonaws.com/sts-regional-endpoints" = "true"
    }
  }
  automount_service_account_token = true
}

resource "kubernetes_deployment_v1" "service" {
  for_each = local.images
  metadata {
    name      = "insights-${each.key}"
    namespace = kubernetes_namespace_v1.insights.metadata[0].name
  }
  spec {
    replicas = each.key == "distiller" ? 0 : 1
    selector {
      match_labels = { app = "insights-${each.key}" }
    }
    template {
      metadata {
        labels = merge({ app = "insights-${each.key}" }, each.key == "worker" ? { component = "http-reader" } : {})
      }
      spec {
        service_account_name = kubernetes_service_account_v1.service[each.key == "worker" ? "worker-reader" : each.key].metadata[0].name
        node_selector        = var.insights_source_refresh_enabled && each.key != "distiller" ? { "eks.amazonaws.com/compute-type" = "auto" } : {}
        security_context {
          run_as_non_root = true
          seccomp_profile { type = "RuntimeDefault" }
        }
        container {
          name              = each.key
          image             = each.value
          image_pull_policy = "Always"
          port { container_port = 8080 }
          dynamic "readiness_probe" {
            for_each = each.key == "distiller" ? [] : [1]
            content {
              http_get {
                path = "/health"
                port = 8080
              }
              initial_delay_seconds = 5
              period_seconds        = 10
            }
          }
          dynamic "env" {
            for_each = each.key == "emitter" || each.key == "worker" ? merge({
              AWS_REGION                   = var.aws_region
              L5_INSIGHTS_EVIDENCE_BUCKET  = aws_s3_bucket.evidence.id
              L5_INSIGHTS_EVIDENCE_KMS_KEY = aws_kms_key.evidence.arn
              INSIGHTS_GATEWAY_URL         = var.insights_gateway_url
              INSIGHTS_PROFILE_URL         = var.insights_profile_url
              INSIGHTS_CATALOG_URL         = var.insights_catalog_url
              INSIGHTS_ADMISSION_ENABLED   = tostring(var.insights_admission_enabled)
              }, each.key == "emitter" ? {
              L5_CONSUMER_VERIFICATION_KEYS = jsonencode(var.l5_consumer_verification_keys)
              L5_AUTHORITY_GATEWAY_URL      = var.l5_authority_gateway_url
              } : {
              INSIGHTS_DATASET_PUBLICATION_ENABLED = tostring(var.insights_dataset_publication_enabled)
              INSIGHTS_STORY_TRACE_ENABLED         = tostring(var.insights_story_trace_enabled)
              INSIGHTS_PUBLICATION_GATEWAY_URL     = "http://bedrockgateway.adp-gateway.svc.cluster.local"
            }) : {}
            content {
              name  = env.key
              value = env.value
            }
          }
          dynamic "env" {
            for_each = each.key == "worker" && var.worker_cursor_secret_name != "" ? [1] : []
            content {
              name = "INSIGHTS_PIPELINE_CURSOR_SECRET"
              value_from {
                secret_key_ref {
                  name = var.worker_cursor_secret_name
                  key  = "cursor-signing-key"
                }
              }
            }
          }
          resources {
            requests = { cpu = each.key == "worker" ? "500m" : "100m", memory = each.key == "worker" ? "256Mi" : "128Mi" }
            limits   = { cpu = each.key == "worker" ? "2" : "500m", memory = each.key == "worker" ? "2Gi" : "512Mi" }
          }
          security_context {
            allow_privilege_escalation = false
            read_only_root_filesystem  = true
            run_as_non_root            = true
            run_as_user                = 10001
            capabilities { drop = ["ALL"] }
          }
        }
      }
    }
  }
  lifecycle {
    # The cluster telemetry controller owns these annotations. Preserve its
    # admission settings instead of rewriting them on every module release.
    ignore_changes = [
      spec[0].replicas,
      spec[0].template[0].metadata[0].annotations["cloudwatch.aws.amazon.com/auto-annotate-python"],
      spec[0].template[0].metadata[0].annotations["cloudwatch.aws.amazon.com/auto-annotate-java"],
      spec[0].template[0].metadata[0].annotations["cloudwatch.aws.amazon.com/auto-annotate-nodejs"],
      spec[0].template[0].metadata[0].annotations["cloudwatch.aws.amazon.com/auto-annotate-dotnet"],
      spec[0].template[0].metadata[0].annotations["instrumentation.opentelemetry.io/inject-python"],
      spec[0].template[0].metadata[0].annotations["instrumentation.opentelemetry.io/inject-java"],
      spec[0].template[0].metadata[0].annotations["instrumentation.opentelemetry.io/inject-nodejs"],
      spec[0].template[0].metadata[0].annotations["instrumentation.opentelemetry.io/inject-dotnet"],
    ]
    precondition {
      condition = each.key == "distiller" || alltrue([
        var.insights_gateway_url != "", var.insights_profile_url != "", var.insights_catalog_url != ""
      ])
      error_message = "Installing an Insights registry image requires all three operator-approved HTTPS source URLs."
    }
    precondition {
      condition     = each.key == "distiller" || alltrue([for origin in local.registry_https_origins : contains(keys(var.registry_https_addresses), origin)])
      error_message = "Admit exact destination addresses for every configured registry HTTPS origin before installing an image."
    }
    precondition {
      condition     = each.key != "worker" || !var.insights_story_trace_enabled || var.worker_cursor_secret_name != ""
      error_message = "Story trace requires an existing worker cursor-signing Secret before activation."
    }
  }
  depends_on = [kubernetes_network_policy_v1.deny, kubernetes_network_policy_v1.allowed, kubernetes_network_policy_v1.registry_https, kubernetes_manifest.continuous_https]
}

moved {
  from = kubernetes_cron_job_v1.continuous[0]
  to   = kubernetes_cron_job_v1.continuous["primary"]
}

resource "kubernetes_cron_job_v1" "continuous" {
  for_each = var.insights_source_refresh_enabled ? merge(
    { primary = var.insights_cell_id },
    { for cell in var.insights_additional_cell_ids : cell => cell }
  ) : {}
  metadata {
    name      = each.key == "primary" ? "insights-continuous" : "insights-continuous-${each.key}"
    namespace = kubernetes_namespace_v1.insights.metadata[0].name
  }
  spec {
    schedule                      = "* * * * *"
    concurrency_policy            = "Forbid"
    starting_deadline_seconds     = 60
    successful_jobs_history_limit = 1
    failed_jobs_history_limit     = 1
    job_template {
      metadata {}
      spec {
        ttl_seconds_after_finished = 300
        template {
          metadata { labels = { app = "insights-worker" } }
          spec {
            service_account_name = kubernetes_service_account_v1.service["worker-reader"].metadata[0].name
            node_selector        = { "eks.amazonaws.com/compute-type" = "auto" }
            restart_policy       = "Never"
            security_context {
              run_as_non_root = true
              seccomp_profile { type = "RuntimeDefault" }
            }
            container {
              name              = "controller"
              image             = local.images["worker"]
              image_pull_policy = "Always"
              command           = ["python", "/app/controller.py"]
              dynamic "env" {
                for_each = {
                  AWS_REGION                      = var.aws_region
                  L5_INSIGHTS_EVIDENCE_BUCKET     = aws_s3_bucket.evidence.id
                  L5_INSIGHTS_EVIDENCE_KMS_KEY    = aws_kms_key.evidence.arn
                  INSIGHTS_GATEWAY_URL            = var.insights_gateway_url
                  INSIGHTS_SERVICE_GATEWAY_URL    = var.insights_service_gateway_url
                  INSIGHTS_EXPORT_GATEWAY_URL     = var.insights_export_gateway_url
                  INSIGHTS_PROFILE_URL            = var.insights_profile_url
                  INSIGHTS_CATALOG_URL            = var.insights_catalog_url
                  INSIGHTS_CELL_ID                = each.value
                  INSIGHTS_SOURCE_REFRESH_ENABLED = "true"
                  INSIGHTS_NATIVE_REFRESH_ENABLED = tostring(var.insights_native_refresh_enabled)
                  INSIGHTS_NATIVE_ADMISSION_URL   = var.insights_native_refresh_enabled ? "https://insights.invalid" : ""
                }
                content {
                  name  = env.key
                  value = env.value
                }
              }
              resources {
                requests = { cpu = "100m", memory = "256Mi" }
                limits   = { cpu = "500m", memory = "2Gi" }
              }
              security_context {
                allow_privilege_escalation = false
                read_only_root_filesystem  = true
                run_as_non_root            = true
                run_as_user                = 10001
                capabilities { drop = ["ALL"] }
              }
            }
          }
        }
      }
    }
  }
  lifecycle {
    precondition {
      condition = var.worker_image != "" && var.insights_cell_id != "" && alltrue([
        var.insights_gateway_url != "", var.insights_profile_url != "", var.insights_catalog_url != ""
      ])
      error_message = "Enable the controller only with an immutable worker image, admitted collector cell and HTTPS source origins."
    }
    precondition {
      condition     = var.insights_service_gateway_url != "" && (!var.insights_native_refresh_enabled || var.insights_export_gateway_url != "")
      error_message = "Continuous ingestion requires explicit IAM service and enabled native-export authority URLs."
    }
    precondition {
      condition     = alltrue([for origin in local.registry_https_origins : contains(keys(var.registry_https_addresses), origin)])
      error_message = "Admit exact HTTPS destinations for the controller before installation."
    }
  }
  depends_on = [kubernetes_network_policy_v1.deny, kubernetes_network_policy_v1.allowed, kubernetes_network_policy_v1.registry_https, kubernetes_manifest.continuous_https]
}

resource "kubernetes_network_policy_v1" "registry_https" {
  metadata {
    name      = "registry-https-egress"
    namespace = kubernetes_namespace_v1.insights.metadata[0].name
  }
  spec {
    pod_selector {
      match_expressions {
        key      = "app"
        operator = "In"
        values   = ["insights-emitter", "insights-worker"]
      }
    }
    policy_types = ["Egress"]
    dynamic "egress" {
      # During continuous operation only the DNS-aware policy admits these
      # origins; stale bootstrap IPs must not remain an independent allow path.
      for_each = { for origin in local.registry_https_origins : origin => var.registry_https_addresses[origin] if !var.insights_source_refresh_enabled && contains(keys(var.registry_https_addresses), origin) }
      content {
        ports {
          port     = try(regex(":([0-9]+)$", egress.key)[0], "443")
          protocol = "TCP"
        }
        dynamic "to" {
          for_each = egress.value
          content {
            ip_block { cidr = to.value }
          }
        }
      }
    }
  }
}

resource "kubernetes_service_v1" "l5_emitter" {
  count = contains(keys(local.images), "emitter") ? 1 : 0
  metadata {
    name      = "insights-emitter"
    namespace = kubernetes_namespace_v1.insights.metadata[0].name
  }
  spec {
    type     = "ClusterIP"
    selector = { app = "insights-emitter" }
    port {
      port        = 8080
      target_port = 8080
    }
  }
}

resource "kubernetes_service_v1" "worker" {
  count = contains(keys(local.images), "worker") ? 1 : 0
  metadata {
    name      = "insights-worker"
    namespace = kubernetes_namespace_v1.insights.metadata[0].name
  }
  spec {
    type     = "ClusterIP"
    selector = { app = "insights-worker", component = "http-reader" }
    port {
      port        = 8080
      target_port = 8080
    }
  }
}

resource "kubernetes_network_policy_v1" "worker_ingress" {
  count = contains(keys(local.images), "worker") ? 1 : 0
  metadata {
    name      = "worker-gateway-only"
    namespace = kubernetes_namespace_v1.insights.metadata[0].name
  }
  spec {
    pod_selector { match_labels = { app = "insights-worker" } }
    policy_types = ["Ingress"]
    ingress {
      ports {
        port     = "8080"
        protocol = "TCP"
      }
      from {
        namespace_selector { match_labels = { "kubernetes.io/metadata.name" = "adp-gateway" } }
        pod_selector { match_labels = { app = "bedrockgateway" } }
      }
    }
  }
}

resource "kubernetes_network_policy_v1" "l5_emitter_ingress" {
  metadata {
    name      = "l5-emitter-gateway-only"
    namespace = kubernetes_namespace_v1.insights.metadata[0].name
  }
  spec {
    pod_selector { match_labels = { app = "insights-emitter" } }
    policy_types = ["Ingress"]
    ingress {
      ports {
        port     = "8080"
        protocol = "TCP"
      }
      from {
        namespace_selector { match_labels = { "kubernetes.io/metadata.name" = "adp-gateway" } }
        pod_selector { match_labels = { app = "bedrockgateway" } }
      }
    }
  }
}

resource "kubernetes_network_policy_v1" "deny" {
  metadata {
    name      = "deny-all"
    namespace = kubernetes_namespace_v1.insights.metadata[0].name
  }
  spec {
    pod_selector {}
    policy_types = ["Ingress", "Egress"]
  }
}

resource "kubernetes_network_policy_v1" "allowed" {
  metadata {
    name      = "gateway-s3-github-egress"
    namespace = kubernetes_namespace_v1.insights.metadata[0].name
  }
  spec {
    pod_selector {}
    policy_types = ["Egress"]
    egress {
      ports {
        port     = "53"
        protocol = "UDP"
      }
      ports {
        port     = "53"
        protocol = "TCP"
      }
      to {
        namespace_selector { match_labels = { "kubernetes.io/metadata.name" = "kube-system" } }
      }
      # EKS Auto Mode DNS is control-plane managed and has no kube-system pod.
      to {
        ip_block {
          cidr = data.aws_eks_cluster.insights.kubernetes_network_config[0].ip_family == "ipv6" ? "${cidrhost(data.aws_eks_cluster.insights.kubernetes_network_config[0].service_ipv6_cidr, 10)}/128" : "${cidrhost(data.aws_eks_cluster.insights.kubernetes_network_config[0].service_ipv4_cidr, 10)}/32"
        }
      }
    }
    egress {
      ports {
        port     = "8080"
        protocol = "TCP"
      }
      ports {
        port     = "80"
        protocol = "TCP"
      }
      to {
        namespace_selector { match_labels = { "kubernetes.io/metadata.name" = "adp-gateway" } }
        pod_selector { match_labels = { app = "bedrockgateway" } }
      }
    }
    egress {
      ports {
        port     = "443"
        protocol = "TCP"
      }
      dynamic "to" {
        for_each = data.aws_network_interface.sts
        content {
          ip_block { cidr = "${to.value.private_ip}/32" }
        }
      }
    }
    egress {
      ports {
        port     = "443"
        protocol = "TCP"
      }
      dynamic "to" {
        for_each = toset(concat(data.aws_prefix_list.s3.cidr_blocks, var.github_api_cidrs))
        content {
          ip_block { cidr = to.value }
        }
      }
    }
  }
}
