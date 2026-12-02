"""Preserve the SDK's basic Profile representation without widening discovery."""

import json

import pytest
from botocore.parsers import create_parser
from botocore.session import Session

from l5_services.adapters.well_architected.profile_contract import is_source_only_aggregation


@pytest.mark.parametrize("aggregation", ["omitted", None, []])
def test_sdk_basic_profile_omits_wire_null_but_preserves_empty_list(aggregation):
    model = Session().get_service_model("wellarchitected")
    body = {"arn": "arn:aws:wellarchitected:us-east-1:000000000000:agent-profile/basic-example"}
    if aggregation != "omitted":
        body["aggregationConfiguration"] = aggregation
    parsed = create_parser(model.metadata["protocol"]).parse(
        {"status_code": 200, "headers": {}, "body": json.dumps(body).encode()},
        model.operation_model("GetAgentProfile").output_shape,
    )
    assert parsed["arn"] == body["arn"]
    assert ("aggregationConfiguration" in parsed) is isinstance(aggregation, list)
    assert is_source_only_aggregation(parsed.get("aggregationConfiguration"))
    assert parsed.get("aggregationConfiguration") == ([] if isinstance(aggregation, list) else None)
