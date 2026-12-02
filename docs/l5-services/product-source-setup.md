# Install Product source prerequisites

The operator installer creates the selected Well-Architected source role or
Security Continuum integration role and their service policies through Terraform.
It also installs each service's named policy on the existing Product AWS connection.
Use it when setting up these services, including after a new ADP deployment.
The roles are not resources the user needs to create by hand.

Select the Product, project, verified AWS connection, provider account and Region,
and an existing private versioned source bucket first. Source provisioning runs
under the active operator role with existing IAM provisioning permission. It does
not require a separately created provisioning role for local installation.
The operator's initial permissions and any explicit-deny exceptions must be
granted by an administrator. The installer cannot change its own authority or
the Gateway, worker, or ordinary L5 release permission boundaries.

## Private selection

Keep this manifest and all receipts in private operator storage. Use actual
identities from the selected Product, not these illustrative values:

```json
{
  "schema_version": 1,
  "environment": "dev",
  "platform_account_id": "000000000000",
  "product_account_id": "000000000000",
  "region": "us-east-1",
  "state_bucket": "example-private-state",
  "selection": {
    "tenant_id": "example-tenant",
    "product_id": "example-product",
    "project_id": "example-project",
    "source_connection_id": "example-connection",
    "connection_role_name": "ExampleProductConnection",
    "source_bucket": "example-private-source"
  },
  "services": {
    "well_architected": {},
    "security_continuum": {
      "external_id": "replace-with-dedicated-private-external-id",
      "connection_policy_mode": "managed"
    }
  }
}
```

Select one or both services. Continuum requires a dedicated external ID of at
least 32 characters; retain its value for subsequent setup attempts. Its source
bucket must use SSE-S3, versioning and all public-access blocks. The state bucket
must already exist in the selected Region with access for the selected operator.

For a new Continuum source, `connection_policy_mode: managed` installs a dedicated
managed policy and one attachment on the selected Product connection. This avoids
consuming the connection role's shared inline-policy quota. The permissions match
inline mode. Omitting this setting preserves existing inline installations; the
Terraform address move retains their policy without replacement. Changing an
already installed inline policy to managed mode requires a separately reviewed
migration, because the installer rejects policy deletions. It never removes other
connection policies to make room.

Platform and Product accounts are independent selections. For a different Product
account, add `operator_profile` naming that account's authorized operator profile.
The installer clears inherited platform session credentials before using this
explicit profile. It never implicitly assumes another account's role. For an
explicitly selected same-account installation, the existing active role is used.
STS and IAM GetRole resolve and verify its original IAM role ARN, including paths.

## Operator setup and deployment

From the reviewed checkout, run the same module entry point for initial setup or
updates. It prepares its locked Continuum SDK in private storage when needed:

```sh
python3 modules/L5-services/scripts/setup-product-sources.py plan \
  --config "$PRIVATE_SOURCE_MANIFEST" --receipt-dir "$PRIVATE_SOURCE_RECEIPTS"
python3 modules/L5-services/scripts/setup-product-sources.py apply \
  --config "$PRIVATE_SOURCE_MANIFEST" --receipt-dir "$PRIVATE_SOURCE_RECEIPTS"
```

`apply` validates every selection, creates and reviews all selected plans, and
then applies those saved binary plans. Each driver checks the saved plan's digest,
configuration and operator identity. Only the selected source role, source policy,
and connection policy (plus its attachment in managed mode) are allowed; deletion,
replacement and unrelated changes fail.
Each Product keeps separate source-root state and native integration receipts.

For a full fresh platform install or update with an already selected Product
source manifest, the standard launcher runs this installer after core deployment:

```sh
./deploy.sh --aws-profile platform-operator --l5-source-config "$PRIVATE_SOURCE_MANIFEST"
./deploy.sh --aws-profile platform-operator --update --l5-source-config "$PRIVATE_SOURCE_MANIFEST"
```

With `--ci`, the launcher validates existing platform outputs and plans the selected
sources before exiting. It prints a private temporary directory containing the
plans and receipts. This path applies no source changes or native integrations
and creates no deployment checkpoint.

The equivalent environment input is `ADP_L5_SOURCE_SETUP_CONFIG`. The `l5-sources`
checkpoint binds the manifest contents and target; changing either requires a
new deployment run. A core install without a Product selection does not invent
one. After onboarding the Product, use the standalone installer above.

The lower-level source drivers remain available and accept `--active-operator`
when using existing local authority. Their `apply-saved` operation requires the
exact preceding plan receipt. The normal operator installer binds all selected
drivers to the original role resolved at the start of that invocation.

`source_bootstrap_authority_missing` records the failed APIs and exact selected
role ARNs in a private failure receipt. An administrator must resolve the initial
operator grant and applicable deny exceptions. Repeated source installation
cannot repair missing authority by changing deployment or runtime roles.

`native_service_access_denied` identifies a denied Continuum inventory, creation
or readback request and retains its AWS request ID. Check native service eligibility,
the operator's Continuum permissions, and the integration role and bucket
requirements. The failure receipt preserves the applied Terraform receipt and
native submission journal for diagnosis and recovery.

