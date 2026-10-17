#!/usr/bin/env bash
set -euo pipefail

if [[ "${ADP_CHAT_CREW_CONTROLS_ONLY:-false}" == true ]]; then
  SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
  if [[ -n "${ADP_CREW_S3_INTERFACE_IP:-}" ]]; then
    python3 - "$ADP_CREW_S3_INTERFACE_IP" <<'PYTHON'
import ipaddress
import sys
address = ipaddress.ip_address(sys.argv[1])
if address.version != 4 or not (
    address in ipaddress.ip_network('10.0.0.0/8') or
    address in ipaddress.ip_network('172.16.0.0/12') or
    address in ipaddress.ip_network('192.168.0.0/16')
):
    raise SystemExit('Crew S3 interface IP must be a private IPv4 address')
PYTHON
  fi
  kubectl apply -f "${SCRIPT_DIR}/chat-crew-ebs-storage.yaml"
  kubectl apply -f "${SCRIPT_DIR}/chat-crew-service-account-admission.yaml"
  kubectl delete networkpolicy chat-crew-helper-s3-egress -n adp-gateway-agents --ignore-not-found
  kubectl delete networkpolicy chat-crew-restore-s3-egress -n adp-gateway-agents --ignore-not-found
  kubectl apply -f "${SCRIPT_DIR}/chat-crew-service-accounts.yaml"
  kubectl apply -f "${SCRIPT_DIR}/chat-crew-pod-egress.yaml"
  kubectl apply -f "${SCRIPT_DIR}/chat-crew-pod-dashboard-ingress.yaml"
  kubectl apply -f "${SCRIPT_DIR}/chat-crew-helper-egress.yaml"
  kubectl apply -f "${SCRIPT_DIR}/chat-crew-restore-egress.yaml"
  if [[ -n "${ADP_CREW_S3_INTERFACE_IP:-}" ]]; then
    sed "s/REPLACE_WITH_APPROVED_S3_INTERFACE_IP/${ADP_CREW_S3_INTERFACE_IP}/" \
      "${SCRIPT_DIR}/chat-crew-helper-s3-egress.yaml" | kubectl apply -f -
    sed "s/REPLACE_WITH_APPROVED_S3_INTERFACE_IP/${ADP_CREW_S3_INTERFACE_IP}/" \
      "${SCRIPT_DIR}/chat-crew-restore-s3-egress.yaml" | kubectl apply -f -
  fi
  kubectl apply -f "${SCRIPT_DIR}/chat-sandbox-admission.yaml"
  kubectl apply -f "${SCRIPT_DIR}/chat-crew-pod-admission.yaml"
  kubectl apply -f "${SCRIPT_DIR}/chat-crew-helper-admission.yaml"
  kubectl apply -f "${SCRIPT_DIR}/chat-crew-restore-admission.yaml"
  exit 0
fi

NAMESPACE="${NAMESPACE:-adp-gateway-agents}"
ENVIRONMENT="${ENVIRONMENT:?environment required}"
AWS_REGION="${AWS_REGION:-us-east-1}"
# Any ADP environment name may host delegated chat (deploy-all.sh --chat delegated,
# #7899); the namespace stays fixed because every admission, network and RBAC
# manifest below names adp-gateway-agents.
[[ "$ENVIRONMENT" =~ ^[a-z][a-z0-9-]{1,20}$ && "$NAMESPACE" == adp-gateway-agents ]] || { echo 'Chat rollout requires a valid environment name and the reviewed adp-gateway-agents namespace' >&2; exit 1; }
[[ "${ADP_CHAT_EXISTING_NAMESPACE_ONLY:-false}" == true ]] || { echo 'Existing namespace is required' >&2; exit 1; }
# ADP_CHAT_MODEL_POLICY_ENABLED is the delegated-chat plumbing switch (model roots,
# /v1/chat/model/decision, sandbox admission), not the evidence posture: whether a
# decision requires invocability evidence is the gateway's BG_CHAT_MODEL_POLICY_POSTURE
# (SSM /adp/<env>/gateway/chat-model-policy-posture; off | advisory | enforced, #7997).
[[ "${ADP_CHAT_MODEL_POLICY_ENABLED:-false}" == true ]] || { echo 'Chat sandbox model policy plumbing must be enabled (ADP_CHAT_MODEL_POLICY_ENABLED=true); the evidence posture is the gateway setting chat_model_policy_posture' >&2; exit 1; }
: "${SUPERVISOR_IMAGE:?distinct supervisor image required}"
: "${SANDBOX_IMAGE:?restricted sandbox image required}"
: "${GATEWAY_HTTPS_ORIGIN:?gateway HTTPS URL required (API Gateway stage URL https://<id>.execute-api.<region>.amazonaws.com/<stage>, or an https origin)}"
[[ "$SUPERVISOR_IMAGE" =~ ^[0-9]{12}\.dkr\.ecr\.[a-z0-9-]+\.amazonaws\.com/adp-chat-agent@sha256:[a-f0-9]{64}$ ]]
[[ "$SANDBOX_IMAGE" =~ ^[0-9]{12}\.dkr\.ecr\.[a-z0-9-]+\.amazonaws\.com/adp-chat-agent@sha256:[a-f0-9]{64}$ ]]
[[ "$SUPERVISOR_IMAGE" != "$SANDBOX_IMAGE" ]]
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
INFRA_DIR="${SCRIPT_DIR}/../../infra"

