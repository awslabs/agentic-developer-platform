terraform {
  required_version = ">= 1.7, < 2.0"
  required_providers {
    aws        = { source = "hashicorp/aws", version = "~> 5.0" }
    kubernetes = { source = "hashicorp/kubernetes", version = "~> 2.23" }
  }
  backend "s3" {}
}

provider "aws" {
  region              = var.aws_region
  allowed_account_ids = [var.aws_account_id]
}

provider "kubernetes" {
  host                   = data.terraform_remote_state.platform.outputs.eks_cluster_endpoint
  cluster_ca_certificate = base64decode(data.terraform_remote_state.platform.outputs.eks_cluster_ca_certificate)
  exec {
    api_version = "client.authentication.k8s.io/v1beta1"
    command     = "aws"
    args        = ["eks", "get-token", "--cluster-name", data.terraform_remote_state.platform.outputs.eks_cluster_name, "--region", var.aws_region]
  }
}

variable "environment" {
  type = string
  validation {
    condition     = contains(["dev", "prod"], var.environment)
    error_message = "Only dev and prod are supported."
  }
}
variable "aws_region" { type = string }
variable "aws_account_id" {
  type = string
  validation {
    condition     = can(regex("^[0-9]{12}$", var.aws_account_id))
    error_message = "Supply the verified AWS account ID."
  }
}
variable "emitter_image" {
  type    = string
  default = ""
  validation {
    condition     = var.emitter_image == "" || can(regex("@sha256:[a-f0-9]{64}$", var.emitter_image))
    error_message = "Emitter image must use an immutable SHA-256 digest."
  }
}
variable "worker_image" {
  type    = string
  default = ""
  validation {
    condition     = var.worker_image == "" || can(regex("^${var.aws_account_id}\\.dkr\\.ecr\\.${var.aws_region}\\.amazonaws\\.com/adp-${var.environment}-insights-worker@sha256:[a-f0-9]{64}$", var.worker_image))
    error_message = "Worker image must use the selected account's immutable worker repository and SHA-256 digest."
  }
}
variable "enable_worker_repository" {
  type        = bool
  default     = false
  description = "Operator-approved first-time worker repository creation; default infrastructure stages do not create it."
}
variable "enable_collector_repository" {
  type        = bool
  default     = false
  description = "Create the persistent Go collector image repository before installing collection cells."
}
variable "deployment_role_boundaries" {
  type        = map(string)
  default     = {}
  nullable    = false
  description = "Exact Insights role-to-boundary entries approved in the operator-owned automation workload inventory."
  validation {
    condition = alltrue([for role, boundary in var.deployment_role_boundaries :
      can(regex("^arn:aws:iam::[0-9]{12}:role/adp-(dev|prod)-insights-(emitter|distiller|worker-reader)$", role)) &&
      can(regex("^arn:aws:iam::[0-9]{12}:policy/[A-Za-z0-9_/-]+$", boundary))
    ])
    error_message = "Supply exact Insights role ARNs and non-null operator-approved boundary policy ARNs, without wildcards."
  }
}
variable "distiller_image" {
  type    = string
  default = ""
  validation {
    condition     = var.distiller_image == "" || can(regex("@sha256:[a-f0-9]{64}$", var.distiller_image))
    error_message = "Distiller image must use an immutable SHA-256 digest."
  }
}
variable "github_api_cidrs" {
  type    = list(string)
  default = []
  validation {
    condition     = alltrue([for cidr in var.github_api_cidrs : can(cidrhost(cidr, 0)) && cidr != "0.0.0.0/0"])
    error_message = "Provide specific GitHub API egress CIDRs; unrestricted egress is forbidden."
  }
}

variable "l5_consumer_verification_keys" {
  type        = map(string)
  default     = {}
  description = "Gateway public Ed25519 verification keys only; never private signing material."
  validation {
    condition = alltrue([for key in values(var.l5_consumer_verification_keys) :
      startswith(key, "-----BEGIN PUBLIC KEY-----") && !strcontains(key, "PRIVATE KEY")
    ])
    error_message = "Only public verification keys may be distributed to Insights."
  }
}

