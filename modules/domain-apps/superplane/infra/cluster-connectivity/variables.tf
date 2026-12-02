variable "connection_name" {
  type = string
  validation {
    condition     = can(regex("^[a-z][a-z0-9-]{2,39}$", var.connection_name))
    error_message = "Use 3-40 lowercase letters, digits and hyphens, starting with a letter."
  }
}
variable "region" { type = string }
variable "adp_account_id" {
  type = string
  validation {
    condition     = can(regex("^[0-9]{12}$", var.adp_account_id))
    error_message = "Supply the expected ADP AWS account ID."
  }
}
variable "target_account_id" {
  type = string
  validation {
    condition     = can(regex("^[0-9]{12}$", var.target_account_id))
    error_message = "Supply the expected target AWS account ID."
  }
}
variable "adp_profile" { type = string }
variable "target_profile" { type = string }
variable "target_config_file" {
  type    = string
  default = null
}
variable "adp_role_arn" {
  type    = string
  default = null
}
variable "adp_cluster_name" { type = string }
variable "target_cluster_name" { type = string }
variable "adp_subnet_ids" {
  type = list(string)
  validation {
    condition     = length(var.adp_subnet_ids) > 0 && length(toset(var.adp_subnet_ids)) == length(var.adp_subnet_ids)
    error_message = "Supply distinct ADP endpoint subnets, one per selected AZ."
  }
}
variable "target_subnet_ids" {
  type = list(string)
  validation {
    condition     = length(var.target_subnet_ids) > 0 && length(toset(var.target_subnet_ids)) == length(var.target_subnet_ids)
    error_message = "Supply distinct target gateway subnets, one per selected AZ."
  }
}
variable "adp_source_security_group_ids" {
  type = list(string)
  validation {
    condition     = length(var.adp_source_security_group_ids) > 0
    error_message = "Identify the security groups of the actual ADP API/worker callers."
  }
}
variable "accept_ram_invitation" {
  description = "True for sharing outside AWS Organizations; false for organization sharing already enabled by its owner."
  type        = bool
  default     = true
}
