#!/usr/bin/env bash
set -euo pipefail

# =============================================================================
# deploy.sh — End-to-end ADP deployment (gateway + webhook agents)
# =============================================================================
# A single script that deploys ADP from zero to a working platform with agents.
# Wraps deploy-all.sh for infrastructure, gateway, frontend, broker, admin
# bootstrap and the webhook/agent-factory stack, with shared recovery checkpoints.
#
# GitHub App registration is handled via the platform UI after deployment:
#   Settings → Connections → 'Set up GitHub App'
#
# Usage:
#   export AWS_PROFILE=<profile> AWS_REGION=<region>
#   ./deploy.sh [options]
#
# Options:
#   --aws-profile PROFILE  AWS named profile (overrides inherited credentials)
#   --confirm-destructive  Authorize destructive plans (requires --update)
#   --allow-known-claude-gap  Accept only the reviewed Claude pricing source gap
#   --migrate-workers FILE  Migrate workers using reviewed live qualification evidence
#   --resume               Resume this checkout’s interrupted deployment
#   --from PHASE           Rerun a named phase and all later phases
#   --update               Upgrade an existing deployment (no fresh setup)
#   --reuse-images-from PROFILE  Copy unchanged release images from this AWS profile (update + release only)
#   --release VERSION      Install or upgrade a published aws-e/adp GitHub Release tag
#   --env ENV              Environment (default: dev)
#   --region REGION        Target AWS region (default: us-east-1, or AWS_REGION env)
#   --local                Use local Docker builds instead of CodeBuild
#   --skip-agents          Deploy gateway only, skip webhook agent stack
#   --agent-factory-only   Upgrade factory + webhook stack (requires --update)
#   --dry-run              Show what would be done without executing
#   --anthropic-use-case FILE  Organization first-use JSON, used only when needed
#   --l5-source-config FILE  Explicit Product source installer manifest (operator authority)
#   --product-profile on|off  Select Product profiles (fresh default: off; updates preserve selection)
#   --product-onboarding on|off  Select guided Product onboarding (requires profiles)
#   --gitlab on|off         Select the optional GitLab installation (fresh default: off)
#   --gitlab-only           Add/update GitLab on the existing platform (requires --update)
#   --gitlab-plan-only      Save GitLab plans without applying (requires --gitlab-only)
#   --gitlab-config FILE    Private JSON sizing, DNS and backup options
#   --dev-box-config FILE   Private JSON Dev Box target, network, model and limits
#   --include-worker-door  Include the installed stored-content Door in --update --dev-box-only
#   --recover-preapply-from FILE  Retain a reviewed interrupted pre-apply context in a new full update
#
# The script automatically rewrites environments/*.tfvars to match the target
# region and account. Works with any AWS region (us-east-1, us-west-2, eu-west-1, etc.)
#
# Prerequisites: aws-cli v2, terraform >= 1.14, kubectl, node >= 22, docker (if --local)
# =============================================================================

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT_DIR="$SCRIPT_DIR"
PLATFORM_SCRIPTS="$ROOT_DIR/platform/scripts"
source "$PLATFORM_SCRIPTS/deploy-prerequisites.sh"

DEPLOY_START=$(date +%s)
echo "============================================================================="
echo "Deploy started at: $(date -u '+%Y-%m-%d %H:%M:%S UTC')"

ENVIRONMENT="${ENVIRONMENT:-dev}"
AWS_REGION="${AWS_REGION:-us-east-1}"
LOCAL_MODE=false
SKIP_AGENTS=false
AGENT_FACTORY_ONLY=false
DRY_RUN=false
UPDATE_MODE=false
RELEASE=""
REUSE_IMAGES_FROM=""
EXTRA_ARGS=()
RESUME=false
RECOVER_PREAPPLY_FROM=""
CONFIRM_DESTRUCTIVE=false
GITLAB_MODE="${ADP_GITLAB:-}"
GITLAB_ONLY=false
GITLAB_PLAN_ONLY=false
DEV_BOX_ONLY=false
INCLUDE_WORKER_DOOR=false
GITLAB_CORE_OPTIONS=false
PRODUCT_PROFILE_MODE=""
PRODUCT_ONBOARDING_MODE=""