Continuum records Terraform installation before attempting native integration
creation. Its submission journal binds the complete request and client token to
the selected configuration. A native access-denied response with HTTP 403 and a
request ID is retained as a definitive rejection. A later apply checks complete
native inventory first and can retry only that identical request. A timeout,
interrupted send or ambiguous provider failure remains blocked.

AWS retains a Continuum `CreateIntegration` token's terminal result for eight
hours, including failures. Repeating that token preserves idempotency but does
not establish whether a corrected source policy now works.

After a reviewed correction, `--new-attempt-evidence FILE` permits one explicitly
selected new token. It requires `apply-saved` with a reviewed no-op source plan
and cannot combine with `--rejection-evidence`. The private review must bind the
exact configuration, latest definitive native rejection, retained applied
receipt, correction evidence and saved plan digest. It also names a distinct
attempt ID. Calculate its token and request digest without AWS calls or writes:

```sh
python3 modules/L5-services/scripts/continuum-submission.py preview-new-attempt \
  --config "$PRIVATE_SOURCE_CONFIG" --receipt-dir "$PRIVATE_SOURCE_RECEIPTS" \
  --evidence "$PRIVATE_NEW_ATTEMPT_REVIEW"
```

The review record uses `schema_version: 1`, `operation: CreateIntegration`,
`attempt_id`, `configuration_sha256`, `prior_submission_sha256`,
`source_plan_sha256`, `retained_receipt_file`, `retained_receipt_sha256`,
`correction_evidence_file` and `correction_evidence_sha256`. Referenced files stay
beside the review. Begin with `state: prepared_for_coordinator_review`; retain
the preview's exact `client_token` and `request_sha256`. An authorized operator
must review the correction and those exact values, then record
`state: reviewed_by_coordinator` and `coordinator_review` containing
`coordinator`, `reviewed_at` and `authorization`.

```sh
python3 modules/L5-services/scripts/deploy-security-continuum.py apply-saved \
  --active-operator --config "$PRIVATE_SOURCE_CONFIG" \
  --receipt-dir "$PRIVATE_SOURCE_RECEIPTS" \
  --new-attempt-evidence "$PRIVATE_NEW_ATTEMPT_REVIEW"
```

Execution validates the review before applying the saved no-op plan, re-reads
complete native inventory and requires it to be empty, then journals the new
attempt as unknown before sending. The old token, error and entire submission
history remain in `prior_submission`. Only the token changes; the integration
name and provider configuration stay bound to the original request. Unknown,
accepted and confirmed submissions cannot receive a new token. A failed or
interrupted new attempt cannot reuse the same review to allocate another token.

For an older installer whose journal retained only an unknown submission name,
preserve the original `receipt.json` and saved plan as `initial-receipt.json` and
`initial-sources.tfplan` beside a private reviewed rejection record. After an
operator reviews the exact original configuration/plan/driver/request correlation,
the lower-level Continuum driver accepts `--rejection-evidence FILE` during
`apply` or `apply-saved`. It requires the record's `reviewed_by_coordinator` state,
reviewer/authorization, request and configuration digests, the original plan
digest, and one retained CloudTrail event file. It reads that event again from
CloudTrail and verifies its account, Region, operator and definite access denial.
If AWS omitted request parameters, the reviewed record must retain that limitation
and explain the reconstruction. This import does not authorize a changed request
or an unreviewed reset of an unknown submission, and leaves original evidence
untouched. Retain the returned receipt before any further attempt.

## Use the retained outputs

`setup-receipt.json` records plans, state keys and applied resources.
`service-settings.json` supplies Well-Architected's execution-role ARN and bucket,
or Security's `continuum` integration reference and bucket. The external ID stays
in private input/driver storage and is excluded from normal setup output and
service-settings output. Use the existing Product selection APIs to validate
the returned settings and obtain immutable references before saving configuration.
Normal Product ownership and execution consent still apply.

For Well-Architected, keep the independently installed Gateway and worker archive
selection aligned through `ADP_L5_ARCHIVE_BUCKET`. Source provisioning does not
change the worker's archive grants or make a cross-account bucket accessible.
Support eligibility, native Profile setup, binding readiness and successful
assessments remain service qualification steps.

GitHub execution is optional. Its existing protected environment may use a
pre-provisioned OIDC operator role. To wire the source configurations, add a private
`github` selection containing `repository`, `environment` and `operator_role_arn`,
then pass `--publish-github` to the standalone `apply` command. The environment must
be `adp-gateway-deploy-{environment}` and its existing
`ADP_L5_SOURCE_DEPLOY_ROLE_ARN` must match. The installer never writes that role
variable or advertises a local instance role as an OIDC role. It writes
`ADP_L5_WELL_ARCHITECTED_SOURCE_CONFIG_JSON` as a protected variable and
`ADP_L5_SECURITY_CONTINUUM_CONFIG_JSON` as a protected secret because it contains
the dedicated external ID.