kubectl get namespace "$NAMESPACE" -o name > /dev/null
bash "${SCRIPT_DIR}/../../../../platform/scripts/enable-bedrock-models.sh" --verify --region "$AWS_REGION"
STATE_BUCKET="${STATE_BUCKET:-adp-terraform-state-$(aws sts get-caller-identity --query Account --output text)}"
pushd "$INFRA_DIR" > /dev/null
terraform init -backend-config="../../../environments/${ENVIRONMENT}/modules/agent-factory-backend.tfvars" \
  -backend-config="bucket=${STATE_BUCKET}" -input=false -reconfigure > /dev/null
CHAT_FIFO_URL="$(terraform output -raw chat_tasks_fifo_queue_url)"
SUPERVISOR_ROLE_ARN="$(terraform output -raw chat_supervisor_role_arn)"
SCALER_ROLE_ARN="$(terraform output -raw chat_scaler_role_arn)"
popd > /dev/null
[[ "$SCALER_ROLE_ARN" == "arn:aws:iam::${SUPERVISOR_IMAGE%%.*}:role/adp-${ENVIRONMENT}-chat-worker-role" ]] || { echo 'Unexpected chat queue polling role' >&2; exit 1; }
SERVICE_IP="$(kubectl get service chat-sandbox-gateway -n adp-gateway -o jsonpath='{.spec.clusterIP}')"
[[ "$SERVICE_IP" =~ ^(10\.|192\.168\.|172\.(1[6-9]|2[0-9]|3[01])\.)[0-9.]+$ ]] || { echo 'Sandbox gateway service is unavailable' >&2; exit 1; }
SANDBOX_CA_CONFIGMAP="$(kubectl get configmaps -n "$NAMESPACE" -o json | python3 -c '
import json, re, sys
matches = [item["metadata"]["name"] for item in json.load(sys.stdin)["items"]
           if re.fullmatch(r"chat-sandbox-gateway-ca-[a-f0-9]{16}", item["metadata"]["name"])
           and item.get("data", {}).get("ca.crt")]
if len(matches) != 1: sys.exit("Expected one published sandbox gateway CA")
print(matches[0])')"
export SUPERVISOR_IMAGE SUPERVISOR_ROLE_ARN AWS_REGION CHAT_FIFO_URL
export SANDBOX_IMAGE_DIGEST="$SANDBOX_IMAGE" GATEWAY_HTTPS_ORIGIN SANDBOX_CA_CONFIGMAP ADP_CREW_DASHBOARD_ORIGIN
WORK="$(mktemp -d)"
trap 'rm -rf "$WORK"' EXIT
node "${SCRIPT_DIR}/render-chat-supervisor-job.mjs" > "$WORK/supervisor.yaml"
kubectl create --dry-run=client --validate=false -f "$WORK/supervisor.yaml" -o json > "$WORK/supervisor.json"
python3 - "$WORK/supervisor.json" "$SANDBOX_IMAGE" "$CHAT_FIFO_URL" "$AWS_REGION" "$SCALER_ROLE_ARN" > "$WORK/objects.json" <<'PYCODE'
import json, sys
from pathlib import Path
job = json.loads(Path(sys.argv[1]).read_text())
image, queue, region, scaler_role = sys.argv[2:]
template = {"metadata": {"labels": {"adp.io/chat-sandbox": "true"}},
            "spec": {"serviceAccountName": "adp-chat-sandbox", "containers": [{"image": image}]}}