while [[ $# -gt 0 ]]; do
  case "$1" in
    --aws-profile)
      [ "$#" -ge 2 ] && [ -n "$2" ] && [[ "$2" != -* ]] || { echo "--aws-profile requires a profile name" >&2; exit 2; }
      export AWS_PROFILE="$2" AWS_DEFAULT_PROFILE="$2"
      # Environment credentials otherwise take precedence in AWS CLI/SDKs.
      # Only clear them when the operator explicitly selects a named profile.
      unset AWS_ACCESS_KEY_ID AWS_SECRET_ACCESS_KEY AWS_SESSION_TOKEN AWS_SECURITY_TOKEN
      unset AWS_ROLE_ARN AWS_WEB_IDENTITY_TOKEN_FILE AWS_ROLE_SESSION_NAME
      shift 2 ;;
    --confirm-destructive) CONFIRM_DESTRUCTIVE=true; EXTRA_ARGS+=("$1"); shift ;;
    --allow-known-claude-gap) GITLAB_CORE_OPTIONS=true; EXTRA_ARGS+=("$1"); shift ;;
    --migrate-workers)
      [ "$#" -ge 2 ] && [[ "$2" != -* ]] || { echo "--migrate-workers requires an evidence file" >&2; exit 2; }
      ADP_WORKER_MIGRATION_EVIDENCE="$(python3 -c 'from pathlib import Path; import sys; print(Path(sys.argv[1]).resolve(strict=True))' "$2")" || exit 2
      export ADP_WORKER_MIGRATION_EVIDENCE; shift 2 ;;
    --resume) RESUME=true; EXTRA_ARGS+=("$1"); shift ;;
    --recover-preapply-from)
      [ "$#" -ge 2 ] && [[ "$2" != -* ]] || { echo "--recover-preapply-from requires a checkpoint" >&2; exit 2; }
      RECOVER_PREAPPLY_FROM=$(python3 -c 'from pathlib import Path; import sys; print(Path(sys.argv[1]).resolve(strict=True))' "$2") || exit 2
      EXTRA_ARGS+=("$1" "$RECOVER_PREAPPLY_FROM"); shift 2 ;;
    --from)
      [ "$#" -ge 2 ] && [[ "$2" != -* ]] || { echo "--from requires a phase" >&2; exit 2; }
      RESUME=true; EXTRA_ARGS+=("$1" "$2"); shift 2 ;;
    --update)        UPDATE_MODE=true; shift ;;
    --reuse-images-from)
      [ "$#" -ge 2 ] && [ -n "$2" ] && [[ "$2" != -* ]] || { echo "--reuse-images-from requires a profile" >&2; exit 2; }
      REUSE_IMAGES_FROM="$2"; EXTRA_ARGS+=("$1" "$2"); shift 2 ;;
    --release)
      [ "$#" -ge 2 ] && [ -n "$2" ] && [[ "$2" != -* ]] || { echo "--release requires a release tag" >&2; exit 2; }
      RELEASE="$2"; shift 2 ;;
    --env)           ENVIRONMENT="$2"; shift 2 ;;
    --region)        AWS_REGION="$2"; shift 2 ;;
    --local)         LOCAL_MODE=true; shift ;;
    --skip-agents)   SKIP_AGENTS=true; shift ;;
    --agent-factory-only) AGENT_FACTORY_ONLY=true; EXTRA_ARGS+=("$1"); shift ;;
    # Chat rollout mode (#7899): retire (default) | delegated | keep-legacy;
    # delegated requires the qualification/exception record reference.
    --chat|--chat-exception)
      [ "$#" -ge 2 ] && [ -n "$2" ] && [[ "$2" != -* ]] || { echo "$1 requires a value" >&2; exit 2; }
      GITLAB_CORE_OPTIONS=true; EXTRA_ARGS+=("$1" "$2"); shift 2 ;;
    # Dev Box (#7998): optional module; on|off, or --dev-box-only for an existing environment.
    --dev-box)
      [ "$#" -ge 2 ] && [[ "$2" =~ ^(on|off)$ ]] || { echo "--dev-box requires on or off" >&2; exit 2; }
      GITLAB_CORE_OPTIONS=true; EXTRA_ARGS+=("$1" "$2"); shift 2 ;;
    --dev-box-only)  DEV_BOX_ONLY=true; EXTRA_ARGS+=("$1"); shift ;;
    --include-worker-door) INCLUDE_WORKER_DOOR=true; EXTRA_ARGS+=("$1"); shift ;;
    --dev-box-config)
      [ "$#" -ge 2 ] && [[ "$2" != -* ]] || { echo "--dev-box-config requires a private JSON file" >&2; exit 2; }
      DEV_BOX_CONFIG=$(python3 -c 'from pathlib import Path; import sys; print(Path(sys.argv[1]).expanduser().resolve(strict=True))' "$2") || exit 2
      GITLAB_CORE_OPTIONS=true; EXTRA_ARGS+=("$1" "$DEV_BOX_CONFIG"); shift 2 ;;
    --gitlab)
      [ "$#" -ge 2 ] && [[ "$2" =~ ^(on|off)$ ]] || { echo "--gitlab requires on or off" >&2; exit 2; }
      GITLAB_MODE="$2"; EXTRA_ARGS+=("$1" "$2"); shift 2 ;;
    --gitlab-only) GITLAB_ONLY=true; EXTRA_ARGS+=("$1"); shift ;;
    --gitlab-plan-only) GITLAB_PLAN_ONLY=true; EXTRA_ARGS+=("$1"); shift ;;
    --gitlab-config)
      [ "$#" -ge 2 ] && [[ "$2" != -* ]] || { echo "--gitlab-config requires a private JSON file" >&2; exit 2; }
      GITLAB_CONFIG=$(python3 -c 'from pathlib import Path; import sys; print(Path(sys.argv[1]).expanduser().resolve(strict=True))' "$2") || exit 2
      EXTRA_ARGS+=("$1" "$GITLAB_CONFIG"); shift 2 ;;
    --product-profile)
      [ "$#" -ge 2 ] && [[ "$2" =~ ^(on|off)$ ]] || { echo "--product-profile requires on or off" >&2; exit 2; }
      PRODUCT_PROFILE_MODE="$2"; GITLAB_CORE_OPTIONS=true; EXTRA_ARGS+=("$1" "$2"); shift 2 ;;
    --product-onboarding)
      [ "$#" -ge 2 ] && [[ "$2" =~ ^(on|off)$ ]] || { echo "--product-onboarding requires on or off" >&2; exit 2; }
      PRODUCT_ONBOARDING_MODE="$2"; GITLAB_CORE_OPTIONS=true; EXTRA_ARGS+=("$1" "$2"); shift 2 ;;
    --l5-source-config)
      [ "$#" -ge 2 ] && [[ "$2" != -* ]] || { echo "--l5-source-config requires a private manifest" >&2; exit 2; }
      ADP_L5_SOURCE_SETUP_CONFIG="$(python3 -c 'from pathlib import Path; import sys; print(Path(sys.argv[1]).resolve(strict=True))' "$2")" || exit 2
      export ADP_L5_SOURCE_SETUP_CONFIG; shift 2 ;;
    --dry-run)       DRY_RUN=true; shift ;;
    --anthropic-use-case)
      [ "$#" -ge 2 ] || { echo "--anthropic-use-case requires a JSON file" >&2; exit 2; }
      export ADP_BEDROCK_USE_CASE_FILE="$2"
      shift 2 ;;
    -h|--help)       sed -n '/# deploy.sh/,/# The script/p' "$0"; exit 0 ;;
    *) echo "Unknown arg: $1" >&2; exit 2 ;;
  esac
