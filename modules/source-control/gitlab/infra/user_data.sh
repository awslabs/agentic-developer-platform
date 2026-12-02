#!/bin/bash
# =============================================================================
# GitLab CE Omnibus Installation — Cloud-Init User Data
# =============================================================================
# Installs the exact GitLab CE package selected by the release configuration
# via the official Omnibus package on Ubuntu 22.04 LTS.
# ALB terminates TLS, so GitLab listens on HTTP:80 only.
# =============================================================================
set -euo pipefail

export DEBIAN_FRONTEND=noninteractive
unset EXTERNAL_URL

# Only the evidence-checked first-boot helper selects this recovery path.
RECOVER_INITIAL_PACKAGE=false
if [ "$#" -gt 0 ]; then
  if [ "$#" -ne 1 ] || [ "$1" != "--complete-initial-package" ]; then
    echo "ERROR: Unsupported first-boot argument" >&2
    exit 1
  fi
  RECOVER_INITIAL_PACKAGE=true
fi

# Prepare the serving configuration before invoking the package hooks. The
# EXTERNAL_URL install shortcut can reconfigure before our HTTP/proxy settings
# exist, attempting ACME validation against the existing CloudFront hostname.
install -d -m 0755 /etc/gitlab
touch /etc/gitlab/skip-auto-reconfigure
touch /etc/gitlab/gitlab.rb
chmod 0600 /etc/gitlab/gitlab.rb
# Keep one external_url assignment when completing a failed initial package hook.
sed -i "/^external_url[[:space:]]/d" /etc/gitlab/gitlab.rb

# -----------------------------------------------------------------------------
# Configure GitLab — ALB terminates TLS, GitLab listens on HTTP:80
# -----------------------------------------------------------------------------
cat >> /etc/gitlab/gitlab.rb <<'GITLAB_CONFIG'

external_url '${gitlab_external_url}'

# ALB handles TLS termination; GitLab serves HTTP only
nginx['listen_port'] = 80
nginx['listen_https'] = false
letsencrypt['enable'] = false

# Trust the ALB's X-Forwarded headers
nginx['proxy_set_headers'] = {
  "X-Forwarded-Proto" => "https",
  "X-Forwarded-Ssl" => "on"
}

# Monitoring endpoint allowlist (Issue #5685).
#
# Scoped to the VPC CIDR instead of 0.0.0.0/0. This governs GitLab's own
# monitoring endpoints (/-/metrics, /-/metrics/system, /-/readiness and
# /-/liveness) at the Rails layer.
#
# Be precise about what this does and does not do: every request arrives via the
# ALB, so Rails sees the ALB's private address as the client either way — this
# narrowing does NOT by itself refuse an anonymous public request. The control
# that does is the fixed-response rules on the ALB's CloudFront-facing HTTP
# listener (see alb.tf), which refuse the /gitlab-prefixed public form of these
# paths while the VPC-only HTTPS listener remains available to operators.
#
# It is still worth setting: the config no longer declares the endpoints
# world-readable, and it bounds the exposure if the instance is ever reachable
# by a route that does not pass through the ALB.
#
# NOTE: the ALB target-group health check probes /-/health, which nginx answers
# directly via custom_gitlab_server_config below. It does not pass through this
# Rails allowlist, so narrowing this cannot affect target health.
gitlab_rails['monitoring_whitelist'] = ['${vpc_cidr_block}']

# Custom nginx health endpoint for ALB health checks.
# Returns 200 directly from nginx regardless of Host header,
# avoiding Rails 404 when ALB probes via private IP.
nginx['custom_gitlab_server_config'] = "location /-/health {\n  access_log off;\n  return 200 'OK';\n}\n"
GITLAB_CONFIG

# -----------------------------------------------------------------------------
# CloudFront relative_url_root mode (when cloudfront_domain is set)
# -----------------------------------------------------------------------------
%{ if cloudfront_domain != "" ~}
cat >> /etc/gitlab/gitlab.rb <<'GITLAB_CF_CONFIG'

