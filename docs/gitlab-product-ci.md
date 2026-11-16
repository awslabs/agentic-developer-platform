# GitLab CI for a Product

Each repository owns its `.gitlab-ci.yml`: images, services, stages, scripts,
dependencies, artifacts, caches and job rules use ordinary GitLab configuration.
ADP does not prescribe a language or require a single build image.
Select the existing group runner with its tag from GitLab's Runners page.

In **Product → Profile → GitLab CI**, select which existing AWS environments CI
may use. This authorizes the environment's connected role for protected CI jobs
across the Product's registered repositories. The Product owner authorizes shared
connections; personal connections require their owner. Build and test jobs do
not need an AWS environment or this consent.

## Set up each Product once

1. In **Product → Profile → Environments**, connect and verify the AWS account
   and name its environments. Use a Product connection so access survives a
   change of developer; the Product owner manages this connection.
2. Select the environments in **GitLab CI**. This consent covers that Product's
   registered repositories. Adding another repository does not require another
   AWS login, GitLab application registration, or a new set of CI credentials.
3. In each repository, choose images and define the build, test and deployment
   commands in `.gitlab-ci.yml`. Set a deployment job's `environment.name` to the
   selected environment. The job token identifies its repository; ADP derives
   the Product and connected AWS role from the current registration and profile.
   Jobs cannot select another Product or an arbitrary role ARN.

The same setup supports different stacks in different Products: a Python API,
a Node UI, browser tests, or Terraform deployment can use different images and
commands. Application infrastructure and Terraform state belong to the
repository. The shared runner and credential exchange do not contain
application-specific account, bucket, distribution or Product IDs.

### AWS deployment permissions

CI uses the connected role's existing AWS permissions. Enabling an environment
for CI does not upgrade a read-only connection or add service permissions.
Choose deployment access when connecting an account that CI will deploy into,
or import an existing role with the permissions approved by the account owner.
This is an account connection setup task, not a repeated authorization for each
repository or pipeline.

The existing Product AWS setup offers `read-only` and `deploy`. Its generated
`deploy` role uses AWS `PowerUserAccess`, which grants broad non-IAM access in
the target account, subject to its guardrails. Its trust is bound to the Product
and tenant. Account owners who need narrower resource permissions can connect
a custom deployment role instead; Product identity does not narrow an AWS
policy's resource scope automatically.

For an existing restricted shared account, some resources may need an initial
provisioning step by the account owner followed by access to their exact IDs.
For example, a CloudFront tagging permission cannot be assumed to authorize only
creation when it also permits retagging existing distributions. Such a resource
handoff is a consequence of that account's restrictions, not the normal GitLab
CI onboarding flow for every Product. Keep any imports in the application's
Terraform workflow and re-plan against its original state before applying.

For a new Product, connect a deployment-capable role up front so its native
pipeline can provision the application's approved infrastructure directly.

## Product context and AWS access

Request a job ID token with audience `adp-gitlab-ci`:

```yaml
default:
  id_tokens:
    ADP_CI_ID_TOKEN:
      aud: adp-gitlab-ci
```

Use the runner's small static helper inside any supported Linux amd64 image:

```sh
/opt/adp-ci/adp-ci context
/opt/adp-ci/adp-ci run -- npm test
/opt/adp-ci/adp-ci aws -- aws sts get-caller-identity
/opt/adp-ci/adp-ci aws -- terraform plan -input=false
```

`run` and `aws` set `ADP_PRODUCT_ID`, `ADP_PROJECT_ID` and `ADP_CI_RUN_ID` from
verified Product context. An AWS job declares `environment.name` matching the
Product profile. It must run on a protected branch or tag in the registered
repository. Merge request and external-source jobs cannot obtain deployment
credentials. ADP rechecks the running native job, Product membership, saved
consent and the connected role on every renewal. Removing the environment or
changing its connection prevents further issuance; issued STS credentials expire
within 15 minutes.

The `aws` wrapper supplies a temporary AWS configuration using the standard
`credential_process` mechanism. AWS CLI, Terraform and SDKs supporting that
mechanism renew credentials through ADP. No long-lived AWS keys or human ADP
login are required. The internal `aws-credentials` command is for the SDK only;
do not print its output or add it to job scripts or artifacts.

[Example jobs](../modules/source-control/gitlab/runners/ci/example.gitlab-ci.yml)
cover Python, Node, Playwright, Terraform and AWS CLI. Copy only the jobs your
repository needs and replace the illustrative runner tag. Pin image versions
or digests according to your release policy.
Use ordinary GitLab services for databases and caches. Private registry
authentication uses GitLab's existing CI variable mechanism.

Terraform can use GitLab's native state backend separately for every repository.
Declare `backend "http" {}` in the repository's Terraform root, then configure
the job without a stored state password:

