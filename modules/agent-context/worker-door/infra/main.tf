terraform {
  required_version = ">= 1.9"
  backend "s3" {}
  required_providers {
    aws        = { source = "hashicorp/aws", version = ">= 5.100.0" }
    kubernetes = { source = "hashicorp/kubernetes", version = "~> 2.25" }
  }
}

provider "aws" {
  region              = var.aws_region
  allowed_account_ids = [var.account_id]
  default_tags {
    tags = local.tags
  }
}

provider "kubernetes" {
  host                   = var.cluster_endpoint
  cluster_ca_certificate = base64decode(var.cluster_ca)
  exec {
    api_version = "client.authentication.k8s.io/v1beta1"
    command     = "aws"
    args        = ["eks", "get-token", "--cluster-name", var.cluster_name, "--region", var.aws_region]
  }
}

locals {
  tags             = { Project = "adp", Environment = var.environment, Module = "worker-door", ManagedBy = "terraform" }
  name             = "adp-${var.environment}-worker-door"
  namespace        = "agent-context"
  bucket           = "${local.name}-${var.account_id}"
  database         = "agent_context"
  db_user          = "agent_context_door"
  owner            = "adp:${var.account_id}:${var.environment}:worker-door:v1"
  issuer           = trimprefix(var.oidc_issuer, "https://")
  service_accounts = { runtime = "agent-context-sa", bootstrap = "agent-context-bootstrap" }
  labels           = { "app.kubernetes.io/name" = "context-mcp", "app.kubernetes.io/part-of" = "agent-context-platform" }
  db_environment = {
    AWS_REGION = var.aws_region, DB_HOST = var.rds_host, DB_NAME = local.database, DB_USER = local.db_user
  }
}

resource "aws_s3_bucket" "content" {
  bucket        = local.bucket
  force_destroy = false
}
resource "aws_s3_bucket_public_access_block" "content" {
  bucket                  = aws_s3_bucket.content.id
  block_public_acls       = true
  block_public_policy     = true
  ignore_public_acls      = true
  restrict_public_buckets = true
}
resource "aws_s3_bucket_server_side_encryption_configuration" "content" {
  bucket = aws_s3_bucket.content.id
  rule {
    apply_server_side_encryption_by_default { sse_algorithm = "AES256" }
  }
}
resource "aws_s3_bucket_policy" "content" {
  bucket = aws_s3_bucket.content.id
  policy = jsonencode({ Version = "2012-10-17", Statement = [{
    Effect    = "Deny", Principal = "*", Action = "s3:*",
    Resource  = ["arn:aws:s3:::${local.bucket}", "arn:aws:s3:::${local.bucket}/*"],
    Condition = { Bool = { "aws:SecureTransport" = "false" } }
  }] })
}

resource "aws_iam_role" "door" {
  for_each = local.service_accounts
  name     = "${local.name}-${each.key}"
  tags     = local.tags
  assume_role_policy = jsonencode({ Version = "2012-10-17", Statement = [{
    Effect = "Allow", Principal = { Federated = var.oidc_provider_arn }, Action = "sts:AssumeRoleWithWebIdentity",
    Condition = { StringEquals = {
      "${local.issuer}:sub" = "system:serviceaccount:${local.namespace}:${each.value}",
      "${local.issuer}:aud" = "sts.amazonaws.com"
    } }
  }] })
}
resource "aws_iam_role_policy" "bootstrap" {
  name = "exact-database-bootstrap"
  role = aws_iam_role.door["bootstrap"].name
  policy = jsonencode({ Version = "2012-10-17", Statement = [{
    Effect   = "Allow", Action = "rds-db:connect",
    Resource = "arn:aws:rds-db:${var.aws_region}:${var.account_id}:dbuser:${var.rds_resource_id}/${var.rds_master_username}"
  }] })
}
resource "aws_iam_role_policy" "runtime" {
  name = "own-database-and-content"
  role = aws_iam_role.door["runtime"].name
  policy = jsonencode({ Version = "2012-10-17", Statement = [
    { Effect = "Allow", Action = "rds-db:connect", Resource = "arn:aws:rds-db:${var.aws_region}:${var.account_id}:dbuser:${var.rds_resource_id}/${local.db_user}" },
    { Effect = "Allow", Action = "s3:ListBucket", Resource = "arn:aws:s3:::${local.bucket}" },
    { Effect = "Allow", Action = ["s3:GetObject", "s3:PutObject"], Resource = "arn:aws:s3:::${local.bucket}/*" }
  ] })
}

resource "kubernetes_namespace_v1" "door" {
  metadata {
    name   = local.namespace
    labels = { "adp.dev/owner" = local.name }
  }
}
resource "kubernetes_service_account_v1" "door" {
  for_each                        = local.service_accounts
  automount_service_account_token = false
  metadata {
    name        = each.value
    namespace   = kubernetes_namespace_v1.door.metadata[0].name
    annotations = { "eks.amazonaws.com/role-arn" = aws_iam_role.door[each.key].arn }
  }
}

