#!/usr/bin/env bash
# Publish the role templates referenced by AWS connection setup.
set -euo pipefail

environment="${1:?Usage: publish-aws-role-templates.sh ENVIRONMENT}"
module_root="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
bucket=$(aws ssm get-parameter \
  --name "/adp/${environment}/gateway/frontend-bucket" \
  --query "Parameter.Value" --output text)

for template in aws_role_v1 aws_role_v2 aws_role_deploy_v1 aws_role_product_v1; do
  aws s3 cp \
    "${module_root}/src/auth/cfn_templates/${template}.yaml" \
    "s3://${bucket}/cfn-templates/${template}.yaml" \
    --content-type application/x-yaml
done

aws s3 cp \
  "${module_root}/../domain-apps/superplane/infra/cluster-connectivity/aws_role_superplane_v1.yaml" \
  "s3://${bucket}/cfn-templates/aws_role_superplane_v1.yaml" \
  --content-type application/x-yaml
