# Managed GitLab container registry

AWS DevOps Agent's [GitLab connection instructions](https://docs.aws.amazon.com/devopsagent/latest/userguide/connecting-to-cicd-pipelines-connecting-gitlab.html) require `read_repository`, `read_virtual_registry`, `read_registry`, `api`, and `self_rotate`. GitLab only exposes `read_registry` when the instance registry is enabled. A project's registry toggle alone is insufficient. Credential preparation checks the read-only Project API's `container_registry_image_prefix` before creating a secret or provider token, and reports `gitlab_container_registry_required` when this instance prerequisite is absent.

The optional `container_registry_enabled` hosting input uses the existing Omnibus registry, encrypted root volume, GitLab token authentication and backup schedule. The deployment must first install the [native service endpoint](../integration-endpoint/README.md). Registry maintenance verifies that endpoint and retains its hostname as `container_registry_domain`. It neither changes the installed package nor exposes the loopback registry directly to the network.

GitLab remains under the portal’s `/gitlab` path. Docker uses the native endpoint’s root `/v2` API. That endpoint already forwards all methods and auth headers without caching; its `/gitlab` origin path delivers requests to `/gitlab/v2/` on the existing nginx server. An exact prefix location with `proxy_pass http://127.0.0.1:5000/v2/` restores the registry path. A second registry nginx server is disabled. The JWT realm remains `https://<portal>/gitlab/jwt/auth`. This uses [GitLab’s registry reverse-proxy configuration](https://docs.gitlab.com/administration/packages/container_registry/) and [Nginx’s documented URI-prefix replacement](https://nginx.org/en/docs/http/ngx_http_proxy_module.html#proxy_pass). The pinned Omnibus version derives `token_realm` from canonical `external_url` and appends `/jwt/auth`. No Gateway routes or distribution settings are changed.

## Existing deployment maintenance

Use the original hosting inputs and backend configuration, including its actual locking mechanism. Older deployments may use DynamoDB locking; deployments migrated to S3 lockfiles must retain `use_lockfile: true`. Never reset a stale DynamoDB digest, disable locking, or initialize an alternate state to make a plan pass.

```bash
python3 modules/source-control/gitlab/scripts/deploy-container-registry.py \
  --account ACCOUNT_ID --env dev --region us-east-1 \
  --retained-inputs /private/gitlab-retained-inputs.json \
  --gitlab-backend /private/gitlab-backend.json \
  --endpoint-backend /private/endpoint-backend.json \
  --endpoint-inputs /private/endpoint.tfvars.json \
  --repository GROUP/PRODUCT/REPOSITORY \
  --work-dir /private/registry-maintenance-review \
  --plan-only
```

The backend JSON contains only the original `bucket`, `key`, `region`, `encrypt` and original `use_lockfile`/`dynamodb_table` settings. Retained input JSON must preserve the existing host, DNS, Cognito, runner and operator identities. For legacy installations, explicit `home_reconciler_policy_name`, `home_reconciler_runtime_reads_enabled` and `root_password_bootstrap_managed` values retain their original policy/credential ownership. These do not change defaults for new installations. A complete original-backend GitLab plan must prove zero managed-resource changes before adopting previously unrecorded installer inputs. The complete native-endpoint plan must also have zero managed-resource changes. Its original state, SSM descriptor and live distribution/VPC-origin readbacks must bind the same GitLab ALB and preserve the authenticated root-path contract. Gateway infrastructure is outside this maintenance scope.

After reviewing both complete plans and the host plan, run the same command without `--plan-only` in a new private work directory. The command regenerates fresh complete plans before applying; it never replays an external saved plan. The host operation binds the existing configuration, secret, SSO/CLI and backup hashes, holds a local lock, preserves prior bytes, and retains an incomplete journal on failure. An incomplete reconfiguration requires explicit reconciliation; subsequent invocations do not silently replay it. This maintenance does not invoke broad host bootstrap, seed credentials, restart Task/scans, or run the reconciler manually.

Verification requires a real anonymous `/v2/` HTTP 401 challenge with the expected JWT realm, an authenticated pull-scoped token/read for the selected existing repository, and HTTP 401 for anonymous and pull-only deletion requests against a nonexistent all-zero digest. The helper creates no images or persistent credentials. The existing home reconciler can subsequently fulfill an already-enabled credential intent through its ordinary loop; report that original-intent convergence separately from the maintenance helper's zero direct credential operations.

The registry include is backed up alongside `gitlab.rb` and `gitlab-secrets.json`. Maintenance updates the exact previously managed backup script to include it; externally modified scripts stop for reconciliation. Restore the include from the same backup timestamp before `gitlab-ctl reconfigure`, as described in the [restore runbook](restore-runbook.md).

Omnibus reconfiguration can finish before the restarted Rails/Puma process accepts traffic. Verification gives its HTTP reads one shared 180-second startup deadline for HTTP 502, 503 or 504, connection refusal/reset, and timeouts. It repeats the same authenticated read without creating credentials or rerunning configuration. Authentication failures, unexpected identities, endpoint mismatches and other transport failures still stop immediately; the denied DELETE probes are never retried. This complements GitLab's [service readiness checks](https://docs.gitlab.com/administration/monitoring/health_check/#readiness) with the actual registry authentication and repository-read checks. Preserve a failed verification receipt and reconcile with the maintained `verify` action after startup; do not replay installation to repeat a health check.
