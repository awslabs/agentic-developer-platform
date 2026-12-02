"""Actionable input errors for ordinary Atlassian reads."""

SITE_READS = frozenset({
    "atlassian___search_jira", "atlassian___get_jira_issue",
    "atlassian___search_confluence", "atlassian___get_confluence_page",
})


def site_input_error(tool, arguments, decision):
    # Native requests retain their exact admitted provider exchange. This local
    # diagnostic is for ordinary reads, whose terminal errors can settle safely.
    if tool not in SITE_READS or decision.native_admission is not None:
        return None
    connection = decision.atlassian_connection
    site_id = connection.get("site_id") if isinstance(connection, dict) else None
    if not isinstance(site_id, str) or not site_id or arguments.get("cloudId") == site_id:
        return None
    message = (
        f'Invalid cloudId. Use the selected ADP site ID "{site_id}" instead of a site name or link. '
        "Make a corrected read call with that cloudId and the same other arguments. "
        "Jira was not contacted; signing in again is unnecessary."
    )
    return {"jsonrpc": "2.0", "id": decision.receipt_id, "result": {
        "isError": True,
        "content": [{"type": "text", "text": message}],
        "structuredContent": {"error": "invalid_site_identifier", "parameter": "cloudId",
                              "expected_site_id": site_id, "provider_called": False},
    }}
