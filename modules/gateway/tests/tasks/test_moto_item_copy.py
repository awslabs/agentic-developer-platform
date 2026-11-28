"""The large-inventory test's copy optimization retains Moto's semantics."""

from copy import deepcopy

import pytest
from botocore.exceptions import ClientError
from moto.dynamodb.exceptions import ItemSizeTooLarge
from moto.dynamodb.models.dynamo_type import DynamoType, LimitedSizeDict

from . import test_store as store_fixtures
from .moto_item_copy import copy_item_attributes

client = store_fixtures.client
TABLE = store_fixtures.TABLE


@pytest.mark.parametrize("optimized", [False, True])
def test_item_copy_preserves_nested_isolation_and_shared_values(monkeypatch, optimized):
    if optimized:
        monkeypatch.setattr(LimitedSizeDict, "__deepcopy__", copy_item_attributes, raising=False)
    nested = DynamoType({"L": [{"M": {"value": {"S": "original"}}}]})
    item = LimitedSizeDict()
    item["first"] = nested
    item["second"] = nested
    copied = deepcopy(item)
    assert type(copied) is LimitedSizeDict
    assert copied == item and copied is not item
    assert copied["first"] is copied["second"] and copied["first"] is not nested
    copied["first"].value[0].value["value"].value = "changed"
    assert nested.value[0].value["value"].value == "original"


@pytest.mark.parametrize("optimized", [False, True])
@pytest.mark.parametrize("size", [404998, 404999, 405000])
def test_item_copy_keeps_size_boundary_and_subsequent_write_checks(monkeypatch, optimized, size):
    if optimized:
        monkeypatch.setattr(LimitedSizeDict, "__deepcopy__", copy_item_attributes, raising=False)
    # dict.update can bypass __setitem__; copying must still reject oversize.
    item = LimitedSizeDict({"k": DynamoType({"S": "x" * size})})
    if size == 405000:
        with pytest.raises(ItemSizeTooLarge):
            deepcopy(item)
    else:
        copied = deepcopy(item)
        assert copied == item
        with pytest.raises(ItemSizeTooLarge):
            copied["overflow"] = DynamoType({"S": "xx"})


@pytest.mark.parametrize("optimized", [False, True])
def test_failed_transaction_restores_nested_item_and_earlier_update(client, monkeypatch, optimized):
    if optimized:
        monkeypatch.setattr(LimitedSizeDict, "__deepcopy__", copy_item_attributes, raising=False)
    key = {"event_id": {"S": "copy-check"}, "arrived_at": {"S": "META"}}
    original = key | {"payload": {"M": {"value": {"S": "original"}}}}
    client.put_item(TableName=TABLE, Item=original)
    with pytest.raises(ClientError, match="TransactionCanceledException"):
        client.transact_write_items(
            TransactItems=[
                {
                    "Update": {
                        "TableName": TABLE,
                        "Key": key,
                        "UpdateExpression": "SET payload.#v = :next",
                        "ExpressionAttributeNames": {"#v": "value"},
                        "ExpressionAttributeValues": {":next": {"S": "changed"}},
                    }
                },
                {
                    "ConditionCheck": {
                        "TableName": TABLE,
                        "Key": key | {"event_id": {"S": "absent"}},
                        "ConditionExpression": "attribute_exists(event_id)",
                    }
                },
            ]
        )
    assert client.get_item(TableName=TABLE, Key=key, ConsistentRead=True)["Item"] == original