items = [
    {"apiVersion": "v1", "kind": "ConfigMap", "metadata": {"name": "chat-crew-pod-template", "namespace": "adp-gateway-agents"},
     "data": {"pod.json": json.dumps(template, sort_keys=True)}},
    {"apiVersion": "keda.sh/v1alpha1", "kind": "TriggerAuthentication", "metadata": {"name": "chat-supervisor-aws-auth", "namespace": "adp-gateway-agents"},
     "spec": {"podIdentity": {"provider": "aws", "identityOwner": "keda", "roleArn": scaler_role}}},
    {"apiVersion": "keda.sh/v1alpha1", "kind": "ScaledJob", "metadata": {"name": "chat-agent-worker", "namespace": "adp-gateway-agents"},
     "spec": {"jobTargetRef": {"parallelism": 1, "completions": 1, "backoffLimit": 0, "activeDeadlineSeconds": 900,
                                "template": job["spec"]["template"]},
              "pollingInterval": 1, "minReplicaCount": 0, "maxReplicaCount": 10,
              # scaleOnInFlight false: an in-flight delivery (held by the running supervisor) must not
              # spawn idle supervisors; only visible messages count (#8047).
              "triggers": [{"type": "aws-sqs-queue", "authenticationRef": {"name": "chat-supervisor-aws-auth"},
                            "metadata": {"queueURL": queue, "queueLength": "1", "awsRegion": region, "scaleOnInFlight": "false"}}]}},
]
print(json.dumps({"apiVersion": "v1", "kind": "List", "items": items}))
PYCODE

if [[ "${ADP_CHAT_VERIFY_EXISTING_CONTROLS:-false}" == true ]]; then
  python3 "${SCRIPT_DIR}/../../../../platform/scripts/verify-chat-release-controls.py" \
    "${SCRIPT_DIR}/chat-supervisor-pod-policy.yaml" \
    "${SCRIPT_DIR}/chat-sandbox-admission.yaml" \
    "${SCRIPT_DIR}/chat-crew-pod-admission.yaml" \
    "${SCRIPT_DIR}/chat-supervisor-rbac.yaml"
else
  kubectl apply -f "${SCRIPT_DIR}/chat-supervisor-pod-policy.yaml"
  kubectl apply -f "${SCRIPT_DIR}/chat-sandbox-admission.yaml"
  kubectl apply -f "${SCRIPT_DIR}/chat-crew-pod-admission.yaml"
fi
kubectl apply -f "${SCRIPT_DIR}/chat-sandbox-network-policy.yaml"
kubectl apply -f "${SCRIPT_DIR}/chat-sandbox-gateway-egress.yaml"
kubectl apply -f "${SCRIPT_DIR}/chat-crew-pod-dashboard-ingress.yaml"
if [[ "${ADP_CHAT_VERIFY_EXISTING_CONTROLS:-false}" != true ]]; then
  kubectl apply -f "${SCRIPT_DIR}/chat-supervisor-rbac.yaml"
  # The gateway verifies sandbox and Crew pods by reading them (and their Jobs)
  # from the API server before it admits a workload (src/agentauth/workload.py);
  # without this Role every admit answers 404 "not admitted" (dev 2026-10-17).
  kubectl apply -f "${SCRIPT_DIR}/chat-model-rbac.yaml"
fi
if kubectl get job adp-chat-supervisor-once -n "$NAMESPACE" -o json > "$WORK/existing.json" 2>/dev/null; then
  python3 - "$WORK/existing.json" <<'PYCODE'
import json, sys
job = json.load(open(sys.argv[1]))
if job["spec"].get("suspend") is not True or job.get("status", {}).get("active", 0):
    sys.exit("Refusing to replace an active supervisor job")
PYCODE
  kubectl delete job adp-chat-supervisor-once -n "$NAMESPACE" --wait=true
fi
kubectl apply -f "$WORK/supervisor.yaml"
kubectl apply -f "$WORK/objects.json"
kubectl wait --for=condition=Ready scaledjob/chat-agent-worker -n "$NAMESPACE" --timeout=300s
LIVE_SUPERVISOR="$(kubectl get scaledjob chat-agent-worker -n "$NAMESPACE" -o jsonpath='{.spec.jobTargetRef.template.spec.containers[0].image}')"
[[ "$LIVE_SUPERVISOR" == "$SUPERVISOR_IMAGE" ]] || { echo 'Supervisor rollout digest mismatch' >&2; exit 1; }
echo '[deploy-chat] Pinned supervisor and restricted crew template applied; D3 verifies runtime and network enforcement.'
