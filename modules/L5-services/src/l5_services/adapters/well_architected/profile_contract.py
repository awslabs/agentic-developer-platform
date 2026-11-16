"""Provider representations of a basic Profile's resource aggregation scope."""


def is_source_only_aggregation(value):
    """Accept absent/null or an empty list; never coerce other falsey values.

    GetAgentProfile documents aggregationConfiguration as "Not present for basic
    profiles": https://docs.aws.amazon.com/wellarchitected/latest/APIReference/API_GetAgentProfile.html
    Native responses can encode that absence as null, which botocore omits.
    This classifies scope only; retain the raw observation in evidence hashes.
    """
    return value is None or (isinstance(value, list) and not value)
