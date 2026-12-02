# =============================================================================
# Variables for API Gateway Module (Issue #236)
# =============================================================================

# =============================================================================
# Standard Module Variables
# =============================================================================

variable "environment" {
  description = "Environment name (e.g., dev, staging, prod)"
  type        = string
}

variable "name_prefix" {
  description = "Prefix for resource names (e.g., bedrockgw-dev)"
  type        = string
}

variable "common_tags" {
  description = "Common tags to apply to all resources"
  type        = map(string)
  default     = {}
}

variable "aws_region" {
  description = "AWS region"
  type        = string
  default     = "us-east-1"
}

# =============================================================================
# VPC Configuration
# =============================================================================

variable "vpc_id" {
  description = "ID of the VPC containing the internal ALB"
  type        = string
}

variable "private_subnet_ids" {
  description = "List of private subnet IDs for the VPC Link"
  type        = list(string)
}

# =============================================================================
# ALB Configuration
# =============================================================================
# The ALB ARN and DNS are typically set dynamically by the backend-deploy
# workflow because the ALB is created by the EKS Ingress controller.

variable "internal_alb_arn" {
  description = "ARN of the internal ALB. Set dynamically by the deploy workflow after the EKS Ingress ALB is created."
  type        = string
  default     = ""
}

variable "internal_alb_dns" {
  description = "DNS name of the internal ALB. Set dynamically by the deploy workflow."
  type        = string
  default     = "localhost"
}

variable "alb_security_group_ids" {
  description = "Attached internal ALB security groups. VPC Link egress targets all; Terraform manages ingress except a verified redundant Auto Mode frontend rule."
  type        = list(string)
  default     = []
  validation {
    condition     = length(var.alb_security_group_ids) <= 16 && length(distinct(var.alb_security_group_ids)) == length(var.alb_security_group_ids)
    error_message = "ALB security groups must be distinct and within the EC2 network-interface maximum of 16 attachments."
  }
}

variable "eks_cluster_name" {
  description = "Original platform cluster name, required to verify Auto Mode frontend security-group ownership."
  type        = string
  default     = ""
}

# =============================================================================
# Internal-plane ALB (Issue #4010)
# =============================================================================
# The internal control plane (`/internal/{proxy+}`, AWS_IAM/SigV4) is served by
# a SEPARATE internal ALB created by k8s/ingress-internal.yaml, so that it is
# unreachable from the CloudFront edge by routing rather than only by header
# hygiene. CloudFront has no VPC origin for this ALB.
#
# Both default to empty, which makes the `/internal/{proxy+}` integration fall
# back to the edge ALB — i.e. exactly today's behavior. This keeps the change
# ordered and non-breaking: merging the Terraform alone cannot move the internal
# route to an ALB that does not exist yet. wire-gateway-alb.sh populates these
# once the internal Ingress has materialized its ALB, and only then does the
# route move.
#
# `internal_plane_alb_arn` is a LOAD BALANCER ARN, not a listener ARN. Verified
# against the live API: passing a listener ARN as `integrationTarget` fails with
# "... is not a valid ALB or NLB arn". The AWS API/CLI/boto3/CFN reference
# wording ("The ALB or NLB listener to send the request to") is a documentation
# error. See docs/design-notes/4010-internal-plane-alb-separation.md
variable "internal_plane_alb_arn" {
  description = "Load balancer ARN (NOT a listener ARN) of the internal-plane ALB from k8s/ingress-internal.yaml. Set dynamically by wire-gateway-alb.sh. Empty falls back to internal_alb_arn (pre-#4010 behavior)."
  type        = string
  default     = ""
}

variable "internal_plane_alb_dns" {
  description = "DNS name of the internal-plane ALB from k8s/ingress-internal.yaml. Set dynamically by wire-gateway-alb.sh. Empty falls back to internal_alb_dns (pre-#4010 behavior)."
  type        = string
  default     = ""
}

