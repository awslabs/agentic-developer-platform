#!/usr/bin/env bash
# Shared saved-plan gate for platform and delegated webhook upgrades.
_UPDATE_PLAN_HELPER_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

# Environment tfvars can contain operator-activated settings for a different
# account. A saved plan is too late to catch cross-account references in every
# policy, URL and ConfigMap, so reject them before planning an update.
terraform_update_var_file() {
  local DEFAULT_FILE="$1" EXPLICIT_FILE="${2:-}" TARGET_ACCOUNT="$3"
  python3 "$_UPDATE_PLAN_HELPER_DIR/tfvars-account-check.py" "${EXPLICIT_FILE:-$DEFAULT_FILE}" "$TARGET_ACCOUNT"
}

terraform_update_apply() {
  local MODULE_NAME="$1"
  local VAR_FILE="$2"
  shift 2
  local CONTEXT_MODULE="$MODULE_NAME"
  case "$MODULE_NAME" in gateway-alb-wire|gateway-final|gateway-worker-authority) CONTEXT_MODULE=gateway ;; esac
  local CONTEXT_ARGS=()
  if [ -n "${UPGRADE_RUN_DIR:-}" ] && [ -f "$UPGRADE_RUN_DIR/$CONTEXT_MODULE.tfvars.json" ]; then
    python3 - "$UPGRADE_RUN_DIR/integration-before.json" "${ACCOUNT_ID:-}" <<'PY' || fail "Upgrade context belongs to a different account"
import json, sys
with open(sys.argv[1]) as source:
    assert json.load(source)["account"] == sys.argv[2], "Upgrade account mismatch"
