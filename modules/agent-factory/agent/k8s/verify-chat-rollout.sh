#!/usr/bin/env bash
# Independent drift check for the delegated chat rollout (#8058, #8059). Compares the LIVE
# ScaledJob and pre-pull DaemonSet against the release the caller built and against SSM,
# without trusting what deploy-chat-scaledjob.sh resolved. Run by chat-agent-deploy.yml
# after the apply; operators can run it by hand (deployment-manifest.md).
#
#   ENVIRONMENT, AWS_REGION, NAMESPACE  as for deploy-chat-scaledjob.sh
#   SUPERVISOR_IMAGE, SANDBOX_IMAGE     the release digests (<registry>/adp-chat-agent@sha256:...)
#   ADP_CREW_DASHBOARD_ORIGIN           optional: expected value when the deploy overrode SSM
#   ADP_CHAT_SANDBOX_START_DEADLINE_MS  optional: expected value when the deploy overrode the default
set -euo pipefail
NAMESPACE="${NAMESPACE:-adp-gateway-agents}"
ENVIRONMENT="${ENVIRONMENT:?environment required}"
AWS_REGION="${AWS_REGION:-us-east-1}"
: "${SUPERVISOR_IMAGE:?supervisor release digest required}"
: "${SANDBOX_IMAGE:?sandbox release digest required}"
[[ "$ENVIRONMENT" =~ ^[a-z][a-z0-9-]{1,20}$ && "$NAMESPACE" == adp-gateway-agents ]] || { echo 'verify-chat-rollout requires a valid environment name and the adp-gateway-agents namespace' >&2; exit 1; }
[[ "$SUPERVISOR_IMAGE" =~ ^[0-9]{12}\.dkr\.ecr\.[a-z0-9-]+\.amazonaws\.com/adp-chat-agent@sha256:[a-f0-9]{64}$ ]] || { echo 'SUPERVISOR_IMAGE must be a pinned adp-chat-agent digest' >&2; exit 1; }
[[ "$SANDBOX_IMAGE" =~ ^[0-9]{12}\.dkr\.ecr\.[a-z0-9-]+\.amazonaws\.com/adp-chat-agent@sha256:[a-f0-9]{64}$ ]] || { echo 'SANDBOX_IMAGE must be a pinned adp-chat-agent digest' >&2; exit 1; }
[[ "$SUPERVISOR_IMAGE" != "$SANDBOX_IMAGE" ]] || { echo 'Supervisor and sandbox digests must differ' >&2; exit 1; }

