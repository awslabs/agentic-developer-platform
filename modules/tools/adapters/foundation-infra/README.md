# Adapter foundation access

This child module provisions a dedicated namespace, a pod IRSA trust role and the
namespaced read permissions used by the canonical adapter runtime observer.
The renderer continues to own the ServiceAccount, ConfigMap, Deployment, Service
and PodDisruptionBudget. The role has no AWS permission policy at foundation time.

The parent deployment must supply all inputs and bind its Kubernetes provider to
the same reviewed EKS cluster. This module checks the AWS account, region, cluster
ARN, OIDC issuer and STS audience; a child module cannot inspect a caller's opaque
Kubernetes provider configuration. Use the cluster's described endpoint and CA
with credentials for that target, and verify the target before applying.

The parent also owns EKS access-entry mapping for the existing verifier group,
workflow mutation access, network policy, publication infrastructure, release
admission and independent post-deployment acceptance. Instantiating this module
is required in the protected foundation stage and the normal installation path;
these files alone do not enable deployment.

Pass `namespace` and `runtime_role_arn` outputs to the reviewed adapter renderer.
The IAM role trusts only the `tool-adapters` ServiceAccount in that namespace.
Provider token and key permissions require a later reviewed Terraform change.
Existing namespaces, connections, roles and GitHub App registration are separate.

The verifier can read the five named renderer objects, list and reread controller
objects in this dedicated namespace, and GET the exact adapter service proxy. It
has no secret reads, pod exec, token creation or write verbs. Kubernetes RBAC does
not constrain a list by labels; the observer additionally validates selectors,
ownership, source, image and release bindings.

Run offline provider-mocked checks with `terraform init -backend=false` followed
by `terraform test`. Real deployment still requires the parent target checks,
reviewed plan, effective IAM/RBAC/network verification and native receipts.