# The internal-plane ALB gets its own controller-managed security group, so the
# VPC Link SG needs egress to it and it needs ingress from the VPC Link SG —
# the same pairing that `alb_security_group_ids` sets up for the edge ALB.
# Without this the `/internal/{proxy+}` route resolves to the new ALB but the
# connection is dropped, surfacing as a ~10s timeout then 503. (The spike hit
# exactly this failure when only one direction was opened.)
variable "internal_plane_alb_security_group_ids" {
  description = "Attached internal-plane ALB security groups. VPC Link egress targets all; Terraform manages ingress on unique groups except a verified redundant Auto Mode frontend rule. Set dynamically by wire-gateway-alb.sh."
  type        = list(string)
  default     = []
  validation {
    condition     = length(var.internal_plane_alb_security_group_ids) <= 16 && length(distinct(var.internal_plane_alb_security_group_ids)) == length(var.internal_plane_alb_security_group_ids)
    error_message = "Internal-plane ALB security groups must be distinct and within the EC2 network-interface maximum of 16 attachments."
  }
}

# =============================================================================
# Authentication Configuration (Optional)
# =============================================================================
# Start with NONE authorization since the backend already validates JWT.
# Cognito authorizer can be added later if needed.

variable "cognito_user_pool_arn" {
  description = "ARN of the Cognito User Pool for authorization (optional). If empty, authorization is NONE (backend handles JWT validation)."
  type        = string
  default     = ""
}

# =============================================================================
# Integration Configuration
# =============================================================================

variable "integration_timeout_ms" {
  description = "Integration timeout in milliseconds. Set to 900000 (15 minutes) for long-running LLM requests."
  type        = number
  default     = 900000 # 15 minutes

  validation {
    condition     = var.integration_timeout_ms >= 50 && var.integration_timeout_ms <= 900000
    error_message = "Integration timeout must be between 50ms and 900000ms (15 minutes)."
  }
}

# =============================================================================
# Throttling Configuration
# =============================================================================

variable "throttle_burst_limit" {
  description = "API Gateway throttling burst limit (requests per second)"
  type        = number
  default     = 100

  validation {
    condition     = var.throttle_burst_limit >= 0 && var.throttle_burst_limit <= 10000
    error_message = "Throttle burst limit must be between 0 and 10000."
  }
}

variable "throttle_rate_limit" {
  description = "API Gateway throttling rate limit (requests per second)"
  type        = number
  default     = 50

  validation {
    condition     = var.throttle_rate_limit >= 0 && var.throttle_rate_limit <= 10000
    error_message = "Throttle rate limit must be between 0 and 10000."
  }
}

# =============================================================================
# Logging Configuration
# =============================================================================

variable "log_retention_days" {
  description = "CloudWatch API Gateway access-log retention in days (minimum 365)"
  type        = number
  default     = 365

  validation {
    condition     = contains([365, 400, 545, 731, 1827, 3653], var.log_retention_days)
    error_message = "API Gateway access-log retention must be a valid CloudWatch value of at least 365 days."
  }
}

variable "enable_xray_tracing" {
  description = "Enable X-Ray tracing on the API Gateway stage"
  type        = bool
  default     = true
}

# Issue #5672 — payload tracing is OFF by default, in every environment.
#
# `data_trace_enabled` writes full request and response payloads, headers included,
# to CloudWatch. Headers carry caller bearer tokens and the internal-plane shared
# secret; bodies carry prompts and completions. Anyone with log read access can
# harvest live credentials and private conversation content from them.
#
# This used to be derived from `var.environment != "prod"`, which meant any
# environment not named exactly "prod" — including every future one — was exposed
# by default. It is now an explicit switch so that enabling it is a visible choice
# in a plan diff rather than a consequence of how an environment was named.
#
# Leave this false. If a specific short-lived debugging need ever justifies it,
# scope it to one non-production environment, treat the log group as
# credential-bearing for its retention window, and rotate anything captured.
# Metadata-level troubleshooting is served by the stage access log; request-level
# detail is served by the application's own logs.
variable "enable_payload_tracing" {
  description = "Enable full request/response payload tracing (data_trace_enabled) on the API Gateway stage. MUST stay false: payload traces write caller credentials and private prompt/completion content to CloudWatch. Not set true in any shipped environment."
  type        = bool
  default     = false
}

# =============================================================================
# GitHub Auth Broker Integration (Issue #1011)
# =============================================================================

variable "broker_lambda_invoke_arn" {
  description = "Invoke ARN of the GitHub auth broker Lambda. When set, adds /auth/github/{proxy+} route to the OpenAPI body."
  type        = string
  default     = ""
}

variable "broker_lambda_function_name" {
  description = "Function name of the GitHub auth broker Lambda (for aws_lambda_permission)."
  type        = string
  default     = ""
}