variable "l5_authority_gateway_url" {
  type        = string
  default     = "http://bedrockgateway.adp-gateway.svc.cluster.local:80"
  description = "Private Gateway authority callback; network policy permits only Gateway pods."
  validation {
    condition     = can(regex("^https?://[a-z0-9.-]+(:[0-9]+)?$", var.l5_authority_gateway_url))
    error_message = "Provide a private origin without credentials, query, fragment, or path."
  }
}

variable "insights_gateway_url" {
  type        = string
  default     = ""
  description = "Operator-approved HTTPS Gateway base URL for registry authorization, including its API path when deployed behind a proxy."
  validation {
    condition     = var.insights_gateway_url == "" || can(regex("^https://[a-z0-9.-]+(:[0-9]+)?(/[a-zA-Z0-9_-]+)*$", var.insights_gateway_url))
    error_message = "Registry authority requires a protected HTTPS base URL without credentials, query, fragment or traversal."
  }
}

variable "insights_service_gateway_url" {
  type        = string
  default     = ""
  description = "Explicit IAM-authenticated Gateway base URL for internal continuous collection routes."
  validation {
    condition     = var.insights_service_gateway_url == "" || can(regex("^https://[a-z0-9.-]+(:[0-9]+)?(/[a-zA-Z0-9_-]+)*$", var.insights_service_gateway_url))
    error_message = "Provide an explicit HTTPS authority without credentials, query, fragment or traversal."
  }
}

variable "insights_export_gateway_url" {
  type        = string
  default     = ""
  description = "Explicit IAM-authenticated Gateway base URL for delegated export routes, including the agent prefix where required."
  validation {
    condition     = var.insights_export_gateway_url == "" || can(regex("^https://[a-z0-9.-]+(:[0-9]+)?(/[a-zA-Z0-9_-]+)*$", var.insights_export_gateway_url))
    error_message = "Provide an explicit HTTPS authority without credentials, query, fragment or traversal."
  }
}

variable "insights_admission_enabled" {
  type        = bool
  default     = false
  description = "Enable authenticated sealed-batch admission after workload IAM and source authority are ready."
}

variable "insights_source_refresh_enabled" {
  type        = bool
  default     = false
  description = "Install the optional one-minute Insights controller for an admitted collector cell."
}

variable "insights_continuous_iam_admitted" {
  type        = bool
  default     = false
  nullable    = false
  description = "Preserve operator-admitted continuous worker permissions independently of controller installation. This changes IAM only; source authorization and runtime activation remain separate."
}

variable "insights_native_refresh_enabled" {
  type        = bool
  default     = false
  description = "Admit native source publication with current signed service selections and scoped evidence uploads."
}

variable "insights_cell_id" {
  type        = string
  default     = ""
  description = "Existing authorized collector cell selected for the optional controller."
  validation {
    condition     = var.insights_cell_id == "" || can(regex("^[a-zA-Z0-9_-]{1,36}$", var.insights_cell_id))
    error_message = "Provide an existing collector cell identifier, not a token or grant list."
  }
}

variable "insights_additional_cell_ids" {
  type        = set(string)
  default     = []
  nullable    = false
  description = "Additional registered, controller-authorized project cells. Each gets an independent recurring job; source policies still govern collection."
  validation {
    condition = length(var.insights_additional_cell_ids) <= 19 && alltrue([
      for cell in var.insights_additional_cell_ids : can(regex("^[a-z0-9]([a-z0-9-]{0,34}[a-z0-9])?$", cell)) && cell != "primary" && cell != var.insights_cell_id
    ])
    error_message = "Provide at most 19 distinct additional cell IDs, excluding the primary cell."
  }
}

variable "insights_dataset_publication_enabled" {
  type        = bool
  default     = false
  description = "Enable the worker's authenticated immutable dataset publisher. Does not enable a collection schedule."
}

variable "insights_story_trace_enabled" {
  type        = bool
  default     = false
  description = "Enable the worker's currently authorized story/history reader."
}

