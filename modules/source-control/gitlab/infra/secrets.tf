# =============================================================================
# GitLab CE Infrastructure — Secrets Manager (Break-Glass Access)
# =============================================================================
# Stores the GitLab root password in Secrets Manager for break-glass access.
# The one-shot installer stores a generated credential directly in this
# container and applies it through the local Rails console. It never appears
# in user data, Terraform state, command arguments or SSM command output.
# =============================================================================

resource "aws_secretsmanager_secret" "gitlab_root_password" {
  name                    = "adp/${var.environment}/gitlab-root-password"
  description             = var.root_password_bootstrap_managed ? "Break-glass root password for GitLab instance; populated by the private host bootstrap." : "Break-glass root password for GitLab instance. Rotate before internet exposure."
  recovery_window_in_days = 30

  tags = merge(local.common_tags, {
    Component = "gitlab"
    Purpose   = "break-glass"
  })
}

resource "aws_secretsmanager_secret_policy" "gitlab_root_password" {
  count      = local.portal_wiring_enabled && var.root_password_bootstrap_managed ? 1 : 0
  secret_arn = aws_secretsmanager_secret.gitlab_root_password.arn
  policy = jsonencode({ Version = "2012-10-17", Statement = [{
    Sid       = "DenyUntrustedBreakGlassAccess", Effect = "Deny", Principal = "*",
    Action    = ["secretsmanager:GetSecretValue", "secretsmanager:PutSecretValue"], Resource = "*",
    Condition = { ArnNotEquals = { "aws:PrincipalArn" = concat([aws_iam_role.gitlab.arn], var.portal_operator_role_arns) } }
  }] })
}

removed {
  from = aws_secretsmanager_secret_version.gitlab_root_password
  lifecycle {
    destroy = false
  }
}
