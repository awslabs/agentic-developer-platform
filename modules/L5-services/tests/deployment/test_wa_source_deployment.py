"""The operator source workflow cannot alter unrelated resources or targets."""
import importlib.util
from pathlib import Path

import pytest

PATH = Path(__file__).resolve().parents[2] / 'scripts/deploy-well-architected-sources.py'
SPEC = importlib.util.spec_from_file_location('wa_source_deploy', PATH)
MODULE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MODULE)


def config():
    return {'schema_version': 1, 'environment': 'dev', 'account_id': '000000000000', 'region': 'us-east-1', 'state_bucket': 'selected-private-state',
            'role_arn': 'arn:aws:iam::000000000000:role/adp-dev-source-trusted-deployment',
            'selection': {'account_id': '000000000000', 'region': 'us-east-1', 'tenant_id': 'tenant', 'product_id': 'product',
                          'project_id': 'project', 'source_bucket': 'selected-private-archive', 'connection_role_name': 'Connection'}}


def test_exact_target_is_required():
    value = config()
    assert MODULE.validate(value) == value['selection']
    value['selection']['account_id'] = '000000000001'
    with pytest.raises(ValueError, match='exact Product'):
        MODULE.validate(value)


@pytest.mark.parametrize('address, actions', [('aws_iam_role.unrelated', ['create']), ('aws_iam_role.source_reader', ['delete', 'create'])])
def test_unrelated_or_destructive_plans_are_rejected(address, actions):
    with pytest.raises(ValueError):
        MODULE.review({'resource_changes': [{'address': address, 'change': {'actions': actions}}]})


def test_only_reviewed_fixed_resources_can_be_applied():
    rows = [{'address': address, 'change': {'actions': ['create']}} for address in sorted(MODULE.ADDRESSES)]
    assert len(MODULE.review({'resource_changes': rows})) == 3
