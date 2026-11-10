type Props = { method: 'service_account' | 'forge_app'; productId?: string };

export default function JiraSetupGuide({ method, productId }: Props) {
  return <section aria-label="Jira setup instructions" className="space-y-2 rounded border p-3 text-sm">
    <h5 className="font-semibold">{method === 'forge_app' ? 'Connect with the ADP app' : 'Prepare a shared service account'}</h5>
    {method === 'forge_app' ? <>
      <p>You need a Jira administrator to install the app and an ADP platform administrator to connect it here.</p>
      <ol className="list-decimal space-y-2 pl-5">
        <li>Name the connection{!productId && ', select the Products that may use it'}, then select <strong>Create connection code</strong>.</li>
        <li>Open the installation link shown here. In Jira, choose the intended site, review the permissions and install the ADP app.</li>
        <li>Open the app’s <strong>Configure</strong> page and paste the connection code. Keep this ADP page open; it checks for verification automatically.</li>
      </ol>
    </> : <>
      <p>An Atlassian organization administrator prepares the account and token. An ADP platform administrator completes this form. These can be different people.</p>
      <ol className="list-decimal space-y-2 pl-5">
        <li>Open <a href="https://admin.atlassian.com/" target="_blank" rel="noreferrer" className="underline">Atlassian Administration</a>, select your organization, then <strong>Directory → Service accounts</strong>. Create or choose an account and grant it Jira access to the Spaces and boards you intend to share. <a href="https://support.atlassian.com/user-management/docs/manage-your-service-accounts/" target="_blank" rel="noreferrer" className="underline">Service account guide</a></li>
        <li>Enable API token authentication for Rovo MCP in your organization. For the service account, select <strong>Create credentials → API token</strong>, choose an expiry, and include <code>read:jira:agent-interface</code> and <code>search:jira:agent-interface</code> for reading Jira context. Copy the token. <a href="https://developer.atlassian.com/cloud/rovo-mcp/guides/configuring-authentication-via-api-token/" target="_blank" rel="noreferrer" className="underline">MCP authentication and scopes</a> · <a href="https://support.atlassian.com/user-management/docs/manage-api-tokens-for-service-accounts/" target="_blank" rel="noreferrer" className="underline">Create the token</a></li>
        <li>Find the site’s Cloud ID: open <code className="break-all">https://your-site.atlassian.net/_edge/tenant_info</code> using your Jira site name, then copy the <code>cloudId</code> value. <a href="https://support.atlassian.com/jira/kb/retrieve-my-atlassian-sites-cloud-id/" target="_blank" rel="noreferrer" className="underline">Find your Cloud ID</a></li>
        <li>Enter the Cloud ID, service account token and matching expiry below{!productId && ', select the allowed Products'}, then select <strong>Verify and save</strong>. ADP checks the connection before making it available.</li>
      </ol>
      <p>This form uses a service account token, not a personal API token or an organization admin API key.</p>
    </>}
    <p>After verification, {productId ? 'choose a Jira Space and optional board below' : 'open a Product’s connected tools and choose a Jira Space and optional board'}. Product members and their agents use the shared connection without entering their own tokens.</p>
  </section>;
}
