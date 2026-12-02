"""Pure, explicit provider metadata rules; callers retain resource authority.

This source is vendored at build time into private consumer namespaces. No AWS
calls, ownership transfer, generic provider-prefix exemption or mutation lives
here. A classifier result alone never authorizes cleanup or adoption.
"""


class MetadataRefused(ValueError):
    """Known provider metadata lacks the exact required independent proof."""