```sh
export TF_HTTP_ADDRESS="$CI_API_V4_URL/projects/$CI_PROJECT_ID/terraform/state/app"
export TF_HTTP_LOCK_ADDRESS="$TF_HTTP_ADDRESS/lock"
export TF_HTTP_UNLOCK_ADDRESS="$TF_HTTP_ADDRESS/lock"
export TF_HTTP_LOCK_METHOD=POST TF_HTTP_UNLOCK_METHOD=DELETE
export TF_HTTP_USERNAME=gitlab-ci-token TF_HTTP_PASSWORD="$CI_JOB_TOKEN"
if [ -n "${CI_SERVER_TLS_CA_FILE:-}" ]; then
  SSL_CERT_FILE=$(mktemp)
  cat /etc/ssl/certs/ca-certificates.crt "$CI_SERVER_TLS_CA_FILE" > "$SSL_CERT_FILE"
  export SSL_CERT_FILE
fi
/opt/adp-ci/adp-ci aws -- terraform init -input=false
/opt/adp-ci/adp-ci aws -- terraform plan -input=false
```

Choose a distinct state name for each stack or environment in a repository.
GitLab's job-token permissions still apply; state writes require the appropriate
repository access. Keep state credentials and job ID tokens out of logs and
artifacts. The native API URL can use GitLab's public front door while the
runner uses a private endpoint. Include both the image's public CA bundle and
the runner-provided private CA. `SSL_CERT_FILE` passes a file path to Terraform,
avoiding the operating system's environment-value size limit for a full bundle.
Using only the private CA with `TF_HTTP_CLIENT_CA_CERTIFICATE_PEM` replaces
Terraform's public trust roots and breaks public endpoints. The example uses
the bundle path in the standard Terraform, Debian and Alpine images; adjust it
for other images. The temporary CA file lives inside the disposable job. Keep
TLS verification enabled.

## Build and deploy container images

Put a normal Dockerfile and build/deploy jobs in the repository. The runner
provides `/opt/adp-ci/buildctl` and `BUILDKIT_HOST`; no Docker service is needed
in `.gitlab-ci.yml`. BuildKit runs as an unprivileged user on that job's EC2 VM.
Multi-stage Dockerfiles, build arguments and secret mounts work with its standard
Dockerfile frontend. Linux amd64 builds are supported; cross-platform emulation
and privileged build steps are outside this default setup.

For a build without AWS access, export an image to a job artifact:

```sh
/opt/adp-ci/buildctl build --frontend dockerfile.v0 \
  --local context=. --local dockerfile=. \
  --output type=oci,dest=image.tar
```

For ECR, provision the repository using the application's infrastructure, copy
[build-ecr.sh](../modules/source-control/gitlab/runners/ci/build-ecr.sh) into the
repository's `ci/` directory, and use the `container-build` job in the example.
Set `ECR_REPOSITORY` and the authorized Product environment. The script obtains
registry authentication through the Product role, removes its temporary auth
file on exit, and publishes `build-metadata.json` with `containerimage.digest`.
Tags include the commit and job ID, so retries also work with immutable ECR tags.
Keep the image reference and digest as deployment inputs. The next job can run
Terraform or AWS CLI through `adp-ci aws` to deploy that digest to the Product's
chosen ECS, EKS or other container service. The connected role needs
permissions for the ECR repository and target service, including any required
service-role delegation. ADP does not choose a deployment platform for the repo.

Use `--opt build-arg:NAME=value` for non-secret build arguments. Pass secrets with
`--secret id=name,src=/path/to/file` and consume them with Dockerfile
`RUN --mount=type=secret,id=name`; never put credentials in build arguments,
Dockerfiles, layers or artifacts. The ECR script forwards extra BuildKit options.

Local builder cache disappears with the job VM. For reuse across pipelines,
optionally provide BuildKit `--import-cache` and `--export-cache` registry options
for a separate repository with mutable cache tags that the Product role can
access. There is no shared host cache between Products. Limit secret-bearing
inputs and exported cache access using the repository's release policy.

The builder retains process isolation and the host's network restrictions.
Dockerfile `RUN` steps can reach public package registries and cannot reach
instance metadata or arbitrary private VPC addresses. Only the builder socket is
shared into jobs; the host Docker socket and builder filesystem are not mounted.
The builder has a 1 CPU / 3 GiB memory limit, runs one build step at a time, and
uses bounded cache garbage collection. It stops and its disk is deleted when the
single-use job VM is removed. These are shared defaults, not a new per-Product
configuration form.

## Shared runner defaults

- One disposable Linux amd64 VM per job, destroyed after use; zero idle job VMs.
- Up to two jobs per registered group; additional jobs queue normally.
- 1 CPU and 4 GiB per build container, up to three bounded service containers,
  and 512 MiB shared memory for browser tests.
- Public HTTP/HTTPS for registries, packages and AWS APIs through the VPC's
  existing outbound route. GitLab and the CI cache retain private endpoints.
- No privileged containers, host networking, host Docker socket, instance
  credentials, or general access to other private VPC services.

Choose images containing the tools your scripts use. Standard images running as
root can access the shared checkout with the runner's bounded container
capabilities. Custom non-root images must be compatible with GitLab's checkout
permissions; they are not automatically rewritten by ADP.

The runner release requires newly built job/helper artifacts and a host AMI
containing the static helper and current firewall. Source checks alone do not
establish that a deployment runs this contract. The normal protected release
must verify native jobs, artifacts and idle cleanup before claiming readiness.

Disposable job hosts use public DNS (Cloudflare `1.1.1.1`) for registries,
packages and AWS APIs. This avoids VPC private DNS routing Product AWS calls
into the platform's private endpoints. GitLab and runner cache keep their
verified private host mappings; other private destinations remain blocked.
