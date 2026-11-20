#!/usr/bin/env bash
set -euo pipefail
for service in emitter worker; do
  docker build --platform linux/amd64 -f "modules/insights/$service/Dockerfile" \
    -t "insights-$service:ci" - < "insights-$service-context.tar"
  docker run --rm --network none --platform linux/amd64 --entrypoint python \
    -e AWS_REGION=us-east-1 -e AWS_ACCESS_KEY_ID=testing -e AWS_SECRET_ACCESS_KEY=testing \
    -e AWS_EC2_METADATA_DISABLED=true \
    -e L5_INSIGHTS_EVIDENCE_BUCKET=example-bucket -e L5_INSIGHTS_EVIDENCE_KMS_KEY=example-key \
    -e INSIGHTS_GATEWAY_URL=https://gateway.example \
    -e INSIGHTS_PROFILE_URL=https://gateway.example/v1/products \
    -e INSIGHTS_CATALOG_URL=https://gateway.example/v1/catalog \
    "insights-$service:ci" -c 'import server; assert server.health() == {"status": "ok"}'
done
