# Private TLS for GitLab runners

The `infra/` root provides a private CA, an exact-host server certificate and its
ACM import when the installation has no existing private certificate. It uses no
public DNS validation or hosted private-CA service. An existing customer-managed
certificate can still be supplied directly to the GitLab instance root.

Use a separate encrypted backend at
`<environment>/modules/gitlab-runner-tls/terraform.tfstate`. Its private keys stay
in that protected state; never publish plan JSON or state. Required inputs are
`account_id`, `aws_region`, `environment`, `private_zone_name` and `gitlab_domain`.
Bind the names to the existing GitLab private zone and instance configuration.
This root does not create DNS, alter listeners, or grant IAM permissions.

After the saved plan is reviewed and applied, pass `certificate_arn` to the
canonical GitLab installer. Retain `root_certificate_pem` and its SHA-256 from
this independent CA owner before running the
[CA exporter](../../docs/runner-registration-live.md#export-and-verify-the-ca).
The exporter must verify that root, the leaf hostname and the live private HTTPS
endpoint before storing manager trust. Do not infer approval from the leaf
returned by ACM. Trust is used only by the selected GitLab runners.

The leaf lasts one year, with renewal planned during its final 30 days. Rerunning
Terraform exposes renewal in the saved plan; imported ACM certificates do not
renew themselves. Reconcile the certificate ARN through the GitLab instance root
and repeat the exporter and runner health checks before declaring renewal done.
CA renewal changes trust and requires reviewing the new root fingerprint and
draining/requalifying managers. Preserve the backend for subsequent deployments.