done

if [ -n "$RECOVER_PREAPPLY_FROM" ] && { [ "$UPDATE_MODE" = false ] || [ -n "$RELEASE" ] || [ "$SKIP_AGENTS" = true ] || [ "$AGENT_FACTORY_ONLY" = true ] || [ "$DEV_BOX_ONLY" = true ] || [ "$GITLAB_ONLY" = true ]; }; then
  echo "--recover-preapply-from requires a full --update from a reviewed checkout" >&2; exit 2
fi
if [ "$INCLUDE_WORKER_DOOR" = true ] && { [ "$UPDATE_MODE" = false ] || [ "$SKIP_AGENTS" = true ] || [ "$AGENT_FACTORY_ONLY" = true ] || [ "$GITLAB_ONLY" = true ]; }; then
  echo "--include-worker-door requires --update with full or --dev-box-only scope" >&2; exit 2
fi
if [ "$PRODUCT_ONBOARDING_MODE" = on ] && [ "$PRODUCT_PROFILE_MODE" = off ]; then
  echo "Guided Product onboarding requires Product profiles; --product-onboarding on conflicts with --product-profile off" >&2; exit 2
fi
if [ "$GITLAB_MODE" = on ] && [ "$PRODUCT_PROFILE_MODE" = off ]; then
  echo "GitLab Product homes require Product profiles; --gitlab on conflicts with --product-profile off" >&2; exit 2
