# My Tools

Open **My Tools** in the navigation, or go to `/settings/tools`, to see tool
access in your current workspace. Search by tool name or service, and filter by
status. **Credentials** also links to this page.

| Status | Meaning |
| --- | --- |
| Available | Your access settings permit the tool and its listing is current. Usage limits, provider permissions and service availability are checked when it runs. |
| Disabled by you | The tool is permitted, but your preferences have it switched off. |
| Connection needed | Connect or verify your account for the service using the setup link. |
| Restricted by organization | Your organization or team has not granted access. |
| Admin setup needed | An administrator must configure a usage limit. |
| Unavailable | The tool is undeployed, its discovery is unavailable, or ADP cannot currently verify access. |

Switches update your personal preferences. They cannot grant organization
permissions. **Use organization defaults** includes newly enabled tools while
keeping currently switched-off tools off. Organizations that require explicit
consent do not offer that option.

**Refresh access** checks the latest settings. If another session changed a
preference, the page reloads it for review without automatically repeating the
write. Tool details show the technical name when needed for troubleshooting.

This page uses the existing owner access and consent APIs; it does not execute
tools or modify organization entitlements when opened.

## Tool activity

Open the **Activity** tab to inspect recorded calls, or choose **View activity**
on a tool card. Filter by tool, agent run ID, outcome and date range. The initial
view covers seven calendar days. Dates filter UTC days; displayed timestamps use
your browser's local time zone. **Load more activity** continues through older
records, including when a filtered page has no matches.

The **Source** column identifies the verified caller when ADP checked access:

| Source | Meaning |
| --- | --- |
| User client | A signed-in client, such as the ADP CLI or its MCP connection. It can run on a laptop, a developer box, or another machine. |
| Dev Box | A call using a verified ADP Dev Box session identity. |
| ADP agent | An ADP agent run acting for its owner, including chat agents. |
| Not recorded | The record predates source logging or the writer did not record a supported source. |

Source describes the authenticated caller type, not physical location. ADP does
not infer a device from an IP address, a client-supplied label, or a run ID.
Allowed and refused calls use the same attribution. Outcome recovery preserves
the original source; older records are not backfilled with guesses.
Calls from earlier on the day source logging was enabled can also show
**Not recorded**. This means the caller type was not saved for that call.
An operator can recover a source from verified retained execution metadata;
records without sufficient evidence remain **Not recorded**.

| Outcome | Meaning |
| --- | --- |
| Result not recorded | Access was permitted, but ADP did not record the result. This does not establish whether the tool is still running, succeeded or failed. |
| Succeeded | The tool reported successful completion. |
| Failed | The tool reported a failure. |
| Outcome unknown | Completion could not be confirmed; the operation may have run. |
| Not permitted | Authorization was refused or unavailable. Expand the row for the reason. |

**Result not recorded** is the display label for the API's `authorized` value.
It is a missing result, not a completion status. Recovering an original retained
receipt can fill in its result without submitting the tool call again.

Costs are labeled **Estimated** or **Settled**. Missing cost is **Not reported**,
not zero. **Inspect** shows safe reasons and request, receipt, execution and task
references. Agent run links open the existing Activity detail view. Tool inputs,
outputs, credentials and raw provider errors are excluded from this view.

Users see calls attributed to them in the selected organization. Users with
`activity:read_all` can select **Organization activity** for that organization.
The server enforces both boundaries; query parameters cannot select another
user or organization. History failures show an error rather than an empty log.

The implementation reuses the Activity table and its user/tenant indexes through
`GET /me/tool-calls` and `GET /admin/tool-calls`. Authenticated tool-authorization
refusals are recorded prospectively; older refusals and requests rejected before
ADP verifies ownership are not backfilled. Execution outcomes are shown only when
reported by the tool path. Calls made outside ADP are not part of this history.

Existing installations also need the bootstrap facade policy to allow the exact
`POST /internal/v1/tools/outcome` endpoint. The bootstrap state owner applies that
Terraform change; a gateway or frontend code deployment does not update it.
Verify a fresh successful tool call appears as **Succeeded** after rollout.
