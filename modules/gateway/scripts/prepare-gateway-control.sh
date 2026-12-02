#!/usr/bin/env bash
# Stage deployment controls from the workflow definition, even for an older release.
set -euo pipefail
[[ "${ADP_WORKFLOW_REVISION:-}" =~ ^[0-9a-f]{40}$ ]]
: "${RUNNER_TEMP:?RUNNER_TEMP is required}"
mkdir -p "$RUNNER_TEMP/adp-gateway-control"
git show "$ADP_WORKFLOW_REVISION:scripts/check-assistant-deploy-boundary.sh" > "$RUNNER_TEMP/adp-gateway-control/assistant-guard.sh"
git show "$ADP_WORKFLOW_REVISION:modules/gateway/scripts/gateway-deployment-receipt.py" > "$RUNNER_TEMP/adp-gateway-control/receipt.py"
git show "$ADP_WORKFLOW_REVISION:modules/gateway/scripts/deployment-release-evidence.py" > "$RUNNER_TEMP/adp-gateway-control/release-evidence.py"
git show "$ADP_WORKFLOW_REVISION:modules/gateway/scripts/sync-gateway-writers.py" > "$RUNNER_TEMP/adp-gateway-control/writers.py"
git show "$ADP_WORKFLOW_REVISION:modules/gateway/scripts/batch-ssm.py" > "$RUNNER_TEMP/adp-gateway-control/batch-ssm.py"
git show "$ADP_WORKFLOW_REVISION:modules/gateway/scripts/live-explanation-config.py" > "$RUNNER_TEMP/adp-gateway-control/live-explanation-config.py"
git show "$ADP_WORKFLOW_REVISION:modules/gateway/scripts/deploy-budget-lambda-code.py" > "$RUNNER_TEMP/adp-gateway-control/deploy-budget-lambda-code.py"
git show "$ADP_WORKFLOW_REVISION:modules/gateway/scripts/apply-gateway-deployment.py" > "$RUNNER_TEMP/adp-gateway-control/apply-deployment.py"
git show "$ADP_WORKFLOW_REVISION:modules/gateway/scripts/l5-archive-config.py" > "$RUNNER_TEMP/adp-gateway-control/l5-archive-config.py"
git show "$ADP_WORKFLOW_REVISION:modules/gateway/scripts/l5-transform-config.py" > "$RUNNER_TEMP/adp-gateway-control/l5-transform-config.py"
git show "$ADP_WORKFLOW_REVISION:platform/scripts/render-gateway-capacity.py" > "$RUNNER_TEMP/adp-gateway-control/render-capacity.py"
git show "$ADP_WORKFLOW_REVISION:platform/scripts/gateway-capacity-lock.py" > "$RUNNER_TEMP/adp-gateway-control/capacity-lock.py"
git show "$ADP_WORKFLOW_REVISION:modules/gateway/scripts/product-profile-recovery.py" > "$RUNNER_TEMP/adp-gateway-control/product-recovery.py"
git show "$ADP_WORKFLOW_REVISION:modules/gateway/scripts/guard-foundation-release.py" > "$RUNNER_TEMP/adp-gateway-control/guard-foundation-release.py"
git show "$ADP_WORKFLOW_REVISION:modules/tools/adapters/guard_release.py" > "$RUNNER_TEMP/adp-gateway-control/guard_release.py"