variable "enable_broker_route" {
  description = "Whether the GitHub auth broker is enabled. Drives count for the broker Lambda permission. Must be a plan-time-known bool (not derived from the broker's computed ARN, which is unknown until apply)."
  type        = bool
  default     = false
}

# =============================================================================
# Task API submission route (Issue #5795, T2)
# =============================================================================
# POST /v1/tasks is an EXPLICIT method on an explicit path, not a proxy. That is
# deliberate: /{proxy+} would route it to the gateway pod, and this route must
# reach the ingress Lambda instead. An explicit path takes precedence over
# /{proxy+} in API Gateway, so adding it moves exactly this one method and
# leaves every existing route resolving as it does today.
#
# The route is auth NONE at the edge because the token it carries is a Cognito
# ACCESS token, and the authority decision needs more than a valid signature:
# the required task scope, the active alias, and the canonical principal in the
# gateway's own identity directory. Only the gateway can make that decision, so
# a Cognito authorizer here would add a second, weaker gate whose verdict could
# disagree with the authoritative one. The Lambda forwards the token; the
# gateway decides. Nothing is accepted on signature alone.

variable "task_api_lambda_invoke_arn" {
  description = "Invoke ARN of the webhook-ingress Lambda that serves POST /v1/tasks. When set (with enable_task_api_route), adds the explicit /v1/tasks route to the OpenAPI body."
  type        = string
  default     = ""
}

variable "task_api_lambda_function_name" {
  description = "Function name of the webhook-ingress Lambda serving POST /v1/tasks (for aws_lambda_permission)."
  type        = string
  default     = ""
}

variable "enable_task_api_route" {
  description = "Whether to publish POST /v1/tasks. Must be a plan-time-known bool (not derived from the Lambda's computed invoke ARN, which is unknown until apply) because it drives a count. Publishing the route does not accept tasks: the Lambda refuses every submission unless ADP_TASK_API_ADMISSION_ENABLED is set, so route and admission roll out independently."
  type        = bool
  default     = false
}

variable "enable_codex_validation_route" {
  description = "Publish the dedicated AWS_IAM POST /tools/validation route in the canonical API body. The validation service retains its exact Lambda invoke permission and capability switch."
  type        = bool
  default     = false
}

variable "codex_validation_lambda_invoke_arn" {
  description = "Invoke ARN of the separately managed dedicated Task validation Lambda."
  type        = string
  default     = ""
}

variable "cloudwatch_kms_key_arn" {
  description = "ARN of the KMS key for CloudWatch Log Group encryption (CKV_AWS_158)"
  type        = string
  default     = ""
}

# -----------------------------------------------------------------------------
# Edge authorisation (resource policy)
# -----------------------------------------------------------------------------
# Both default to empty, which creates no resource policy at all — unchanged
# behaviour. Populate them to restrict at the API Gateway edge; the IAM
# authorization on /agent/* and the internal API key on /internal/* remain the
# primary controls either way.
#
# These take CIDRs, not VPC endpoint ids. `aws:SourceVpce` looks like the natural
# key for "only callers inside the VPC" and is not available: it requires an
# execute-api interface endpoint, which serves only PRIVATE-type APIs and, with
# private DNS on, breaks in-VPC calls to REGIONAL ones. On a REGIONAL API an
# in-VPC caller egresses to the public endpoint and presents its NAT address.
#
# Deliberately NOT applied to /auth/github/* or /{proxy+}. The OAuth routes are
# reached through CloudFront, whose edge addresses are neither a browser's nor the
# NAT's and cannot be expressed here — API Gateway resource policies do not
# support managed prefix lists.

variable "agent_route_source_cidrs" {
  type        = list(string)
  description = "CIDRs permitted to call /agent and /agent/* — normally the NAT EIPs the VPC egresses from, since agent workers reach this REGIONAL API over the internet. Empty (default) means no source restriction."
  default     = []
}

variable "internal_route_source_cidrs" {
  type        = list(string)
  description = "CIDRs permitted to call /internal/* — normally the NAT EIPs. This is the busiest path on the API (the webhook Lambda's identity resolution), so a stale value here fails agent invocation at the resolve step, which presents as a GitHub or tenant problem rather than a networking one."
  default     = []
}

variable "edge_provenance_secret" {
  description = "Shared origin proof owned by the gateway root, independent of Cognito."
  type        = string
  sensitive   = true
}
