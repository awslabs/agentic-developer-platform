#!/usr/bin/env bash
set -euo pipefail

module_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
usage() {
  echo 'Usage: deploy.sh [--infra|--emitter|--worker|--distiller|--continuous|--disable-continuous|--verify|--bootstrap-ci] [--plan] --env ENV --region REGION [--image ECR_IMAGE@sha256:DIGEST] [--additional-cells JSON_ARRAY with --infra for an enabled controller] [--account ACCOUNT_ID --kms-key-arn EXISTING_KEY_ARN for --bootstrap-ci]' >&2
  exit 2
}

stage=infra
plan=false
environment=
region=
image=
bootstrap_account=
kms_key_arn=
additional_cells=
while (($#)); do
  case "$1" in
    --infra|--emitter|--worker|--distiller|--continuous|--disable-continuous|--verify|--bootstrap-ci) stage="${1#--}" ;;
    --plan) plan=true ;;
    --env|--region|--image|--account|--kms-key-arn|--additional-cells)
      (($# >= 2)) || usage
      case "$1" in
        --env) environment="$2" ;;
        --region) region="$2" ;;
        --image) image="$2" ;;
        --account) bootstrap_account="$2" ;;
        --kms-key-arn) kms_key_arn="$2" ;;
        --additional-cells) additional_cells="$2" ;;
      esac
      shift ;;
    *) usage ;;
  esac
  shift
done
[[ "$environment" =~ ^[a-z][a-z0-9-]*$ && "$region" =~ ^[a-z]{2}-[a-z]+-[0-9]+$ ]] || usage
[[ "$environment" == dev || "$environment" == prod ]] || usage
[[ -z "$additional_cells" || "$stage" == infra ]] || usage

if [[ "$stage" == bootstrap-ci ]]; then
  [[ "$plan" == false && -z "$image" && "$bootstrap_account" =~ ^[0-9]{12}$ ]] || usage
  [[ "$kms_key_arn" =~ ^arn:aws:kms:${region}:${bootstrap_account}:key/([a-f0-9]{8}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{12}|mrk-[a-f0-9]{32})$ ]] || usage
  python3 - "$module_dir/deployment-policy.json.tftpl" "$environment" "$region" "$bootstrap_account" "$kms_key_arn" <<'PYTHON'
import json
import sys
from pathlib import Path
from string import Template

source, environment, region, account, kms_key_arn = sys.argv[1:]
policy = Template(Path(source).read_text()).substitute(
    environment=environment, region=region, aws_account_id=account, evidence_kms_key_arn=kms_key_arn,
)
print(json.dumps(json.loads(policy), indent=2))
PYTHON
  exit
fi

[[ -z "$bootstrap_account" && -z "$kms_key_arn" ]] || usage
[[ -z "$image" || "$stage" == emitter || "$stage" == distiller || "$stage" == worker ]] || usage
[[ "$stage" != verify || "$plan" == false ]] || usage
if [[ "$stage" == emitter || "$stage" == distiller || "$stage" == worker ]]; then
  [[ "$image" =~ ^[a-zA-Z0-9._:/-]+@sha256:[a-f0-9]{64}$ ]] || usage
fi

account_parameter="${ADP_INSIGHTS_ACCOUNT_PARAMETER:-/adp/${environment}/platform/account-id}"
account=$(aws ssm get-parameter --name "$account_parameter" --region "$region" --query Parameter.Value --output text)
[[ "$account" =~ ^[0-9]{12}$ ]] || { echo 'Account parameter must contain a 12-digit account ID' >&2; exit 2; }
active_account=$(aws sts get-caller-identity --query Account --output text)
[[ "$account" == "$active_account" ]] || { echo 'Active identity differs from the SSM target account' >&2; exit 2; }
if [[ "$stage" == worker ]]; then
  [[ "$image" =~ ^${account}\.dkr\.ecr\.${region}\.amazonaws\.com/adp-${environment}-insights-worker@sha256:[a-f0-9]{64}$ ]] || usage
fi

backend=("-backend-config=bucket=adp-terraform-state-${account}" "-backend-config=key=${environment}/modules/insights/terraform.tfstate" "-backend-config=region=${region}" "-backend-config=encrypt=true" "-backend-config=dynamodb_table=adp-terraform-locks")
terraform -chdir="$module_dir/platform" init -input=false -reconfigure "${backend[@]}"

