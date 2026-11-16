# Ingestion with private AWS endpoints

The isolated ingestion pod admits a queue message through STS and SQS before the
content parser starts. When private DNS resolves these AWS services to interface
endpoints, the public-TLS rule cannot reach them. Keep the base network policy:
removing its private-network exclusions would permit arbitrary VPC access.

The platform operator can render an additional policy from the target cluster's
actual VPC and the STS/SQS endpoint interface IDs. Discovery needs
`eks:DescribeCluster`, `ec2:DescribeVpcEndpoints`, and
`ec2:DescribeNetworkInterfaces`; it makes no AWS changes. The Context release
identity deliberately has no EC2 discovery authority, so run this as a platform
network prerequisite, before releasing ingestion, using an identity that already
has those read permissions. No broadening of the Context release role is needed.

```sh
python3 modules/agent-context/scripts/ingestion-endpoint-policy.py \
  --cluster "$TARGET_CLUSTER" --region "$AWS_REGION" --namespace agent-context \
  > ingestion-endpoints.json
kubectl --context "$TARGET_CONTEXT" apply --dry-run=server -f ingestion-endpoints.json
kubectl --context "$TARGET_CONTEXT" apply -f ingestion-endpoints.json
```

Confirm the AWS account and matching Kubernetes context first, and review the
rendered addresses. The generated policy adds only TCP 443 to individual IPv4
endpoint hosts. Discovery errors fail the command; never apply partial output.
If no such endpoints exist, the policy grants no additional egress. The base
policy continues to permit the public AWS endpoints. Reconcile this policy when
endpoints are replaced or removed; it is separate from the ordinary Context
release manifests and survives their application.

Verify DNS resolution and TCP reachability from an isolated admission pod, then
verify a real registered source reaches a terminal result. The Gateway service
origin has no explicit port: the Service listens on 80 and routes to pod port
8080, which remains the destination allowed by the pod network policy.

The parser receives neither the receiver's IRSA token nor shared AWS credentials.
S3 object capabilities must use SigV4: KMS-encrypted objects reject legacy SigV2
presigned requests in us-east-1. Test both a source read and a derived-content
write; successfully registering an asset does not establish ingestion success.
