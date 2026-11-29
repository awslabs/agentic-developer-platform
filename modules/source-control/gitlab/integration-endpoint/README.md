# Native-service endpoint for managed GitLab

AWS DevOps Agent accepts a root HTTPS URL for GitLab registration. ADP's portal
serves GitLab at `/gitlab`. This optional Terraform root provides a machine-client
endpoint for the same instance and repositories, using the installed private
GitLab CloudFront VPC origin with `/gitlab` as its origin path. It does not move
repositories or replace the portal, SSO, canonical URLs or existing distribution.

See the [AWS GitLab API contract](https://docs.aws.amazon.com/devopsagent/latest/APIReference/API_GitLabDetails.html)
and [GitLab connection guide](https://docs.aws.amazon.com/devopsagent/latest/userguide/connecting-to-cicd-pipelines-connecting-gitlab.html).

Use an independent state key, such as
`dev/modules/gitlab-integration-endpoint/terraform.tfstate`. Read the current
portal distribution and verify its GitLab origin's ALB DNS and VPC-origin ID
against the original GitLab installation before supplying them. Carry forward
the portal's WAF and logging settings. Review the complete plan: only this root's
distribution and endpoint metadata should be new. Do not change the existing
GitLab or portal resources to install this endpoint.

After deployment, verify an authenticated GitLab API project read and repository
fetch through the new endpoint against the canonical instance. Compare project
ID, namespace, canonical web/clone URLs and exact commit. Verify anonymous
requests cannot read private repositories and that the existing ALB denial of
operational metrics/readiness still applies. Then register through the supported
ADP service-setup API with a dedicated, Product-scoped credential. Endpoint
installation alone does not qualify an AWS integration.

The SSM identity reference is deployment-owned. Consumers must verify the
canonical instance URL and independent native project readback; an arbitrary
user-entered hostname is never a trusted alias.