fi
if [ "$GITLAB_ONLY" = true ] && { [ "$UPDATE_MODE" = false ] || [ "$SKIP_AGENTS" = true ] || [ "$AGENT_FACTORY_ONLY" = true ] || [ "$DEV_BOX_ONLY" = true ] || [ "$GITLAB_MODE" = off ]; }; then
  echo "--gitlab-only requires --update and cannot combine with another scope or --gitlab off" >&2; exit 2
fi
if [ "$GITLAB_PLAN_ONLY" = true ] && [ "$GITLAB_ONLY" = false ]; then
  echo "--gitlab-plan-only requires --gitlab-only --update" >&2; exit 2
fi
if [ "$GITLAB_ONLY" = true ] && { [ -n "$REUSE_IMAGES_FROM" ] || [ "$LOCAL_MODE" = true ] || [ "$CONFIRM_DESTRUCTIVE" = true ] || [ "$GITLAB_CORE_OPTIONS" = true ]; }; then
  echo "--gitlab-only does not rebuild core images or authorize destructive plans" >&2; exit 2
fi
if [ -n "$REUSE_IMAGES_FROM" ] && { [ "$UPDATE_MODE" = false ] || [ -z "$RELEASE" ]; }; then
  echo "--reuse-images-from requires --update --release" >&2; exit 2
fi
if [ "$AGENT_FACTORY_ONLY" = true ] && { [ "$UPDATE_MODE" = false ] || [ "$SKIP_AGENTS" = true ]; }; then
  echo "--agent-factory-only requires --update and cannot combine with --skip-agents" >&2; exit 2
fi
if [ -n "${ADP_WORKER_MIGRATION_EVIDENCE:-}" ] && { [ "$UPDATE_MODE" = false ] || [ "$SKIP_AGENTS" = true ]; }; then
  echo "--migrate-workers requires a full --update" >&2; exit 2
fi
if [ "$CONFIRM_DESTRUCTIVE" = true ] && [ "$UPDATE_MODE" = false ]; then
  echo "--confirm-destructive requires --update" >&2; exit 2
fi
if [ "$RESUME" = true ] && [ -n "$RELEASE" ]; then
  echo "Resume from the retained release checkout with ./deploy.sh [--update] --resume and the original options" >&2; exit 2
fi