# CloudFront path-based routing — GitLab served at /gitlab
gitlab_rails['relative_url_root'] = "/gitlab"
nginx['relative_url_root'] = "/gitlab"
GITLAB_CF_CONFIG
%{ endif ~}

%{ if registry_configuration != "" ~}
cat > /etc/gitlab/adp-container-registry.rb <<'ADP_REGISTRY_CONFIG'
${registry_configuration}
ADP_REGISTRY_CONFIG
chmod 0600 /etc/gitlab/adp-container-registry.rb
cat >> /etc/gitlab/gitlab.rb <<'ADP_REGISTRY_INCLUDE'

from_file '/etc/gitlab/adp-container-registry.rb'
ADP_REGISTRY_INCLUDE
%{ endif ~}

# A failed initial converge can leave public_attributes.json incomplete. The
# vendor upgrade hook checks it before honoring skip-auto-reconfigure, and any
# apt action can retry that hook. Complete the safe configuration first, only
# after the canonical helper has verified the original package-hook failure.
if [ "$RECOVER_INITIAL_PACKAGE" = true ]; then
  gitlab-ctl reconfigure
fi

# -----------------------------------------------------------------------------
# System updates and dependencies
# -----------------------------------------------------------------------------
apt-get update -y
apt-get install -y curl openssh-server ca-certificates tzdata perl postfix

# -----------------------------------------------------------------------------
# Install GitLab CE Omnibus repository
# -----------------------------------------------------------------------------
# The endpoint is mutable. Pin reviewed content locally and refuse execution if
# GitLab changes it; updating this digest requires reviewing the new script.
GITLAB_REPO_SHA256="3f6a403e8564c5c2d6d02d6deb3ba8af7a47ab0df986f86e1c4c327162e8d30b"
GITLAB_REPO_SCRIPT=$(mktemp /tmp/gitlab-repo-setup.XXXXXX)
trap 'rm -f "$GITLAB_REPO_SCRIPT"' EXIT
if ! curl -fsSL https://packages.gitlab.com/install/repositories/gitlab/gitlab-ce/script.deb.sh -o "$GITLAB_REPO_SCRIPT"; then
  echo "ERROR: Failed to download GitLab repository setup script" >&2
  rm -f "$GITLAB_REPO_SCRIPT"
  exit 1
fi
if ! printf '%s  %s\n' "$GITLAB_REPO_SHA256" "$GITLAB_REPO_SCRIPT" | sha256sum --check --status; then
  echo "ERROR: GitLab repository installer checksum mismatch; refusing execution" >&2
  rm -f "$GITLAB_REPO_SCRIPT"
  exit 1
fi
bash "$GITLAB_REPO_SCRIPT"
rm -f "$GITLAB_REPO_SCRIPT"

# -----------------------------------------------------------------------------
# Install GitLab CE only after its serving configuration is present. Clear an
# inherited EXTERNAL_URL too; package installation must not use that shortcut.
# -----------------------------------------------------------------------------
env -u EXTERNAL_URL apt-get install -y gitlab-ce='${gitlab_package_version}'
rm -f /etc/gitlab/skip-auto-reconfigure

# -----------------------------------------------------------------------------
# OIDC Configuration — Fetch credentials from SSM and configure OmniAuth
# -----------------------------------------------------------------------------

# Install AWS CLI for SSM parameter retrieval
apt-get install -y awscli

OIDC_CLIENT_ID=$(aws ssm get-parameter \
  --name "/adp/${environment}/gitlab/oidc-client-id" \
  --region "${aws_region}" \
  --query "Parameter.Value" --output text)

OIDC_CLIENT_SECRET=$(aws ssm get-parameter \
  --name "/adp/${environment}/gitlab/oidc-client-secret" \
  --region "${aws_region}" \
  --with-decryption \
  --query "Parameter.Value" --output text)

OIDC_ISSUER=$(aws ssm get-parameter \
  --name "/adp/${environment}/gitlab/oidc-issuer" \
  --region "${aws_region}" \
  --query "Parameter.Value" --output text)

