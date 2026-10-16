# Chief-of-Staff surfaces (#7197): chat, the assistant UI and the Crew dashboard are
# enabled per environment through these parameters. gateway-deploy.yml and
# platform/scripts/deploy-all.sh render them into the gateway Deployment
# (FEATURE_CHAT_ENABLED, FEATURE_ASSISTANT_UI_ENABLED, FEATURE_CREW_DASHBOARD,
# CREW_PROXY_ENABLED); absent => off. Declared here so a new environment gets them
# from its tfvars instead of an operator's shell history. The Crew flags follow
# crew_dashboard_enabled, which also creates the dedicated edge and the
# crew-dashboard-origin parameter (crew-dashboard.tf).

variable "feature_chat_enabled" {
  description = "Expose the chat surface (FEATURE_CHAT_ENABLED) in this environment."
  type        = bool
  default     = false
}

variable "feature_assistant_ui_enabled" {
  description = "Expose the assistant installation UI (FEATURE_ASSISTANT_UI_ENABLED); requires chat."
  type        = bool
  default     = false
}

variable "chat_authority_worker_images" {
  description = "Pinned digests (sha256:...) of chat worker images the gateway admits; empty refuses unregistered callers."
  type        = list(string)
  default     = []
  validation {
    condition     = alltrue([for item in var.chat_authority_worker_images : can(regex("^sha256:[0-9a-f]{64}$", item))])
    error_message = "chat_authority_worker_images must contain pinned sha256 digests."
  }
}

resource "aws_ssm_parameter" "feature_chat" {
  name  = "/adp/${var.environment}/gateway/feature-chat"
  type  = "String"
  value = tostring(var.feature_chat_enabled)
}

resource "aws_ssm_parameter" "feature_assistant_ui" {
  name  = "/adp/${var.environment}/gateway/feature-assistant-ui"
  type  = "String"
  value = tostring(var.feature_assistant_ui_enabled)
}

resource "aws_ssm_parameter" "feature_crew_dashboard" {
  name  = "/adp/${var.environment}/gateway/feature-crew-dashboard"
  type  = "String"
  value = tostring(var.crew_dashboard_enabled)
}

resource "aws_ssm_parameter" "crew_proxy_enabled" {
  name  = "/adp/${var.environment}/gateway/crew-proxy-enabled"
  type  = "String"
  value = tostring(var.crew_dashboard_enabled)
}

# Read with --with-decryption by the renderers (get_authority_ssm); a String is fine
# to read that way, and the digests are not secret.
#
# The deploy publishes release digests here: `deploy-all.sh --chat delegated`
# (Step 10c, #7899) overwrites the value with the supervisor image digest after
# resolving the build, so Terraform only seeds the parameter and never reverts
# the published value (lifecycle ignore_changes). The tfvars value is the seed
# for a fresh environment.
resource "aws_ssm_parameter" "chat_authority_worker_images" {
  name  = "/adp/${var.environment}/gateway/chat-authority-worker-images"
  type  = "String"
  value = length(var.chat_authority_worker_images) > 0 ? join(",", var.chat_authority_worker_images) : " "
  lifecycle {
    ignore_changes = [value]
  }
}

# Delegated chat workload identities (#7899). The gateway verifies chat pods by
# image digest per service account (src/agentauth/workload.py): the supervisor
# through ADP_CHAT_WORKER_IMAGE_DIGESTS + ADP_CHAT_WORKER_SERVICE_ACCOUNT, sandbox
# pods (adp-chat-sandbox) through ADP_CHAT_SANDBOX_IMAGE_DIGESTS and Crew pods
# (adp-crew-pod) through ADP_CHAT_CREW_IMAGE_DIGESTS. Terraform seeds the three
# parameters empty / legacy; `deploy-all.sh --chat delegated` publishes the
# release digests and switches the worker service account to adp-chat-supervisor,
# so the values are script-owned (ignore_changes). " " is SSM's empty value.
resource "aws_ssm_parameter" "chat_sandbox_image_digests" {
  name  = "/adp/${var.environment}/gateway/chat-sandbox-image-digests"
  type  = "String"
  value = " "
  lifecycle {
    ignore_changes = [value]
  }
}

resource "aws_ssm_parameter" "chat_crew_image_digests" {
  name  = "/adp/${var.environment}/gateway/chat-crew-image-digests"
  type  = "String"
  value = " "
  lifecycle {
    ignore_changes = [value]
  }
}

resource "aws_ssm_parameter" "chat_worker_service_account" {
  name  = "/adp/${var.environment}/gateway/chat-worker-service-account"
  type  = "String"
  value = "adp-agent"
  lifecycle {
    ignore_changes = [value]
  }
}

# Crew proxy tuning (#7902). Rendered by the same renderers into
# CREW_PROXY_KEEPALIVE_SECONDS (SSE comment / pod-hop ping interval; the browser
# hop is uvicorn's protocol ping, UVICORN_WS_PING_INTERVAL, from the same value
# — omit it when 0) and CREW_PROXY_MAX_CONN_PER_USER (src/crew/connections.py
# caps it at 20). Keep the keepalive below CloudFront's 60-second VPC-origin read
# timeout when crew_dashboard_edge = "cloudfront".
variable "crew_proxy_keepalive_seconds" {
  description = "Seconds of silence before the Crew proxy emits an SSE keepalive comment or pings the pod; 0 disables."
  type        = number
  default     = 25
  validation {
    condition     = var.crew_proxy_keepalive_seconds >= 0 && floor(var.crew_proxy_keepalive_seconds) == var.crew_proxy_keepalive_seconds
    error_message = "crew_proxy_keepalive_seconds must be a whole number of seconds, 0 or more."
  }
}

variable "crew_proxy_max_conn_per_user" {
  description = "Concurrent Crew proxy connections admitted per user (CREW_PROXY_MAX_CONN_PER_USER); the gateway caps this at 20."
  type        = number
  default     = 20
  validation {
    condition     = var.crew_proxy_max_conn_per_user >= 1 && var.crew_proxy_max_conn_per_user <= 20
    error_message = "crew_proxy_max_conn_per_user must be between 1 and 20."
  }
}

resource "aws_ssm_parameter" "crew_proxy_keepalive_seconds" {
  name  = "/adp/${var.environment}/gateway/crew-proxy-keepalive-seconds"
  type  = "String"
  value = tostring(var.crew_proxy_keepalive_seconds)
}

resource "aws_ssm_parameter" "crew_proxy_max_conn_per_user" {
  name  = "/adp/${var.environment}/gateway/crew-proxy-max-conn-per-user"
  type  = "String"
  value = tostring(var.crew_proxy_max_conn_per_user)
}