# Selected releases run entirely from their own checkout. Updates must bypass
# all fresh-install mutations below (including tfvars and IAM).
if [ "$UPDATE_MODE" = true ] || [ -n "$RELEASE" ] || [ "$RESUME" = true ]; then
  UPDATE_ARGS=(--env "$ENVIRONMENT" --region "$AWS_REGION" "${EXTRA_ARGS[@]}")
  [ "$UPDATE_MODE" = false ] || UPDATE_ARGS+=(--update)
  [ "$LOCAL_MODE" = false ] || UPDATE_ARGS+=(--local)
  [ "$SKIP_AGENTS" = false ] || UPDATE_ARGS+=(--gateway-only)
  export AWS_REGION ENVIRONMENT AWS_PAGER=""
  if [ -n "$RELEASE" ]; then
    [ "$DRY_RUN" = false ] || UPDATE_ARGS+=(--dry-run)
    # The release runner changes working directory before invoking its scripts.
    if [ -n "${ADP_BEDROCK_USE_CASE_FILE:-}" ]; then
      ADP_BEDROCK_USE_CASE_FILE=$(python3 -c 'import pathlib,sys; print(pathlib.Path(sys.argv[1]).expanduser().resolve())' "$ADP_BEDROCK_USE_CASE_FILE")
      export ADP_BEDROCK_USE_CASE_FILE
    fi
    exec python3 "$PLATFORM_SCRIPTS/upgrade-github-release.py" --release "$RELEASE" "${UPDATE_ARGS[@]}"
  fi
  if [ "$RESUME" = true ]; then
    # Published release launches set these internally. Restore only the fixed
    # build modes from a verified receipt; checkpoints still validate all inputs.
    RESUME_CONTEXT=$(python3 "$PLATFORM_SCRIPTS/release-resume-context.py" \
      --root "$ROOT_DIR" --env "$ENVIRONMENT" --region "$AWS_REGION" --update "$UPDATE_MODE") || exit 2
    if [ "$RESUME_CONTEXT" = github-release ]; then
      export ADP_RELEASE_BUILD=true ADP_PORTABLE_RELEASE_CONFIG=true
    fi
  fi
  if [ "$DRY_RUN" = true ]; then
    printf 'Would run:'; printf ' %q' bash "$PLATFORM_SCRIPTS/deploy-all.sh" "${UPDATE_ARGS[@]}"; printf '\n'
    exit 0
  fi
  exec bash "$PLATFORM_SCRIPTS/deploy-all.sh" "${UPDATE_ARGS[@]}"
fi

# =============================================================================
# Interactive prompts for required arguments not provided
# =============================================================================
if [ -t 0 ] && { [ -z "$AWS_REGION" ] || [ "$AWS_REGION" = "us-east-1" ]; }; then
  echo -n "AWS region [us-east-1]: "
  read -r INPUT_REGION
  [ -n "$INPUT_REGION" ] && AWS_REGION="$INPUT_REGION"
fi

# Keep a relative registration file valid when child scripts change directory.
if [ -n "${ADP_BEDROCK_USE_CASE_FILE:-}" ]; then
  ADP_BEDROCK_USE_CASE_FILE=$(python3 -c 'import pathlib,sys; print(pathlib.Path(sys.argv[1]).expanduser().resolve())' "$ADP_BEDROCK_USE_CASE_FILE")
  export ADP_BEDROCK_USE_CASE_FILE
fi
export AWS_REGION ENVIRONMENT
export AWS_PAGER=""  # Disable interactive pager

RED='\033[0;31m'; GREEN='\033[0;32m'; YELLOW='\033[1;33m'; BLUE='\033[0;34m'; NC='\033[0m'
step()  { echo -e "\n${BLUE}════════════════════════════════════════════════════${NC}"; echo -e "${BLUE}  $1${NC}"; echo -e "${BLUE}════════════════════════════════════════════════════${NC}\n"; }
ok()    { echo -e "${GREEN}✓${NC} $1"; }
warn()  { echo -e "${YELLOW}⚠${NC} $1"; }
fail()  { echo -e "${RED}✗${NC} $1"; exit 1; }
run()   { if [ "$DRY_RUN" = true ]; then echo -e "${BLUE}[dry-run]${NC} $*"; else eval "$@"; fi; }

# =============================================================================
# Preflight
# =============================================================================
step "Phase 0: Validate environment"

command -v aws >/dev/null 2>&1       || fail "aws CLI not found"
command -v terraform >/dev/null 2>&1 || fail "terraform not found"
command -v kubectl >/dev/null 2>&1   || fail "kubectl not found"
command -v node >/dev/null 2>&1      || fail "node not found (>= 22 required)"

ACCOUNT_ID=$(aws sts get-caller-identity --query Account --output text) || fail "AWS credentials not configured"
CALLER_ARN=$(aws sts get-caller-identity --query Arn --output text)

echo "Account:     $ACCOUNT_ID"
echo "Caller:      $CALLER_ARN"
echo "Region:      $AWS_REGION"
echo "Environment: $ENVIRONMENT"
echo "Scope:       $([ "$SKIP_AGENTS" = true ] && echo 'gateway-only' || echo 'full (gateway + agents)')"
echo ""

