terraform {
  required_providers {
    kubernetes = { source = "hashicorp/kubernetes", version = "~> 2.25" }
  }
}
variable "name" { type = string }
variable "namespace" { type = string }
variable "service_account" { type = string }
variable "image" { type = string }
variable "command" { type = list(string) }
variable "working_dir" { type = string }
variable "environment" { type = map(string) }

resource "kubernetes_job_v1" "this" {
  metadata {
    name      = var.name
    namespace = var.namespace
  }
  wait_for_completion = true
  spec {
    backoff_limit           = 4
    active_deadline_seconds = 600
    template {
      metadata {
        annotations = {
          "cloudwatch.aws.amazon.com/auto-annotate-java" = "false",
          "instrumentation.opentelemetry.io/inject-java" = "false"
        }
      }
      spec {
        service_account_name            = var.service_account
        automount_service_account_token = false
        restart_policy                  = "Never"
        security_context {
          run_as_user  = 10001
          run_as_group = 10001
          fs_group     = 10001
          seccomp_profile { type = "RuntimeDefault" }
        }
        container {
          name        = "database"
          image       = var.image
          command     = var.command
          working_dir = var.working_dir
          dynamic "env" {
            for_each = var.environment
            content {
              name  = env.key
              value = env.value
            }
          }
          security_context {
            run_as_non_root            = true
            read_only_root_filesystem  = true
            allow_privilege_escalation = false
            capabilities { drop = ["ALL"] }
          }
          volume_mount {
            name       = "tmp"
            mount_path = "/tmp"
          }
          resources {
            requests = { cpu = "100m", memory = "256Mi" }
            limits   = { cpu = "500m", memory = "512Mi" }
          }
        }
        volume {
          name = "tmp"
          empty_dir {
            size_limit = "256Mi"
          }
        }
      }
    }
  }
  timeouts {
    create = "12m"
    update = "12m"
  }
}
