# Connections and existing credentials

Settings → Connections is the entry point for GitHub, Jira and Slack. There is
one card per service. GitHub repository installation remains the primary GitHub
action. Optional personal profile access is inside that card. It requests only
`read:user`; it does not replace repository access from a PAT or installation.

Settings → Credentials continues to manage AWS roles and other credentials.
There is no GitHub PAT setup form or dedicated legacy-token section. GitHub,
Jira and Slack OAuth connections are managed only in Connections. Any bearer
credentials retained by another deployment use the ordinary credential list,
with agent consent, expiration and explicit removal. The general vault API and
workspace PAT grace policy are unchanged by this UI change.

## Provider app setup

A human platform administrator registers one reusable OAuth app per provider in
Connections. Other users see **Setup required** until the app is registered.
Failure to read provider metadata is **Unavailable**, never permission to
replace or recreate an existing app.

1. Open the provider's developer console from the service card. Create an OAuth
   app and enable the listed permissions. For Jira Cloud, use OAuth 2.0 (3LO)
   and enable sharing for other users. For Slack, use user token scopes.
2. Enter the client ID and client secret in the ADP form. ADP stores them in a
   dedicated Secrets Manager secret and registers the AgentCore provider.
3. Save the exact callback URL returned by AgentCore in the vendor's app
   settings. This URL is unique to the provider and cannot be known before
   registration. It is different from ADP's browser return URL.
4. Each user selects Connect and completes the provider's consent flow.

Some organizations restrict app creation or approval. Those owner/browser steps
must be completed with an authorized vendor account. Registering an app does
not verify its client credentials, grant a user's consent, or establish live
tool qualification. Jira's identity binding and provider-specific tool activation
have separate acceptance requirements; do not represent app registration as
completion of those requirements.

Registration is create-only and audited. It never rotates, deletes or overwrites
an existing provider or the existing GitHub App/login configuration. After an
interrupted registration, refresh status first. A partially stored secret can
be reused only with identical submitted credentials. A mismatch requires an
operator to reconcile it; secrets are not silently replaced. Secret input and
provider exceptions are omitted from API errors and audit receipts.

## Deployment ownership

Deploy the gateway's `identity` managed-policy update before using setup. The
service role receives scoped create/read access to the environment's three
provider names, its OAuth workload, and the dedicated external secret names:
`adp/<environment>/connections/oauth/<provider>`. Agents receive none of these
new registration permissions. Gateway configuration must supply a valid
`BG_OAUTH_WORKLOAD_NAME` and `BG_OAUTH_RETURN_URL` for this deployment.

The UI creates the workload and providers outside tools-platform Terraform.
Do not add the same resources to Terraform state without adoption. For an
installation using Terraform to manage OAuth apps, continue that ownership:
supply private `oauth_provider_secret_ids` and `oauth_return_url`, register the
returned callbacks at the vendors, and use the UI for user consent. Providers
can be configured independently. Do not manage the same provider in two states.

To adopt UI-created resources into tools-platform Terraform, first inventory
and privately back up the live provider/workload metadata. Use reviewed import
blocks for the existing `aws_bedrockagentcore_workload_identity.oauth_user[0]`
and `aws_bedrockagentcore_oauth2_credential_provider.user_connection["<provider>"]`
addresses, supplying the existing dedicated secret references. Review a saved
plan that preserves names, return URLs, client credentials and callbacks before
applying. Never recreate a provider to resolve an ownership conflict.