if [ "$DRY_RUN" = true ]; then
  warn "DRY RUN — no changes will be made"
  bash "$PLATFORM_SCRIPTS/enable-bedrock-models.sh" --dry-run
  echo "Would prepare Anthropic registration/agreements, deploy the platform and verify default model invocations."
  exit 0
fi

# =============================================================================
# Region configuration: rewrite tfvars to match target region
# =============================================================================
step "Configuring target region: $AWS_REGION"

# The tfvars ship with us-east-1 as default. Rewrite all region references
# to match the target AWS_REGION so terraform deploys to the right place.
if [ "$DRY_RUN" = false ]; then
  # Detect sed variant (GNU vs BSD/macOS)
  if sed --version >/dev/null 2>&1; then
    SED_INPLACE=(sed -i)
  else
    SED_INPLACE=(sed -i '')
  fi

  # Rewrite aws_region in all tfvars files
  find "$ROOT_DIR/environments" -name "*.tfvars" -exec "${SED_INPLACE[@]}" \
    -e "s/aws_region[[:space:]]*=.*/aws_region  = \"${AWS_REGION}\"/" \
    -e "s/region[[:space:]]*=.*/region         = \"${AWS_REGION}\"/" {} \;

  # Rewrite account ID in state bucket references
  find "$ROOT_DIR/environments" -name "*.tfvars" -exec "${SED_INPLACE[@]}" \
    -e "s/ACCOUNT_ID/${ACCOUNT_ID}/g" \
    -e "s/adp-terraform-state-[0-9]\{12\}/adp-terraform-state-${ACCOUNT_ID}/g" {} \;

  # Update extra_cluster_admin_principal_arns to reference the deployer's account
  "${SED_INPLACE[@]}" \
    -e "s|arn:aws:iam::[0-9]\{12\}:|arn:aws:iam::${ACCOUNT_ID}:|g" \
    "$ROOT_DIR/environments/${ENVIRONMENT}/platform.tfvars"

  # Fix agent_context_ingestion_queue_arn to use correct account + region
  "${SED_INPLACE[@]}" \
    -e "s|arn:aws:sqs:[a-z0-9-]*:[0-9]\{12\}:|arn:aws:sqs:${AWS_REGION}:${ACCOUNT_ID}:|g" \
    "$ROOT_DIR/environments/${ENVIRONMENT}/modules/gateway.tfvars"

  # Blank out gitlab_origin vars if the ALB doesn't exist in this account
  # (GitLab is only deployed in the platform account, not customer accounts)
  GITLAB_ALB_EXISTS=$(aws elbv2 describe-load-balancers --region "$AWS_REGION" \
    --query "LoadBalancers[?contains(LoadBalancerName,'gitlab')].LoadBalancerArn" \
    --output text 2>/dev/null || echo "")
  if [ -z "$GITLAB_ALB_EXISTS" ]; then
    "${SED_INPLACE[@]}" \
      -e 's|^gitlab_origin_dns.*|gitlab_origin_dns = ""|' \
      -e 's|^gitlab_origin_arn.*|gitlab_origin_arn = ""|' \
      "$ROOT_DIR/environments/${ENVIRONMENT}/modules/gateway.tfvars"
    ok "GitLab origin disabled (no GitLab ALB in account $ACCOUNT_ID)"
  fi

  ok "All tfvars updated for region=$AWS_REGION account=$ACCOUNT_ID"
else
  echo "[dry-run] Would rewrite environments/**/*.tfvars with region=$AWS_REGION account=$ACCOUNT_ID"
fi

# No adp-<env>-agent-runner-role placeholder is created here: agent-factory's
# runner-iam owns that name, and the platform phase tolerates its absence (#2563).

# =============================================================================
# Deploy all requested components through the checkpointed orchestrator.
# =============================================================================
DEPLOY_ARGS=(--env "$ENVIRONMENT" --region "$AWS_REGION" "${EXTRA_ARGS[@]}")
[ "$LOCAL_MODE" = false ] || DEPLOY_ARGS+=(--local)
[ "$SKIP_AGENTS" = false ] || DEPLOY_ARGS+=(--gateway-only)
bash "$PLATFORM_SCRIPTS/deploy-all.sh" "${DEPLOY_ARGS[@]}"

