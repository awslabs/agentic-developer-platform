"""An unadmitted check is correctable, never executable or acceptance evidence."""
import shutil
import subprocess
import sys
import uuid
from pathlib import Path
from unittest.mock import Mock

import pytest

from lib.codex_validation_tool import TaskValidationTool
from lib.task_codex_tools import execute_codex_tool
from lib.task_run_client import TaskRunClientError
from tests.test_task_board_milestones import Client

ROOT = Path(__file__).resolve().parents[4]
sys.path.insert(0, str(ROOT / 'libs/python/adp-common/src'))


def setup(tmp_path):
    client = Client(board=False)
    binding = {'schema_version': '1.0', 'attempt': client.attempt, 'repository_path': str(tmp_path),
               'checks': [{'name': 'behavior', 'image': 'sha256:' + 'a' * 64, 'argv': ['true'], 'max_output_bytes': 1024}]}
    executor = Mock()
    executor.run_repository.return_value = {'status': 'passed'}
    handler = TaskValidationTool(client, binding, executor=executor)
    return client, handler, executor


def call(client, handler, *, check='unknown', frame=None):
    frame = frame or {'protocol_version': 1, 'type': 'tool.request', 'request_id': str(uuid.uuid4()),
                     'tool': 'validation.run', 'payload': {'check': check, 'commit': 'b' * 40},
                     'model_call': {'turn_id': str(uuid.uuid4()), 'call_id': str(uuid.uuid4())}}
    body = {'schema_version': '1.0', 'attempt': client.attempt, 'operation_id': frame['request_id'],
            'operation': 'run', 'payload': frame['payload']}
    def invoke():
        result = handler.invoke(body)
        return {'protocol_version': 1, 'type': 'tool.result', 'task_id': result['task_id'],
                'request_id': result['operation_id'], 'tool': 'validation.run',
                **{key: result[key] for key in ('operation_status', 'result', 'artifact')}}
    return frame, execute_codex_tool(client, task_id=client.attempt['run']['task_id'], attempt=client.attempt,
                                   frame=frame, invoke=invoke)


def test_wrong_check_is_confirmed_then_same_agent_can_run_enrolled_check(tmp_path):
    client, handler, executor = setup(tmp_path)
    frame, rejected = call(client, handler)
    assert rejected['operation_status'] == 'confirmed' and rejected['is_error'] is True
    assert rejected['result']['allowed_checks'] == ['behavior']
    assert rejected['result']['operation_started'] is False
    assert client.artifacts[rejected['artifact']['artifact_id']] == rejected['result']
    executor.run_repository.assert_not_called()
    assert call(client, handler, frame=frame)[1] == rejected
    _, corrected = call(client, handler, check='behavior')
    assert corrected['operation_status'] == 'confirmed' and corrected['is_error'] is False
    executor.run_repository.assert_called_once()


@pytest.mark.parametrize('fault', ['revoked', 'binding', 'upload', 'changed_response', 'settlement', 'cancelled'])
def test_unknown_authority_or_outcome_cannot_become_a_correction(tmp_path, fault):
    client, handler, executor = setup(tmp_path)
    if fault == 'revoked':
        client.tool_authorize = Mock(side_effect=TaskRunClientError('revoked'))
    elif fault == 'binding':
        handler.binding['repository_binding'] = {'alias': 'changed'}
    elif fault == 'upload':
        client.artifact = Mock(side_effect=TaskRunClientError('upload failed'))
    elif fault == 'changed_response':
        original = handler.invoke
        def changed(body):
            value = original(body)
            value['result']['request_digest'] = '0' * 64
            return value
        handler.invoke = changed
    elif fault == 'settlement':
        original = client.tool_operation
        def lost(body):
            result = original(body)
            if body['action'] == 'settle':
                raise TaskRunClientError('lost acknowledgement')
            return result
        client.tool_operation = lost
    else:
        handler.cancelled.set()
    assert call(client, handler)[1]['operation_status'] == 'unknown'
    executor.run_repository.assert_not_called()


def test_worker_ships_contract_without_development_pythonpath(tmp_path):
    package = tmp_path / 'adp_platform_common'
    package.mkdir()
    dockerfile = (ROOT / 'modules/agent-factory/agent-worker-image/Dockerfile').read_text()
    for name in ['__init__.py', 'task_validation.py']:
        relative = 'libs/python/adp-common/src/adp_platform_common/' + name
        assert relative in dockerfile
        shutil.copyfile(ROOT / relative, package / name)
    subprocess.run([sys.executable, '-I', '-c',
                    "import sys; sys.path.insert(0, sys.argv[1]); from adp_platform_common.task_validation import check_names; assert check_names(['behavior']) == ['behavior']",
                    str(tmp_path)], check=True, cwd=tmp_path)
