# =============================================================================
# GitLab CE Infrastructure — Outputs
# =============================================================================

output "instance_id" {
  description = "EC2 instance ID of the GitLab CE server"
  value       = aws_instance.gitlab.id
}

output "instance_private_ip" {
  description = "Private IP address of the GitLab instance"
  value       = aws_instance.gitlab.private_ip
}

output "alb_dns_name" {
  description = "DNS name of the internal ALB"
  value       = aws_lb.gitlab.dns_name
}

output "alb_arn" {
  description = "ARN of the internal ALB"
  value       = aws_lb.gitlab.arn
}

output "gitlab_url" {
  description = "GitLab URL (FQDN via Route53)"
  value       = var.cloudfront_domain != "" ? "https://${var.cloudfront_domain}/gitlab/" : "https://${var.gitlab_domain}"
}

output "target_group_arn" {
  value = aws_lb_target_group.gitlab.arn
}

output "bootstrap_sha256" {
  description = "Hash of the exact selected first-boot script, used to verify retained-host recovery."
  value       = sha256(local.gitlab_user_data)
}

output "bootstrap_script" {
  description = "Selected canonical host bootstrap for explicit SSM convergence; EC2 retains its original birth script."
  sensitive   = true
  value       = local.gitlab_user_data
}

output "release_configuration" {
  description = "Non-secret target inputs preserved by the optional module installer."
  value = {
    instance_type                         = var.instance_type
    root_volume_size                      = var.root_volume_size
    root_volume_type                      = var.root_volume_type
    gitlab_package_version                = var.gitlab_package_version
    gitlab_domain                         = var.gitlab_domain
    route53_zone_name                     = var.route53_zone_name
    create_private_zone                   = var.create_private_zone
    certificate_arn                       = var.certificate_arn
    backup_enabled                        = var.backup_enabled
    container_registry_enabled            = var.container_registry_enabled
    container_registry_domain             = var.container_registry_domain
    home_reconciler_policy_name           = var.home_reconciler_policy_name
    home_reconciler_runtime_reads_enabled = var.home_reconciler_runtime_reads_enabled
    root_password_bootstrap_managed       = var.root_password_bootstrap_managed
    backup_retention_days                 = var.backup_retention_days
    backup_schedule                       = var.backup_schedule
    key_name                              = var.key_name
    runner_group_ids                      = var.runner_group_ids
    runner_registrar_role_name            = var.runner_registrar_role_name
    runner_registrar_admin_role_arns      = var.runner_registrar_admin_role_arns
    runner_ca_exporter_role_name          = var.runner_ca_exporter_role_name
    flow_engine_role_name                 = var.flow_engine_role_name
    runner_manager_role_arns              = var.runner_manager_role_arns
    portal_operator_role_arns             = var.portal_operator_role_arns
  }
}

output "instance_security_group_id" {
  description = "Security group ID attached to the GitLab instance"
  value       = aws_security_group.instance.id
}

output "alb_security_group_id" {
  description = "Security group ID attached to the GitLab ALB"
  value       = aws_security_group.alb.id
}

output "iam_role_arn" {
  description = "ARN of the GitLab instance IAM role"
  value       = aws_iam_role.gitlab.arn
}

output "iam_instance_profile_name" {
  description = "Name of the GitLab instance profile"
  value       = aws_iam_instance_profile.gitlab.name
}

# -----------------------------------------------------------------------------
# Backup
# -----------------------------------------------------------------------------

output "backup_bucket_name" {
  description = "Name of the S3 bucket used for GitLab backups"
  value       = var.backup_enabled ? aws_s3_bucket.backup[0].id : ""
}

output "backup_bucket_arn" {
  description = "ARN of the S3 bucket used for GitLab backups"
  value       = var.backup_enabled ? aws_s3_bucket.backup[0].arn : ""
}

output "gitlab_runner_url" {
  description = "Private HTTPS GitLab runner URL; absent without an ACM certificate"
  value       = var.certificate_arn != "" ? "https://${var.gitlab_domain}${var.cloudfront_domain != "" ? "/gitlab" : ""}" : null
}

output "gitlab_runner_ca_secret_arn" {
  description = "Runner CA Secrets Manager ARN, not the certificate contents"
  value       = var.certificate_arn != "" ? aws_secretsmanager_secret.runner_ca.arn : null
}