# =============================================================================
# Verification
# =============================================================================
step "Verify default Bedrock models"
# Small provider calls under the deployment identity, not an agent/tool loop.
run "bash '$PLATFORM_SCRIPTS/enable-bedrock-models.sh' --verify"

step "Verification"

if [ "$DRY_RUN" = false ]; then
  CF=$(aws ssm get-parameter --name "/adp/${ENVIRONMENT}/gateway/cloudfront-domain" \
    --query Parameter.Value --output text --region "$AWS_REGION" 2>/dev/null || echo "")

  if [ -n "$CF" ] && [ "$CF" != "None" ]; then
    FRONTEND_STATUS=$(curl -s -o /dev/null -w "%{http_code}" "https://$CF/" 2>/dev/null || echo "000")
    HEALTH_STATUS=$(curl -s -o /dev/null -w "%{http_code}" "https://$CF/api/health" 2>/dev/null || echo "000")
    echo "Frontend (https://$CF/): HTTP $FRONTEND_STATUS"
    echo "API health:              HTTP $HEALTH_STATUS"
    [ "$FRONTEND_STATUS" = "200" ] && ok "Frontend OK" || warn "Frontend returned $FRONTEND_STATUS"
    [ "$HEALTH_STATUS" = "200" ] && ok "API health OK" || warn "API health returned $HEALTH_STATUS"
  else
    warn "CloudFront domain not found in SSM — cannot verify"
  fi

  if [ "$SKIP_AGENTS" = false ]; then
    echo ""
    export KUBECONFIG="/tmp/adp-deploy-kubeconfig"
    aws eks update-kubeconfig --name "adp-${ENVIRONMENT}-eks-cluster" --region "$AWS_REGION" --kubeconfig "$KUBECONFIG" 2>/dev/null || true
    GATEWAY_PODS=$(kubectl get pods -n adp-gateway -l app=bedrockgateway --no-headers 2>/dev/null | grep -c Running || echo "0")
    echo "Gateway pods running: $GATEWAY_PODS"
    KEDA_READY=$(kubectl get scaledjobs -n adp-agents --no-headers 2>/dev/null | head -1 || echo "not found")
    echo "KEDA ScaledJob: $KEDA_READY"
  fi
fi

# =============================================================================
# Summary
# =============================================================================
step "Deployment Complete"

echo "Platform URL: https://${CF:-<pending>}/"
echo ""

echo "Sign in with your selected bootstrap administrator and complete the Cognito invitation password change."
echo "Bootstrap guidance: docs/adp-platform-deployment/bootstrap-administrator.md"

if [ "$SKIP_AGENTS" = false ]; then
  echo ""
  WEBHOOK_API=$(aws apigateway get-rest-apis --region "$AWS_REGION" \
    --query 'items[?contains(name,`webhook-ingress`)].id' --output text 2>/dev/null || echo "")
  if [ -n "$WEBHOOK_API" ]; then
    echo "Webhook URL: https://${WEBHOOK_API}.execute-api.${AWS_REGION}.amazonaws.com/${ENVIRONMENT}/github"
  fi
  echo ""
  echo "To complete setup, log in as platform_admin and go to:"
  echo "  Settings → Connections → 'Set up GitHub App'"
fi

# Copy kubeconfig to the standard location so kubectl works without KUBECONFIG
# being set in subsequent interactive shells (e.g. SSH into the EC2 instance).
if [ -f /tmp/adp-deploy-kubeconfig ]; then
  KUBE_HOME="${HOME:-/root}"
  mkdir -p "${KUBE_HOME}/.kube"
  cp /tmp/adp-deploy-kubeconfig "${KUBE_HOME}/.kube/config"
  chmod 600 "${KUBE_HOME}/.kube/config"
fi

echo "============================================================================="
DEPLOY_END=$(date +%s)
ELAPSED=$(( DEPLOY_END - DEPLOY_START ))
echo ""
echo "Deploy finished at: $(date -u '+%Y-%m-%d %H:%M:%S UTC') (elapsed: $((ELAPSED / 60))m $((ELAPSED % 60))s)"
echo "============================================================================="
