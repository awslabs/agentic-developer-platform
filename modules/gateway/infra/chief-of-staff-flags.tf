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
resource "aws_ssm_parameter" "chat_authority_worker_images" {
  name  = "/adp/${var.environment}/gateway/chat-authority-worker-images"
  type  = "String"
  value = length(var.chat_authority_worker_images) > 0 ? join(",", var.chat_authority_worker_images) : " "
}
