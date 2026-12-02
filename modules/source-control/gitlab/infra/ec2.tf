# =============================================================================
# GitLab CE Infrastructure — EC2 Instance
# =============================================================================

locals {
  gitlab_user_data = templatefile("${path.module}/user_data.sh", {
    gitlab_external_url = var.cloudfront_domain != "" ? "https://${var.cloudfront_domain}/gitlab" : "http://${var.gitlab_domain}"
    backup_bucket_name  = var.backup_enabled ? aws_s3_bucket.backup[0].id : ""
    backup_script = var.backup_enabled ? templatefile("${path.module}/templates/backup_script.sh.tpl", {
      bucket_name = aws_s3_bucket.backup[0].id
    }) : ""
    gitlab_domain          = var.gitlab_domain
    cloudfront_domain      = var.cloudfront_domain
    registry_configuration = var.container_registry_enabled ? templatefile("${path.module}/templates/container_registry.rb.tpl", { registry_host = var.container_registry_domain }) : ""
    environment            = var.environment
    aws_region             = var.aws_region
    gitlab_package_version = var.gitlab_package_version
    portal_sso_enabled     = var.portal_sso_enabled
    portal_sso_setup       = file("${path.module}/../scripts/configure-portal-sso.py")
    portal_sso_guard       = file("${path.module}/templates/adp_jwt_validation.rb")
    cli_oauth_guard        = file("${path.module}/templates/adp_cli_oauth.rb")
    # Scopes GitLab's monitoring_whitelist to the VPC instead of 0.0.0.0/0
    # (issue #5685). The ALB's own health check probes nginx's /-/health and does
    # not consult this allowlist, so narrowing it cannot affect target health.
    vpc_cidr_block = local.vpc_cidr_block
  })
}

resource "aws_instance" "gitlab" {
  # First boot reads these parameters and uses these permissions immediately.
  # Terraform must complete their creation before launching the instance.
  depends_on = [
    aws_ssm_parameter.oidc_client_id,
    aws_ssm_parameter.oidc_client_secret,
    aws_ssm_parameter.oidc_issuer,
    aws_ssm_parameter.gitlab_url,
    aws_iam_role_policy.ssm_oidc,
    aws_iam_role_policy.instance_portal_sso,
    aws_iam_role_policy.s3_backup_managed,
    aws_iam_role_policy_attachment.ssm,
    aws_secretsmanager_secret_policy.reconciler_admin,
    aws_secretsmanager_secret_policy.gitlab_root_password,
    aws_security_group_rule.secretsmanager_endpoint_from_gitlab,
  ]
  ami                    = data.aws_ami.ubuntu.id
  instance_type          = var.instance_type
  subnet_id              = local.private_subnets[0]
  vpc_security_group_ids = [aws_security_group.instance.id]
  iam_instance_profile   = aws_iam_instance_profile.gitlab.name
  key_name               = var.key_name != "" ? var.key_name : null

  # GitLab is stateful. Birth user-data is immutable: stop/start does not rerun
  # cloud-init and can erase the original failure status. The canonical driver
  # explicitly converges selected host artifacts over SSM, including narrowly
  # verified first-boot repair, while retaining repositories and credentials.
  user_data_replace_on_change = false

  # Cloud-init accepts gzip payloads; EC2 limits the decoded upload to 16 KiB.
  user_data_base64 = base64gzip(local.gitlab_user_data)

  root_block_device {
    volume_size           = var.root_volume_size
    volume_type           = var.root_volume_type
    encrypted             = true
    delete_on_termination = false

    tags = merge(local.common_tags, {
      Name    = "${local.name_prefix}-root"
      Service = "storage"
    })
  }

  metadata_options {
    http_endpoint               = "enabled"
    http_tokens                 = "required" # IMDSv2 only
    http_put_response_hop_limit = 1
  }

  tags = merge(local.common_tags, {
    Name    = "${local.name_prefix}-instance"
    Service = "compute"
  })

  lifecycle {
    ignore_changes = [ami, user_data_base64]
  }
}
