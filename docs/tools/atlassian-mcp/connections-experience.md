# Atlassian connection setup

Settings → Connections shows personal Atlassian access by default. Platform
administrators also have a **Shared product access** tab. Switching tabs does
not start OAuth, provision an identity, change product access, or discard an
in-progress shared setup form.

| View | Who uses it | What it connects | Next action |
| --- | --- | --- | --- |
| My account | The signed-in user | Their Atlassian account, for agents acting on their behalf | Connect, finish pending verification, select a named site, or approve Jira changes |
| Shared product access | Platform administrator | An organization-managed Jira identity for selected products | Set up a shared connection and choose its allowed products |
| Product profile | Product member or administrator, according to existing permissions | The product's Jira space and board using eligible shared access | Select the Jira source; administrators can complete shared setup inline |

Personal connection maintenance is under **Manage connection**. Legacy Jira
migration controls are under **Previous Jira connection**. Neither is the
primary action for an already connected account that needs Jira write consent.

## Site names and permissions

The adapter retains bounded site names and HTTPS site origins returned during
Atlassian observation. They are presentation data, never request destinations,
credential audiences or permission evidence. Site IDs and observed scopes still
bind selection and execution. Unsafe URLs, account-profile details and avatars
are not retained. Conflicting display labels are omitted without invalidating
matching site/permission observations.

The owner status response keeps `sites` as IDs for existing clients and adds
`site_details`. The UI displays the name and address, sends the ID internally,
and does not present an ID as a site name. A single connected site is displayed
as a summary; multiple named sites remain selectable. Sites lacking labels are
not offered as indistinguishable choices.

`jira_write_consent` describes the observed grant for the selected site. It does
not assert runtime activation, tool-policy permission or successful execution.
After consent is saved, the UI stops offering the same consent request. Pending
verification still uses the existing resume operation.

## Rollout and existing connections

Deploy the compatible gateway observation reader before the updated adapter.
The frontend tolerates older status responses and saved grants with no display
metadata. Their existing connection remains usable, with a neutral site label.
**Refresh status** retrieves display names through the saved verified grant;
it does not start consent again. The revision-guarded `/refresh` endpoint signs
an observation of the existing completed consent, and the adapter rechecks
current owner authority before contacting Atlassian. No OAuth tokens are
returned to the browser. New labels are stored separately from the original
consent evidence; scopes, selected site, connection revision and tool policy
remain unchanged. A failed refresh preserves the previous labels. Deploy the
additive `199_oauth_display_metadata` migration before the gateway update.

Publish the adapter through the existing protected release and coordinated
handoff in [the adapter release guide](../../../modules/tools/adapters/README.md).
An ordinary frontend deployment does not update that adapter or activate Jira
writes. Keep metadata publication and write activation distinct from provider
consent and from live issue-creation verification.