module "bootstrap" {
  source          = "./job"
  name            = "door-bootstrap-${substr(sha256(var.image), 0, 12)}"
  namespace       = kubernetes_namespace_v1.door.metadata[0].name
  service_account = kubernetes_service_account_v1.door["bootstrap"].metadata[0].name
  image           = var.image
  command         = ["python", "-m", "door.bootstrap"]
  working_dir     = "/app"
  environment = merge(local.db_environment, {
    RDS_MASTER_USERNAME = var.rds_master_username, DOOR_DATABASE_OWNER = local.owner
  })
  depends_on = [aws_iam_role_policy.bootstrap]
}
module "migration" {
  source          = "./job"
  name            = "door-migration-${substr(sha256(var.image), 0, 12)}"
  namespace       = kubernetes_namespace_v1.door.metadata[0].name
  service_account = kubernetes_service_account_v1.door["runtime"].metadata[0].name
  image           = var.image
  command         = ["alembic", "upgrade", "head"]
  working_dir     = "/app/alembic"
  environment = {
    AWS_REGION    = var.aws_region, AC_AWS_REGION = var.aws_region, AC_RDS_IAM_AUTH = "true",
    AC_RDS_HOST   = var.rds_host, AC_RDS_PORT = "5432", AC_RDS_USERNAME = local.db_user,
    AC_RDS_DBNAME = local.database, AC_RDS_TLS_VERIFY = "true"
  }
  depends_on = [module.bootstrap, aws_iam_role_policy.runtime]
}

resource "kubernetes_config_map_v1" "identity" {
  metadata {
    name      = "agent-context-door-identity"
    namespace = kubernetes_namespace_v1.door.metadata[0].name
  }
  data = { "keys.json" = var.verification_keys }
}
resource "kubernetes_config_map_v1" "runtime" {
  metadata {
    name      = "agent-context-config"
    namespace = kubernetes_namespace_v1.door.metadata[0].name
  }
  data = merge(local.db_environment, {
    DB_USE_IAM_AUTH         = "true", DB_PORT = "5432", S3_BUCKET_NAME = local.bucket, S3_CONTENT_PREFIX = "content",
    DOOR_SECURITY_PROFILE   = "production", TENANT_SCOPE_ENABLED = "true", PROJECT_FILTER_ENABLED = "true",
    SEMANTIC_SEARCH_ENABLED = "false", NEPTUNE_ENABLED = "false", KNOWLEDGE_LAYER_TRACES_ENABLED = "false"
  })
}
resource "kubernetes_network_policy_v1" "door" {
  metadata {
    name      = "context-mcp-ingress"
    namespace = kubernetes_namespace_v1.door.metadata[0].name
  }
  spec {
    pod_selector { match_labels = local.labels }
    policy_types = ["Ingress"]
    ingress {
      from {
        namespace_selector { match_labels = { "kubernetes.io/metadata.name" = "adp-gateway" } }
        pod_selector { match_labels = { app = "bedrockgateway" } }
      }
      ports {
        port     = "5100"
        protocol = "TCP"
      }
    }
  }
}
resource "kubernetes_deployment_v1" "door" {
  metadata {
    name      = "context-mcp"
    namespace = kubernetes_namespace_v1.door.metadata[0].name
    labels    = local.labels
  }
  spec {
    replicas = 1
    selector { match_labels = local.labels }
    template {
      metadata {
        labels = local.labels
        annotations = {
          "adp.dev/door-verification-keys"               = sha256(var.verification_keys),
          "adp.dev/door-runtime"                         = sha256(jsonencode(kubernetes_config_map_v1.runtime.data)),
          "cloudwatch.aws.amazon.com/auto-annotate-java" = "false",
          "instrumentation.opentelemetry.io/inject-java" = "false"
        }
      }
      spec {
        service_account_name            = kubernetes_service_account_v1.door["runtime"].metadata[0].name
        automount_service_account_token = false
        security_context {
          run_as_user  = 10001
          run_as_group = 10001
          fs_group     = 10001
          seccomp_profile { type = "RuntimeDefault" }
        }
        container {
          name  = "context-mcp"
          image = var.image
          port {
            container_port = 5100
          }
          env_from {
            config_map_ref {
              name = kubernetes_config_map_v1.runtime.metadata[0].name
            }
          }
          env {
            name = "DOOR_VERIFICATION_KEYS"
            value_from {
              config_map_key_ref {
                name = kubernetes_config_map_v1.identity.metadata[0].name
                key  = "keys.json"
              }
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
            requests = { cpu = "250m", memory = "512Mi" }
            limits   = { cpu = "1", memory = "1Gi" }
          }
          readiness_probe {
            http_get {
              path = "/ready"
              port = 5100
            }
            initial_delay_seconds = 5
            period_seconds        = 10
            timeout_seconds       = 3
          }
          liveness_probe {
            http_get {
              path = "/health"
              port = 5100
            }
            initial_delay_seconds = 10
            period_seconds        = 30
            timeout_seconds       = 5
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
  wait_for_rollout = true
  timeouts {
    create = "15m"
    update = "15m"
  }
  depends_on = [module.migration, kubernetes_network_policy_v1.door, aws_s3_bucket_policy.content]
}
resource "kubernetes_service_v1" "door" {
  metadata {
    name      = "context-mcp"
    namespace = kubernetes_namespace_v1.door.metadata[0].name
  }
  spec {
    selector = local.labels
    port {
      port        = 5100
      target_port = 5100
      protocol    = "TCP"
    }
  }
}
output "configuration" {
  # CLI import evaluates outputs after each selected address. The runtime
  # instance can be absent while importing bootstrap first; never invent its
  # ARN before it exists in state.
  value = {
    service_url      = "http://context-mcp.agent-context.svc.cluster.local:5100",
    image            = var.image, content_bucket = local.bucket, database = local.database,
    runtime_role_arn = try(aws_iam_role.door["runtime"].arn, null),
    knowledge_mode   = "stored-content", authority_activation = false
  }
}
