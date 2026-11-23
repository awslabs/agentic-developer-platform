terraform {
  required_version = ">= 1.9"
  backend "s3" {}
  required_providers {
    aws = { source = "hashicorp/aws", version = "~> 5.0" }
    tls = { source = "hashicorp/tls", version = "~> 4.0" }
  }
}

variable "account_id" {
  type = string
  validation {
    condition     = can(regex("^[0-9]{12}$", var.account_id))
    error_message = "Select the exact account that owns the private GitLab endpoint."
  }
}

variable "aws_region" { type = string }

variable "environment" {
  type = string
  validation {
    condition     = can(regex("^[a-z][a-z0-9-]{0,31}$", var.environment))
    error_message = "Use a lowercase environment name of 1 to 32 characters."
  }
}

variable "private_zone_name" {
  type = string
  validation {
    condition = (
      length(var.private_zone_name) <= 253 &&
      can(regex("^([a-z0-9]([a-z0-9-]*[a-z0-9])?\\.)+[a-z0-9]([a-z0-9-]*[a-z0-9])?$", var.private_zone_name))
    )
    error_message = "Use the exact private DNS zone without a trailing dot."
  }
}

variable "gitlab_domain" {
  type = string
  validation {
    condition = (
      length(var.gitlab_domain) <= 253 &&
      can(regex("^([a-z0-9]([a-z0-9-]*[a-z0-9])?\\.)+[a-z0-9]([a-z0-9-]*[a-z0-9])?$", var.gitlab_domain)) &&
      endswith(var.gitlab_domain, ".${var.private_zone_name}")
    )
    error_message = "The exact GitLab hostname must belong to the selected private zone; wildcards and URLs are invalid."
  }
}

provider "aws" {
  region              = var.aws_region
  allowed_account_ids = [var.account_id]
}

# The encrypted, access-controlled backend is the only owner of private keys.
# This CA is scoped to this runner endpoint and is never installed as public or
# operating-system trust. Exporter approval binds its public certificate hash.
resource "tls_private_key" "ca" {
  algorithm = "RSA"
  rsa_bits  = 4096
}

resource "tls_self_signed_cert" "ca" {
  private_key_pem       = tls_private_key.ca.private_key_pem
  is_ca_certificate     = true
  validity_period_hours = 87600
  early_renewal_hours   = 2160
  allowed_uses          = ["cert_signing", "crl_signing", "digital_signature"]
  subject {
    common_name  = "ADP ${var.environment} GitLab runner CA"
    organization = "ADP private GitLab"
  }
}

resource "tls_private_key" "endpoint" {
  algorithm = "RSA"
  rsa_bits  = 2048
}

resource "tls_cert_request" "endpoint" {
  private_key_pem = tls_private_key.endpoint.private_key_pem
  dns_names       = [var.gitlab_domain]
  subject { common_name = var.gitlab_domain }
}

resource "tls_locally_signed_cert" "endpoint" {
  cert_request_pem      = tls_cert_request.endpoint.cert_request_pem
  ca_private_key_pem    = tls_private_key.ca.private_key_pem
  ca_cert_pem           = tls_self_signed_cert.ca.cert_pem
  validity_period_hours = 8760
  early_renewal_hours   = 720
  allowed_uses          = ["digital_signature", "key_encipherment", "server_auth"]
  is_ca_certificate     = false
}

resource "aws_acm_certificate" "endpoint" {
  private_key       = tls_private_key.endpoint.private_key_pem
  certificate_body  = tls_locally_signed_cert.endpoint.cert_pem
  certificate_chain = tls_self_signed_cert.ca.cert_pem
  tags = {
    Project   = "adp", Environment = var.environment, Module = "gitlab-runner-tls",
    ManagedBy = "terraform", Purpose = "private-runner-endpoint"
  }
  lifecycle { create_before_destroy = true }
}

output "certificate_arn" { value = aws_acm_certificate.endpoint.arn }
output "gitlab_domain" { value = var.gitlab_domain }
output "root_certificate_pem" { value = tls_self_signed_cert.ca.cert_pem }
output "root_certificate_sha256" { value = sha256(tls_self_signed_cert.ca.cert_pem) }
output "certificate_validity_end_time" { value = tls_locally_signed_cert.endpoint.validity_end_time }
