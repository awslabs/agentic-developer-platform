# Coordinated release builders

This explicit Superplane root supplies the missing executor and SkyPilot image
builders for the coordinated release workflow. It preserves the existing API,
controller, monitor and dedicated paid-worker builders and their state owners.
The new names include `superplane-release-` so retained legacy roles are not
adopted or replaced. It creates no GPU capacity and performs no runtime rollout.

Use a separate backend key such as
`dev/modules/superplane/release-builders/terraform.tfstate` in the existing
installation state bucket. Supply `account_id`, `region`, `environment`,
`dispatcher_role_name`, and `enabled=true` in private Terraform inputs. Initialize,
save a plan, review its exact account and resource actions, then apply that saved
plan with the authorized infrastructure operator. A failed partial apply must
retain this backend; re-plan against it before continuing.

Each builder has its own role, matching permissions boundary, source prefix, log
group and output ECR repository. SkyPilot additionally reads the maintained
DeepWiki base image repository referenced by its Dockerfile. These repositories
must already exist. The root adds one separately named inline policy to the
existing GitHub build dispatcher for these two projects, source uploads and image
reads. It does not own that role, change its trust, edit its existing policies or
modify bucket policies. Review this additional scope before applying.

After a successful apply, configure GitHub environment `adp-build-dev`:

- `ADP_ACCOUNT_ID`, `ADP_DEPLOY_REGION`, `ADP_STATE_BUCKET`: the verified target.
- `ADP_SUPERPLANE_EXECUTOR_PROJECT`: the executor output project.
- `ADP_SUPERPLANE_SKYPILOT_PROJECT`: the SkyPilot output project.
- `ADP_SUPERPLANE_PYTHON_IMAGE`: an independently inspected, digest-pinned Python
  **3.12** image. The executor checks the Python minor version during its build.
- Preserve `ADP_BUILD_ROLE_ARN` as the existing reviewed dispatcher.

The paid worker continues to use its dedicated builder. Do not point these
variables at arbitrary builders or reuse the paid-worker role for another image.
A configured builder does not establish deployment readiness. The deploy
GitHub environment also requires the protected installation YAML, authenticated
verification credential and an installation operator with the existing domain
release permissions. Preserve the actual installation settings and migrate the
schema using the maintained installation flow before rollout.

Run `terraform test` for disabled-resource and IAM/source isolation checks.

The worker also requires the exact OS maintenance packages named in
`executor/awscli-build/libuuid-lock.json`; a Python minor-version check alone
does not establish base compatibility. Mirror a reviewed base into each consumer
repository with `releases/publish_oci.py`. Select the executor copy using
`ADP_SUPERPLANE_EXECUTOR_PYTHON_IMAGE`; the shared Python variable remains the
paid-worker default. This preserves each builder's existing repository scope.

The optional `enable_paid_progress_read` flag adds a separate inline policy to
the build dispatcher allowing only `s3:GetObject` on paid-build `child.json`
progress records. S3 requires both GetObject and the existing PutObject grant
for conditional If-Match updates. This grants no new write scope or claim reset.
Prepare and review its plan separately; preserve original dispatch receipts.
