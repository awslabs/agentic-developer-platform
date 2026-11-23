# Export the runner CA through a managed SSM session

Use this path when the deployment operator cannot resolve or reach GitLab's
private hostname directly. The maintained exporter opens a forward through the
existing GitLab instance to its own internal ALB, verifies the original HTTPS
hostname and approved root, exports the public CA chain, then closes its session.
No manual tunnel, DNS change, host credentials or TLS bypass is required.

The GitLab hosting, runner TLS and separate CA-exporter Terraform roots must
already exist in their original backends. This operation creates no host or IAM
resource. Keep the ordinary deployment review and worker qualification gates.

## Operator prerequisites

Use the Linux x86-64 deployment host, its existing named AWS profile, Python
with `boto3`, `httpx` and `cryptography`, and OpenSSL. Linux `/proc` provides the
process and socket ownership checks. The existing GitLab host must be SSM Online
with SSM Agent 3.1.1374.0 or newer and able to reach its ALB on port 443.

Use the pinned Session Manager plugin 1.2.896.0. The maintained build-tool
preparer downloads and verifies it into a new private directory without a
system installation; it also stages the Packer version used by runner builds:

```bash
python3 modules/source-control/gitlab/runners/scripts/prepare_ami_tools.py "$TOOLS_DIR"
```

This requires `dpkg-deb`. Set `plugin_file` below to the absolute
`$TOOLS_DIR/session-manager-plugin` path, or reuse that already prepared binary.
The exporter verifies the exact vendor binary hash and version. The plugin's
fixed `/usr/local/sessionmanagerplugin/seelog.xml` must be absent (the pinned
default disables logging) or have logging fully disabled. Enabled logging is
rejected before opening a session because the plugin can log its stream URL.
The exporter does not change global logging configuration.

The operator needs read access to the three selected state objects and resource
metadata, permission to start this SSM document on the existing GitLab host and
close/read its own session, and permission to assume the existing exporter
role. The exporter role stays limited to the original certificate and CA
secret. It receives no GitLab administrator or runner-token access.

## Prepare and review the operation

Create an operator-only directory and a mode-0600 JSON configuration outside the
checkout. The following values are fictional examples; use the deployment's
recorded account, role, backend keys, approved root and private paths. Allocate
one new UUID and retain it throughout this operation.

```json
{
  "operation_id": "00000000-0000-4000-8000-000000000001",
  "aws_profile": "customer",
  "account_id": "123456789012",
  "region": "us-east-1",
  "environment": "dev",
  "operator_role_arn": "arn:aws:iam::123456789012:role/deployment-operator",
  "state_bucket": "adp-terraform-state-123456789012",
  "state_keys": {
    "gitlab": "dev/modules/gitlab/terraform.tfstate",
    "tls": "dev/modules/gitlab-runner-tls/terraform.tfstate",
    "exporter": "dev/modules/gitlab-runner-ca-exporter/terraform.tfstate"
  },
  "approved_root_file": "/secure/adp/root-ca.pem",
  "approved_root_sha256": "REPLACE_WITH_APPROVED_PEM_FILE_SHA256",
  "plugin_file": "/secure/adp/tools/session-manager-plugin"
}
```

The fingerprint hashes the approved PEM file bytes. Obtain approval for that
root independently of the leaf returned by ACM. The prepare command verifies
it against the original TLS state and the certificate chain:

```bash
python3 modules/source-control/gitlab/scripts/export-runner-ca-session.py prepare \
  --config "$CA_CONFIG" --plan "$CA_PLAN"
```

Review the private plan's account, operator, three original state identities,
instance, ALB, listener, exporter trust/policy hashes, CA secret, root, source and
plugin bindings. Preparation reads original Terraform state in memory, resource
metadata and public certificates; it does not start a session or read/write a
Secrets Manager value. Keep the returned plan SHA-256.
Plans expire after 20 minutes; prepare a new plan before execution if necessary.

## Execute once

After the existing review, one invocation manages the forward, export and
cleanup:

```bash
python3 modules/source-control/gitlab/scripts/export-runner-ca-session.py execute \
  --plan "$CA_PLAN" --plan-sha256 "$CA_PLAN_SHA256"
```

The command rechecks the original resources and proves the plugin owns only
the selected loopback listener before contacting GitLab. TLS still verifies the
original GitLab hostname; the HTTP Host and `/gitlab` prefix are preserved.
Only the local Python process assumes the exporter role. The stream token enters
the pinned plugin through its environment interface and never through arguments
or logs.

The fixed operation UUID is the CA secret version's idempotency token. The
exporter reads that exact version before writing and after any ambiguous write
response. Success requires the exact approved chain in `AWSCURRENT`. The receipt
also requires the original plugin's listener to close and the exact SSM session
to disappear from Active and appear in History as Terminated.

The session work has a two-minute deadline and bounded cleanup. Interruptions
run the same cleanup. A missing AWS response, unavailable session listing or
unfinished cleanup remains a failed operation with a private recovery receipt;
it is never reported as absence or success.

## Recover an interrupted operation

The durable journal prevents a second `StartSession` for the same operation.
Preserve it and the reviewed plan. Cleanup can run with refreshed credentials
for the same original operator role, including if the old root or plugin file
has been removed:

```bash
python3 modules/source-control/gitlab/scripts/export-runner-ca-session.py cleanup \
  --plan "$CA_PLAN" --plan-sha256 "$CA_PLAN_SHA256"
```

Recovery checks the recorded process identity before signaling it and checks
the session's exact owner, target, document, reason and start time. It never
starts another session or deletes the shared CA secret. A cleanup receipt does
not turn an earlier failed export into a new successful test. If a CA write
remains unresolved, read back its recorded operation version with the exporter
identity before deciding on another attempt; do not allocate a replacement UUID
to bypass an unresolved write.

Continue with the [manager access and registration checks](runner-registration-live.md#export-and-verify-the-ca).
CA export verifies private HTTPS and trust; manager, CI job, clone, artifact and
isolation acceptance remain separate.
