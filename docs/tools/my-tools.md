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
