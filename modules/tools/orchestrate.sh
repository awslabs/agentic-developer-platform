#!/usr/bin/env bash
set -euo pipefail

root=$(cd "$(dirname "$0")/../.." && pwd)
stages=(infra tool-lambdas interceptor facade targets verify)
selected=()
plan=false
resume=false
for argument in "$@"; do
  case "$argument" in
    --infra|--tool-lambdas|--interceptor|--facade|--targets|--verify)
      selected+=("${argument#--}") ;;
    --plan) plan=true ;;
    --resume) resume=true ;;
    --bootstrap-ci)
      echo 'CI bootstrap requires a platform administrator and reviewed IAM policy; no policy is bundled' >&2
      exit 2 ;;
    --help)
      echo 'Usage: modules/tools/deploy.sh [--infra] [--tool-lambdas] [--interceptor] [--facade] [--targets] [--verify] [--plan] [--resume]'
      echo 'Default: all stages; --plan checks prerequisites and makes no cloud changes.'
      exit 0 ;;
    *) echo "Unknown tools deploy option: $argument" >&2; exit 2 ;;
  esac
done
if [[ ${#selected[@]} -eq 0 ]]; then selected=("${stages[@]}"); fi
: "${ADP_TOOLS_ACCOUNT_ID:?Set the confirmed target account}"
: "${ADP_TOOLS_AWS_REGION:?Set the approved region}"
: "${ADP_TOOLS_ENVIRONMENT:?Set dev or prod}"
[[ "$ADP_TOOLS_ACCOUNT_ID" =~ ^[0-9]{12}$ && "$ADP_TOOLS_AWS_REGION" =~ ^[a-z]{2}-[a-z]+-[0-9]+$ && "$ADP_TOOLS_ENVIRONMENT" =~ ^(dev|prod)$ ]] || exit 2
account=$(aws sts get-caller-identity --region "$ADP_TOOLS_AWS_REGION" --query Account --output text)
[[ "$account" == "$ADP_TOOLS_ACCOUNT_ID" ]] || { echo 'Tools deployment account mismatch' >&2; exit 2; }
if [[ "$plan" == false ]]; then
  [[ "${GITHUB_ACTIONS:-}" == true && "${GITHUB_REF:-}" == refs/heads/main ]] || { echo 'Apply requires a protected main-branch tools workflow' >&2; exit 2; }
  [[ "${GITHUB_WORKFLOW:-}" == 'Deploy tools platform' || "${GITHUB_WORKFLOW:-}" == 'Deploy tools façade' || "${GITHUB_WORKFLOW:-}" == 'Deploy tools interceptor' ]] || exit 2
  [[ "${ADP_SOURCE_REVISION:-}" =~ ^[0-9a-f]{40}$ && "${ADP_DEFINITION_REVISION:-}" =~ ^[0-9a-f]{40}$ ]] || exit 2
  [[ "$(git -C "$root" rev-parse HEAD)" == "$ADP_SOURCE_REVISION" ]] || exit 2
  git -C "$root" merge-base --is-ancestor "$ADP_SOURCE_REVISION" refs/remotes/origin/main
  role=${ADP_TOOLS_DEPLOY_ROLE_ARN:?Set the protected deployment role}
  [[ "$role" =~ ^arn:aws:iam::${account}:role/adp-[a-z0-9-]+-trusted-deployment$ ]] || exit 2
  arn=$(aws sts get-caller-identity --region "$ADP_TOOLS_AWS_REGION" --query Arn --output text)
  [[ "$arn" == "arn:aws:sts::${account}:assumed-role/${role##*/}/"* ]] || { echo 'Tools deployment role mismatch' >&2; exit 2; }
fi

# All prerequisite checks precede every mutating stage, including on resume.
for stage in "${selected[@]}"; do
  case "$stage" in
    infra|targets)
      [[ -n "${ADP_TOOLS_STATE_BUCKET:-}" && -n "${ADP_TOOLS_TFVARS_JSON:-}" ]] || { echo 'Missing tools Terraform backend or variables' >&2; exit 2; } ;;
    facade|verify)
      [[ -n "${ADP_TOOLS_EKS_CLUSTER_NAME:-}" ]] || { echo 'Missing EKS cluster for tools façade' >&2; exit 2; }
      command -v kubectl >/dev/null || { echo 'Missing kubectl' >&2; exit 2; }
      # The stage writes its own kubeconfig for the named cluster; a pre-existing
      # context is not required on a fresh runner.
      aws ssm get-parameter --name "/adp/${ADP_TOOLS_ENVIRONMENT}/gateway/apigw-invoke-url" --region "$ADP_TOOLS_AWS_REGION" --query Parameter.Value --output text >/dev/null || { echo 'Missing gateway invoke URL SSM parameter' >&2; exit 2; } ;;
  esac
  if [[ "$stage" == facade ]]; then
    [[ -n "${ADP_TOOLS_STATE_BUCKET:-}" ]] || { echo 'Missing tools source staging bucket for the façade build' >&2; exit 2; }
    aws ecr describe-repositories --repository-names adp-tools-facade --region "$ADP_TOOLS_AWS_REGION" >/dev/null || { echo 'Missing tools façade ECR repository' >&2; exit 2; }
    [[ -f "$root/modules/tools/facade/Dockerfile" ]] || { echo 'Missing tools façade Dockerfile (TLS-S10)' >&2; exit 2; }
  fi
done

if [[ "$plan" == true ]]; then
  for stage in "${stages[@]}"; do
    for requested in "${selected[@]}"; do
      [[ "$stage" != "$requested" ]] || echo "Plan: $stage"
    done
  done
  exit 0
fi

umask 077
# The tools stage ledger is private to this module. It must not share a path with
# the platform deployment agent's `.adp-deploy-state.json`, which is tracked at the
# repository root with a different schema and would be read as a foreign target.
state=${ADP_TOOLS_DEPLOY_STATE_FILE:-"$root/.adp-tools-deploy-state.json"}
exec {state_lock}>"${state}.lock"
flock -n "$state_lock" || { echo "Another tools deployment holds this state lock" >&2; exit 2; }
source_sha=$ADP_SOURCE_REVISION
if [[ -f "$state" ]]; then
  jq -e --arg account "$account" --arg region "$ADP_TOOLS_AWS_REGION" --arg environment "$ADP_TOOLS_ENVIRONMENT" \
    '.account == $account and .region == $region and .environment == $environment and (.completed | type == "array")' "$state" >/dev/null || { echo 'Tools deploy state belongs to a different target' >&2; exit 2; }
  previous_source=$(jq -r '.source' "$state")
  if [[ "$previous_source" != "$source_sha" && "$resume" == true ]]; then
    echo 'Cannot resume tools stages from a different source revision' >&2
    exit 2
  fi
fi
if [[ ! -f "$state" || "${previous_source:-}" != "$source_sha" ]]; then
  jq -n --arg account "$account" --arg region "$ADP_TOOLS_AWS_REGION" --arg environment "$ADP_TOOLS_ENVIRONMENT" --arg source "$source_sha" \
    '{account:$account,region:$region,environment:$environment,source:$source,completed:[]}' > "${state}.tmp"
  mv "${state}.tmp" "$state"
fi
for stage in "${stages[@]}"; do
  wanted=false
  for requested in "${selected[@]}"; do [[ "$stage" != "$requested" ]] || wanted=true; done
  [[ "$wanted" == true ]] || continue
  if [[ "$resume" == true ]] && jq -e --arg stage "$stage" '.completed | index($stage) != null' "$state" >/dev/null; then
    echo "Resuming: $stage already complete"
    continue
  fi
  case "$stage" in
    infra)
      if [[ " ${selected[*]} " == *" targets "* ]]; then
        ADP_TOOLS_TFVARS_JSON=$(jq -c '.targets = []' <<< "${ADP_TOOLS_TFVARS_JSON:-{\}}") \
          bash "$root/modules/tools/deploy.sh" --infra --targets
      else
        bash "$root/modules/tools/deploy.sh" --infra --targets
      fi ;;
    targets) bash "$root/modules/tools/deploy.sh" --infra --targets ;;
    interceptor) bash "$root/modules/tools/deploy.sh" --interceptor ;;
    tool-lambdas) echo 'Tool Lambda publication requires the TLS-S05 deployment artifact' >&2; exit 2 ;;
    facade) bash "$root/modules/tools/facade/deploy.sh" ;;
    verify) echo 'tools/list smoke requires a deployed authenticated MCP test client' >&2; exit 2 ;;
  esac
  jq --arg stage "$stage" '.completed |= (. - [$stage] + [$stage])' "$state" > "${state}.tmp"
  mv "${state}.tmp" "$state"
done