_normalise() {
  local value="$1"
  value="${value#"${value%%[![:space:]]*}"}"
  value="${value%"${value##*[![:space:]]}"}"
  [[ "$value" == None ]] && value=""
  printf '%s' "$value"
}
EXPECTED_CREW_ORIGIN="$(_normalise "${ADP_CREW_DASHBOARD_ORIGIN:-}")"
if [[ -n "$EXPECTED_CREW_ORIGIN" ]]; then
  CREW_ORIGIN_SOURCE="env"
else
  EXPECTED_CREW_ORIGIN="$(_normalise "$(aws ssm get-parameter --name "/adp/${ENVIRONMENT}/gateway/crew-dashboard-origin" \
    --query Parameter.Value --output text --region "$AWS_REGION" 2>/dev/null || echo "")")"
  CREW_ORIGIN_SOURCE="ssm /adp/${ENVIRONMENT}/gateway/crew-dashboard-origin"
fi
echo "[verify-chat] expected ADP_CREW_DASHBOARD_ORIGIN from ${CREW_ORIGIN_SOURCE}: ${EXPECTED_CREW_ORIGIN:-<empty>}"

WORK="$(mktemp -d)"
trap 'rm -rf "$WORK"' EXIT
kubectl get scaledjob chat-agent-worker -n "$NAMESPACE" -o json > "$WORK/scaledjob.json"
kubectl get daemonset chat-agent-image-prepull -n "$NAMESPACE" -o json > "$WORK/daemonset.json"
EXPECTED_CREW_ORIGIN="$EXPECTED_CREW_ORIGIN" EXPECTED_DEADLINE_MS="${ADP_CHAT_SANDBOX_START_DEADLINE_MS:-}" \
  python3 - "$WORK/scaledjob.json" "$WORK/daemonset.json" "$SUPERVISOR_IMAGE" "$SANDBOX_IMAGE" <<'PYCODE'
import json, os, re, sys
from pathlib import Path
scaledjob = json.loads(Path(sys.argv[1]).read_text())
daemonset = json.loads(Path(sys.argv[2]).read_text())
supervisor, sandbox = sys.argv[3:]
drift = []
ok = []

def check(label, live, expected):
    (ok if live == expected else drift).append(f"{label}: live={live!r} expected={expected!r}")

template = scaledjob["spec"]["jobTargetRef"]["template"]["spec"]
container = template["containers"][0]
env = {item.get("name"): item.get("value", "") for item in container.get("env", [])}
check("ScaledJob supervisor image", container.get("image"), supervisor)
check("ScaledJob serviceAccountName", template.get("serviceAccountName"), "adp-chat-supervisor")
check("ScaledJob env ADP_CHAT_SANDBOX_IMAGE", env.get("ADP_CHAT_SANDBOX_IMAGE"), sandbox)
check("ScaledJob env ADP_CREW_DASHBOARD_ORIGIN", env.get("ADP_CREW_DASHBOARD_ORIGIN", ""), os.environ["EXPECTED_CREW_ORIGIN"])
deadline = env.get("ADP_CHAT_SANDBOX_START_DEADLINE_MS", "")
expected_deadline = os.environ["EXPECTED_DEADLINE_MS"]
if expected_deadline:
    check("ScaledJob env ADP_CHAT_SANDBOX_START_DEADLINE_MS", deadline, expected_deadline)
elif re.fullmatch(r"[0-9]{4,6}", deadline) and 5000 <= int(deadline) <= 300000:
    ok.append(f"ScaledJob env ADP_CHAT_SANDBOX_START_DEADLINE_MS: live={deadline!r} within 5000..300000")
else:
    drift.append(f"ScaledJob env ADP_CHAT_SANDBOX_START_DEADLINE_MS: live={deadline!r} expected 5000..300000")
ready = [c for c in scaledjob.get("status", {}).get("conditions", []) if c.get("type") == "Ready"]
check("ScaledJob Ready", ready[0].get("status") if ready else None, "True")

images = {c.get("name"): c.get("image") for c in daemonset["spec"]["template"]["spec"]["containers"]}
check("DaemonSet container prepull image (supervisor)", images.get("prepull"), supervisor)
check("DaemonSet container prepull-sandbox image (== ScaledJob ADP_CHAT_SANDBOX_IMAGE)", images.get("prepull-sandbox"), env.get("ADP_CHAT_SANDBOX_IMAGE"))
status = daemonset.get("status", {})
desired = status.get("desiredNumberScheduled", 0)
if desired <= 0:
    drift.append("DaemonSet desiredNumberScheduled: live=0 expected >0")
else:
    check("DaemonSet updatedNumberScheduled", status.get("updatedNumberScheduled", 0), desired)
    if status.get("numberReady", 0) != desired:
        print(f"[verify-chat] warning: DaemonSet numberReady={status.get('numberReady', 0)} desired={desired} (nodes still pulling)")
for line in ok:
    print(f"[verify-chat] ok {line}")
for line in drift:
    print(f"[verify-chat] DRIFT {line}", file=sys.stderr)
if drift:
    sys.exit("verify-chat-rollout: live chat rollout drifts from SSM or the release")
print("[verify-chat] live ScaledJob and pre-pull DaemonSet match SSM and the release.")
PYCODE