variable "worker_cursor_secret_name" {
  type        = string
  default     = ""
  description = "Existing adp-insights Kubernetes Secret containing cursor-signing-key. Secret material is never a Terraform input."
  validation {
    condition     = var.worker_cursor_secret_name == "" || can(regex("^[a-z0-9]([-a-z0-9]*[a-z0-9])?$", var.worker_cursor_secret_name))
    error_message = "Supply a Kubernetes Secret name, not secret material."
  }
}

variable "insights_profile_url" {
  type        = string
  default     = ""
  description = "Operator-approved HTTPS Profile source origin."
  validation {
    condition     = var.insights_profile_url == "" || can(regex("^https://[a-z0-9.-]+(:[0-9]+)?(/[a-zA-Z0-9_/-]+)?$", var.insights_profile_url))
    error_message = "Registry Profile source requires a protected HTTPS URL."
  }
}

variable "insights_catalog_url" {
  type        = string
  default     = ""
  description = "Operator-approved HTTPS catalog source origin."
  validation {
    condition     = var.insights_catalog_url == "" || can(regex("^https://[a-z0-9.-]+(:[0-9]+)?(/[a-zA-Z0-9_/-]+)?$", var.insights_catalog_url))
    error_message = "Registry catalog source requires a protected HTTPS URL."
  }
}

variable "registry_https_addresses" {
  type        = map(set(string))
  default     = {}
  nullable    = false
  description = "Operator-admitted HTTPS origins mapped to stable destination /32 or /128 addresses. Only configured origins are allowed."
  validation {
    condition = alltrue([for origin, addresses in var.registry_https_addresses :
      can(regex("^https://[a-z0-9.-]+(:[0-9]+)?$", origin)) &&
      try(tonumber(regex(":([0-9]+)$", origin)[0]) >= 1 && tonumber(regex(":([0-9]+)$", origin)[0]) <= 65535, true) &&
      length(addresses) > 0 && alltrue([for address in addresses :
        can(cidrhost(address, 0)) && can(regex(strcontains(address, ":") ? "/128$" : "/32$", address)) &&
        !contains(["0.0.0.0/32", "::/128"], address)
      ])
    ])
    error_message = "Admit only HTTPS origins with valid ports and nonempty sets of exact IPv4 /32 or IPv6 /128 destinations, never network ranges."
  }
}

data "terraform_remote_state" "platform" {
  backend = "s3"
  config = {
    bucket = "adp-terraform-state-${var.aws_account_id}"
    key    = "${var.environment}/platform/terraform.tfstate"
    region = var.aws_region
  }
}

data "aws_prefix_list" "s3" {
  name = "com.amazonaws.${var.aws_region}.s3"
}

data "aws_eks_cluster" "insights" {
  name = data.terraform_remote_state.platform.outputs.eks_cluster_name
}

data "aws_vpc_endpoint" "sts" {
  vpc_id       = data.terraform_remote_state.platform.outputs.vpc_id
  service_name = "com.amazonaws.${var.aws_region}.sts"

  lifecycle {
    postcondition {
      condition     = self.vpc_endpoint_type == "Interface" && self.private_dns_enabled && self.state == "available" && length(self.network_interface_ids) > 0
      error_message = "Insights requires the platform's available private-DNS STS interface endpoint with network interfaces."
    }
  }
}

data "aws_network_interface" "sts" {
  for_each = toset(data.aws_vpc_endpoint.sts.network_interface_ids)
  id       = each.value
}

locals {
  prefix      = "adp-${var.environment}-insights"
  oidc_issuer = data.terraform_remote_state.platform.outputs.eks_oidc_issuer
  oidc_arn    = data.terraform_remote_state.platform.outputs.eks_oidc_provider_arn
  images      = { for name, image in { emitter = var.emitter_image, distiller = var.distiller_image, worker = var.worker_image } : name => image if image != "" }
  registry_https_origins = toset([for url in compact([
    var.insights_gateway_url, var.insights_profile_url, var.insights_catalog_url,
    var.insights_source_refresh_enabled ? var.insights_service_gateway_url : "",
    var.insights_source_refresh_enabled && var.insights_native_refresh_enabled ? var.insights_export_gateway_url : "",
    var.emitter_image != "" && startswith(var.l5_authority_gateway_url, "https://") ? var.l5_authority_gateway_url : ""
  ]) : regex("^https://[^/]+", url)])
}