%{ if cloudfront_domain != "" ~}
OIDC_REDIRECT_URI="https://${cloudfront_domain}/gitlab/users/auth/openid_connect/callback"
%{ else ~}
OIDC_REDIRECT_URI="https://${gitlab_domain}/users/auth/openid_connect/callback"
%{ endif ~}

cat >> /etc/gitlab/gitlab.rb <<OIDC_CONFIG

# =============================================================================
# OmniAuth OIDC — Cognito Integration (Issue #3323)
# =============================================================================
gitlab_rails['omniauth_enabled'] = true
gitlab_rails['omniauth_allow_single_sign_on'] = ['openid_connect']
gitlab_rails['omniauth_auto_sign_in_with_provider'] = :openid_connect
gitlab_rails['omniauth_block_auto_created_users'] = false
gitlab_rails['omniauth_providers'] = [
  {
    name: "openid_connect",
    label: "ADP (Cognito)",
    args: {
      name: "openid_connect",
      scope: ["openid", "email", "profile"],
      response_type: "code",
      issuer: "$OIDC_ISSUER",
      discovery: true,
      client_auth_method: "basic",
      uid_field: "sub",
      client_options: {
        identifier: "$OIDC_CLIENT_ID",
        secret: "$OIDC_CLIENT_SECRET",
        redirect_uri: "$OIDC_REDIRECT_URI"
      }
    }
  }
]
OIDC_CONFIG

# -----------------------------------------------------------------------------
# Reconfigure GitLab with updated settings (includes OIDC)
# -----------------------------------------------------------------------------
gitlab-ctl reconfigure

%{ if portal_sso_enabled ~}
apt-get install -y python3-boto3
install -d -m 0700 /opt/adp-gitlab
cat > /opt/adp-gitlab/configure-portal-sso.py <<'ADP_SSO_SETUP'
${portal_sso_setup}
ADP_SSO_SETUP
cat > /opt/adp-gitlab/adp_jwt_validation.rb <<'ADP_SSO_GUARD'
${portal_sso_guard}
ADP_SSO_GUARD
cat > /opt/adp-gitlab/adp_cli_oauth.rb <<'ADP_CLI_GUARD'
${cli_oauth_guard}
ADP_CLI_GUARD
python3 /opt/adp-gitlab/configure-portal-sso.py \
  --environment '${environment}' --region '${aws_region}' \
  --portal-url 'https://${cloudfront_domain}' \
  --guard-file /opt/adp-gitlab/adp_jwt_validation.rb
%{ endif ~}

# -----------------------------------------------------------------------------
# Seed "Back to ADP Dashboard" appearance header (CloudFront mode only)
# -----------------------------------------------------------------------------
%{ if cloudfront_domain != "" ~}
gitlab-rails runner "
  appearance = Appearance.first_or_initialize
  appearance.update!(
    header_message: '<a href=\"/\" style=\"color:#fff;text-decoration:none;font-size:13px;\">&larr; ADP Dashboard</a>',
    header_message_html: '<a href=\"/\" style=\"color:#fff;text-decoration:none;font-size:13px;\">&larr; ADP Dashboard</a>'
  )
"
%{ endif ~}

# -----------------------------------------------------------------------------
# Install backup script (if backup bucket is configured)
# -----------------------------------------------------------------------------
%{ if backup_bucket_name != "" ~}
mkdir -p /opt/gitlab-backup
cat > /opt/gitlab-backup/backup.sh <<'BACKUP_SCRIPT'
${backup_script}
BACKUP_SCRIPT
chmod +x /opt/gitlab-backup/backup.sh

# The Terraform-owned SSM maintenance window is the single backup scheduler.
# A second local cron would run a duplicate backup at the same time.
%{ endif ~}

# -----------------------------------------------------------------------------
# Signal completion
# -----------------------------------------------------------------------------
echo "GitLab CE $(dpkg -l gitlab-ce | awk '/gitlab-ce/{print $3}') installed with OIDC" > /var/log/gitlab-install.log
