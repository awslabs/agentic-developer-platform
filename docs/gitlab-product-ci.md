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
