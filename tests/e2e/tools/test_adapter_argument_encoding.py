"""The façade and adapter must bind the same unmodified Unicode arguments."""

import pytest

from tool_adapters.atlassian_observe import canonical as schema_canonical
from tool_adapters.atlassian_observe import canonical_arguments
from tools_facade.encoding import canonical as facade_canonical


@pytest.mark.parametrize("arguments", [
    {"cloudId": "site", "description": "hook → coach"},
    {"text": "Café 中文 😀", "fields": {"résumé": ["naïve", "e\u0301"]}},
    {"jql": 'summary ~ "日本語"', "maxResults": 10},
])
def test_adapter_preserves_facade_unicode_argument_contract(arguments):
    assert canonical_arguments(arguments) == facade_canonical(arguments)


def test_argument_encoding_does_not_change_existing_unicode_schema_pins():
    schema = {"description": "hook → coach"}
    assert schema_canonical(schema) == b'{"description":"hook \\u2192 coach"}'
    assert canonical_arguments(schema) == '{"description":"hook → coach"}'.encode("utf-8")


@pytest.mark.parametrize("value", [float("nan"), float("inf"), -float("inf")])
def test_non_json_argument_numbers_remain_rejected(value):
    with pytest.raises(ValueError):
        canonical_arguments({"value": value})
