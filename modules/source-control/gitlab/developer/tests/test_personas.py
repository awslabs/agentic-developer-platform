import importlib.util
from pathlib import Path

import pytest

spec = importlib.util.spec_from_file_location('gitlab_personas', Path(__file__).parents[1] / 'personas.py')
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)


def test_personas_change_preserves_other_roots_and_refuses_wrong_product():
    config = dict(instance='https://adp.test/gitlab', gitlab_project_id=5, tenant_id='tenant', product_id='product',
                  adp_project_id='project', repository='group/repo', producer_role='role')
    row = dict(source='gitlab', instance=config['instance'], project_id=5, tenant_id='tenant', product_id='product',
               adp_project_id='project', repo='group/repo', producer_role='role', agent_user_id=12,
               credential_secret_arn='existing', personas=['agent-codex-developer'])
    current = [{'source': 'chat'}, row, {**row, 'project_id': 6}]
    desired = module.desired_bindings(current, config, ['agent-codex-reviewer', 'agent-codex-developer'])
    assert desired[0] == current[0] and desired[2] == current[2]
    assert desired[1] == row | {'personas': ['agent-codex-developer', 'agent-codex-reviewer']}
    assert current[1] == row
    for invalid in [[], ['unknown'], ['agent-codex-reviewer'] * 2]:
        with pytest.raises(ValueError):
            module.desired_bindings(current, config, invalid)
    with pytest.raises(ValueError):
        module.desired_bindings(current, config | {'product_id': 'foreign'}, ['agent-codex-reviewer'])