if [[ "$stage" == verify ]]; then
  terraform -chdir="$module_dir/platform" output -json
  verify_directory=$(mktemp -d)
  trap 'rm -rf "$verify_directory"' EXIT
  kubeconfig="$verify_directory/kubeconfig"
  cluster_name="adp-${environment}-eks-cluster"
  cluster_context="arn:aws:eks:${region}:${account}:cluster/${cluster_name}"
  aws eks update-kubeconfig --name "$cluster_name" --region "$region" --kubeconfig "$kubeconfig" --alias "$cluster_context" >/dev/null
  kubectl --kubeconfig "$kubeconfig" --context "$cluster_context" -n adp-insights get deployment insights-emitter insights-distiller
  exit
fi

terraform -chdir="$module_dir/platform" validate
outputs=$(terraform -chdir="$module_dir/platform" output -json)
saved_images=$(python3 -c '
import json
import re
import sys

outputs = json.load(sys.stdin)
if not isinstance(outputs, dict):
    raise ValueError("Terraform outputs must be an object")
images = []
for name in ("emitter_image", "distiller_image", "worker_image"):
    value = outputs[name]["value"] if name in outputs else ""
    if not isinstance(value, str) or (value and not re.fullmatch(r"[a-zA-Z0-9._:/-]+@sha256:[a-f0-9]{64}", value)):
        raise ValueError(f"Invalid saved {name}")
    images.append(value)
print("|".join(images))
' <<< "$outputs")
IFS='|' read -r emitter_image distiller_image worker_image <<< "$saved_images"
if [[ -n "$worker_image" ]]; then
  [[ "$worker_image" =~ ^${account}\.dkr\.ecr\.${region}\.amazonaws\.com/adp-${environment}-insights-worker@sha256:[a-f0-9]{64}$ ]] || usage
fi
if [[ "$stage" == continuous ]]; then
  [[ -z "$image" && -n "$emitter_image" && "$emitter_image" == "${ADP_CONTINUOUS_EMITTER_IMAGE:-}" ]] || usage
  [[ -n "${ADP_CONTINUOUS_WORKER_IMAGE:-}" && "${ADP_CONTINUOUS_WORKER_IMAGE}" =~ ^${account}\.dkr\.ecr\.${region}\.amazonaws\.com/adp-${environment}-insights-worker@sha256:[a-f0-9]{64}$ ]] || usage
  [[ -n "${TF_VAR_insights_cell_id:-}" && "${TF_VAR_enable_worker_repository:-}" == true ]] || usage
  [[ -n "${TF_VAR_insights_service_gateway_url:-}" && -n "${TF_VAR_insights_export_gateway_url:-}" ]] || usage
  worker_image="$ADP_CONTINUOUS_WORKER_IMAGE"
fi
if [[ "$stage" == emitter ]]; then emitter_image="$image"; fi
if [[ "$stage" == distiller ]]; then distiller_image="$image"; fi
if [[ "$stage" == worker ]]; then worker_image="$image"; fi
vars=("-var=environment=${environment}" "-var=aws_region=${region}" "-var=aws_account_id=${account}"
      "-var=emitter_image=${emitter_image}" "-var=distiller_image=${distiller_image}" "-var=worker_image=${worker_image}")
if [[ "$stage" == continuous ]]; then
  vars+=("-var=insights_source_refresh_enabled=true" "-var=insights_native_refresh_enabled=true" "-var=insights_cell_id=${TF_VAR_insights_cell_id}"
         "-var=insights_service_gateway_url=${TF_VAR_insights_service_gateway_url}"
         "-var=insights_export_gateway_url=${TF_VAR_insights_export_gateway_url}")
elif [[ "$stage" == disable-continuous ]]; then
  vars+=("-var=insights_source_refresh_enabled=false" "-var=insights_native_refresh_enabled=false")
else
  saved_refresh=$(terraform -chdir="$module_dir/platform" show -json | python3 -c '
import json
import re
import sys

state = json.load(sys.stdin)
resources = state.get("values", {}).get("root_module", {}).get("resources", [])
controllers = [resource for resource in resources if resource["address"] in (
    "kubernetes_cron_job_v1.continuous[0]", "kubernetes_cron_job_v1.continuous[\"primary\"]")]
additional = [resource for resource in resources if resource["address"].startswith("kubernetes_cron_job_v1.continuous[") and resource not in controllers]
if len(controllers) > 1 or (additional and not controllers):
    raise ValueError("Ambiguous saved continuous configuration")
if not controllers:
    print("false|false||||[]")
else:
    containers = controllers[0]["values"]["spec"][0]["job_template"][0]["spec"][0]["template"][0]["spec"][0]["container"]
    controller = next(container for container in containers if container["name"] == "controller")
    settings = {item["name"]: item["value"] for item in controller["env"]}
    source = settings["INSIGHTS_SOURCE_REFRESH_ENABLED"]
    native = settings["INSIGHTS_NATIVE_REFRESH_ENABLED"]
    cell = settings["INSIGHTS_CELL_ID"]
    if source != "true" or native not in ("true", "false") or not re.fullmatch(r"[a-zA-Z0-9_-]{1,36}", cell):
        raise ValueError("Invalid saved continuous configuration")
    service = settings.get("INSIGHTS_SERVICE_GATEWAY_URL", "")
    export = settings.get("INSIGHTS_EXPORT_GATEWAY_URL", "")
    origin = r"https://[a-z0-9.-]+(:[0-9]+)?(/[a-zA-Z0-9_-]+)*"
    if not re.fullmatch(origin, service) or (native == "true" and not re.fullmatch(origin, export)) or (export and not re.fullmatch(origin, export)):
        raise ValueError("Invalid saved continuous authority URLs")
    cells = []
    for resource in additional:
        entries = resource["values"]["spec"][0]["job_template"][0]["spec"][0]["template"][0]["spec"][0]["container"]
        entry = next(item for item in entries if item["name"] == "controller")
        extra = {item["name"]: item["value"] for item in entry["env"]}
        identifier = extra.get("INSIGHTS_CELL_ID", "")
        if (not re.fullmatch(r"[a-z0-9]([a-z0-9-]{0,34}[a-z0-9])?", identifier) or identifier in (cell, "primary")
                or resource["address"] != "kubernetes_cron_job_v1.continuous[" + json.dumps(identifier) + "]"
                or any(extra.get(key) != settings.get(key) for key in (
                    "INSIGHTS_SOURCE_REFRESH_ENABLED", "INSIGHTS_NATIVE_REFRESH_ENABLED",
                    "INSIGHTS_SERVICE_GATEWAY_URL", "INSIGHTS_EXPORT_GATEWAY_URL"))):
            raise ValueError("Invalid additional saved continuous configuration")
        cells.append(identifier)
    if len(cells) > 19 or len(set(cells)) != len(cells):
        raise ValueError("Invalid additional saved cells")
    print("|".join((source, native, cell, service, export, json.dumps(sorted(cells), separators=(",", ":")))))
')
  IFS='|' read -r source_refresh native_refresh cell_id service_gateway_url export_gateway_url additional_cell_ids <<< "$saved_refresh"
  if [[ -n "$additional_cells" ]]; then
    [[ "$source_refresh" == true ]] || usage
    additional_cell_ids="$additional_cells"
  fi
  vars+=("-var=insights_source_refresh_enabled=${source_refresh}" "-var=insights_native_refresh_enabled=${native_refresh}"
         "-var=insights_additional_cell_ids=${additional_cell_ids}")
  if [[ "$source_refresh" == true ]]; then
    vars+=("-var=insights_cell_id=${cell_id}" "-var=insights_service_gateway_url=${service_gateway_url}"
           "-var=insights_export_gateway_url=${export_gateway_url}")
  fi
fi
plan_directory=$(mktemp -d)
trap 'rm -rf "$plan_directory"' EXIT
# An installed emitter must retain operator-owned receiver configuration on
# every stage. Never turn an unreadable parameter into an empty key map/default.
if [[ -n "$emitter_image" ]]; then
  python3 "$module_dir/scripts/read-receiver-config.py" --environment "$environment" --region "$region" \
    --account "$account" --output "$plan_directory/receiver.tfvars.json"
  vars+=("-var-file=$plan_directory/receiver.tfvars.json")
fi
if [[ "$plan" == true ]]; then
  terraform -chdir="$module_dir/platform" plan -input=false "${vars[@]}"
else
  plan_file="$plan_directory/deploy.tfplan"
  terraform -chdir="$module_dir/platform" plan -input=false "${vars[@]}" -out="$plan_file"
  terraform -chdir="$module_dir/platform" apply -input=false "$plan_file"
fi
