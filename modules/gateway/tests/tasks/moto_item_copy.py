"""Copy Moto item attributes without repeatedly measuring the same inventory."""

from copy import deepcopy

from moto.dynamodb.exceptions import ItemSizeTooLarge
from moto.dynamodb.models.dynamo_type import DynamoType, LimitedSizeDict
from moto.dynamodb.models.utilities import bytesize


def copy_item_attributes(attributes, memo):
    """Keep Moto's size limit and deep-copy isolation; validate the copy once.

    Moto 5.0.27 inherits dict's deepcopy, which inserts every attribute through
    LimitedSizeDict.__setitem__. Each insertion measures every preceding value
    again, including a large artifact inventory. All sizes are nonnegative, so
    checking their total preserves those checks without repeated traversal.
    Ordinary item writes still use Moto's original __setitem__.
    """
    result = LimitedSizeDict()
    memo[id(attributes)] = result
    size = sum(value.size() if type(value) is DynamoType else bytesize(str(value)) for value in [*attributes.keys(), *attributes.values()])
    if size > 405000:
        raise ItemSizeTooLarge
    for key, value in attributes.items():
        dict.__setitem__(result, deepcopy(key, memo), deepcopy(value, memo))
    return result