PY
    CONTEXT_ARGS+=(-var-file="$UPGRADE_RUN_DIR/$CONTEXT_MODULE.tfvars.json")
  fi

  # Repository defaults/overlays precede the observed live context. Explicit
  # -var inputs (such as a selected release image) remain the final overrides.
  # Handle both Terraform spellings without splitting paths or values.
  local OVERLAY_ARGS=() PLAN_ARGS=()
  while [ "$#" -gt 0 ]; do
    case "$1" in
      -var-file=*) OVERLAY_ARGS+=("$1"); shift ;;
      -var-file)
        [ "$#" -ge 2 ] || fail "Missing -var-file value"
        OVERLAY_ARGS+=("$1" "$2"); shift 2 ;;
      *) PLAN_ARGS+=("$1"); shift ;;
    esac
  done

  # Internal worker startup overlays follow preserved settings and remain
  # subordinate to explicit plan inputs. They are bound to the deployment's
  # private journal; no public activation flag or replacement state is needed.
  if [ -n "${ADP_WORKER_INSTALLATION_DIR:-}" ] && \
     [ -f "$ADP_WORKER_INSTALLATION_DIR/worker-installation-$CONTEXT_MODULE.tfvars.json" ]; then
    CONTEXT_ARGS+=(-var-file="$ADP_WORKER_INSTALLATION_DIR/worker-installation-$CONTEXT_MODULE.tfvars.json")
  fi
  # The selected GitLab + hosted-agent stage prepares these inputs from the
  # original automation backend. Keep them after retained empty settings.
  if [ -n "${ADP_GITLAB_AUTOMATION_DIR:-}" ] && \
     [ -f "$ADP_GITLAB_AUTOMATION_DIR/$CONTEXT_MODULE.tfvars.json" ]; then
    CONTEXT_ARGS+=(-var-file="$ADP_GITLAB_AUTOMATION_DIR/$CONTEXT_MODULE.tfvars.json")
  fi

  # Every pre-final gateway pass must keep the engine paused. In particular,
  # a newly created engine cannot run against the old database schema. Preserve
  # the desired schedule setting independently so retries don't enable a schedule
  # the operator had intentionally disabled before this upgrade.
  if [ "$CONTEXT_MODULE" = gateway ]; then
    PLAN_ARGS+=(${GATEWAY_CREW_ARGS[@]+"${GATEWAY_CREW_ARGS[@]}"})
    if [ -n "${ADP_GATEWAY_CONTROL_INPUTS:-}" ]; then
      CONTEXT_ARGS+=(-var-file="$ADP_GATEWAY_CONTROL_INPUTS")
    fi
    case "${PRODUCT_PROFILE_MODE:-}" in
      on) PLAN_ARGS+=(-var product_profile_enabled=true) ;;
      off) PLAN_ARGS+=(-var product_profile_enabled=false) ;;
    esac
    case "${PRODUCT_ONBOARDING_MODE:-}" in
      on) PLAN_ARGS+=(-var product_onboarding_enabled=true) ;;
      off) PLAN_ARGS+=(-var product_onboarding_enabled=false) ;;
    esac
    if [ "$MODULE_NAME" = gateway-final ] && [ -z "${ADP_WORKER_MIGRATION_EVIDENCE:-}" ] && \
       { [ -z "${ADP_WORKER_INSTALLATION_DIR:-}" ] || \
         ACCOUNT_ID="${ACCOUNT_ID:-}" python3 "$_UPDATE_PLAN_HELPER_DIR/internal_tasks.py" engine_ready \
           --directory "$ADP_WORKER_INSTALLATION_DIR" >/dev/null 2>&1; }; then
      PLAN_ARGS+=(-var orchestration_tick_upgrade_hold=false)
    else
      PLAN_ARGS+=(-var orchestration_tick_upgrade_hold=true)
    fi
  fi

  # 1. Plan to a file (captures the plan for inspection)
  local PLAN_DIR
  PLAN_DIR=$(mktemp -d "${UPGRADE_RUN_DIR:-${TMPDIR:-/tmp}}/adp-plan-${MODULE_NAME}.XXXXXX")
  local PLAN_FILE="$PLAN_DIR/plan.tfplan"
  local PLAN_OUTPUT="$PLAN_DIR/plan.txt"
  local PLAN_JSON="$PLAN_DIR/plan.json"

  # Capture detailed-exitcode without letting errexit skip the safety gate.
  local EXIT_CODE=0
  terraform plan -var-file="$VAR_FILE" ${OVERLAY_ARGS[@]+"${OVERLAY_ARGS[@]}"} \
    ${CONTEXT_ARGS[@]+"${CONTEXT_ARGS[@]}"} ${PLAN_ARGS[@]+"${PLAN_ARGS[@]}"} \
    -out="$PLAN_FILE" -input=false -detailed-exitcode -no-color \
    >"$PLAN_OUTPUT" 2>&1 || EXIT_CODE=$?
  cat "$PLAN_OUTPUT"

  # Exit code: 0 = no changes, 1 = error, 2 = changes present
  if [ "$EXIT_CODE" -eq 0 ]; then
    ok "$MODULE_NAME: no changes"
    rm -f "$PLAN_FILE" "$PLAN_OUTPUT" "$PLAN_JSON"
    rmdir "$PLAN_DIR"
    return 0
  elif [ "$EXIT_CODE" -ne 2 ]; then
    fail "$MODULE_NAME: terraform plan failed (exit $EXIT_CODE; log: $PLAN_OUTPUT)"
  fi
  if [ "${UPGRADE_CHECK_ONLY:-false}" = true ]; then
    fail "$MODULE_NAME has remaining drift; inspect $PLAN_OUTPUT (no changes applied)"
  fi

  # JSON actions include delete for BOTH replacement orders and plain destroys.
  # Never interpret an unreadable plan as permission to apply.
  terraform show -json "$PLAN_FILE" >"$PLAN_JSON" \
    || fail "$MODULE_NAME: cannot inspect saved plan ($PLAN_FILE)"
  local DESTROYS
  DESTROYS=$(python3 "$_UPDATE_PLAN_HELPER_DIR/upgrade-plan-policy.py" "$PLAN_JSON" "$MODULE_NAME" "${ACCOUNT_ID:-}") \
    || fail "$MODULE_NAME: invalid saved plan ($PLAN_FILE)"
  if [ -n "$DESTROYS" ]; then
    echo ""
    echo "DESTROY GATE: $MODULE_NAME includes deletes/replacements:"
    echo "$DESTROYS"
    if [ "${CONFIRM_DESTRUCTIVE:-false}" = true ]; then
      warn "Operator confirmed destructive apply (--confirm-destructive). Proceeding."
    else
      fail "Refusing destructive $MODULE_NAME plan. Inspect $PLAN_OUTPUT and $PLAN_FILE before confirming."
    fi
  fi

  # 3. Apply the saved plan (no -auto-approve needed — plan file is pre-approved)
  terraform apply "$PLAN_FILE"
  ok "$MODULE_NAME: applied successfully"

  # Cleanup
  rm -f "$PLAN_FILE" "$PLAN_OUTPUT" "$PLAN_JSON"
  rmdir "$PLAN_DIR"
}
