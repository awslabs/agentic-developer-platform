import hashlib
import subprocess
import sys
from pathlib import Path

import pytest
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from lib import operations_repair as repair
from lib.codex_workspace import WorkspaceError


def test_repeated_edits_publish_only_new_changes_and_use_gateway_merge(tmp_path, monkeypatch):
    def git(*args):
        return subprocess.check_output(['git', '-C', str(tmp_path), *args], text=True).strip()
    git('init', '-b', 'agent/issue-12')
    git('config', 'user.name', 'Test')
    git('config', 'user.email', 'test@example.invalid')
    (tmp_path/'app.py').write_text('broken\n')
    git('add', '.')
    git('commit', '-m', 'base')
    monkeypatch.setenv('ADP_ENGINE_OPERATIONS_STORY', 'true')
    monkeypatch.setenv('AGENT_TYPE', 'agent-codex-operations')
    monkeypatch.setenv('WORK_DIR', str(tmp_path))
    state = {'repository': 'example/service', 'default_branch_head': 'a'*40, 'branch_head': None}
    calls = []
    def request(body):
        calls.append(body)
        if body['operation'] == 'read_repository': return {'repository': state}
        if body['operation'] == 'validate_repair_edit':
            assert body['repository'] == state['repository']
            change = body['changes'][0]
            assert change['path'] in {'app.py', 'link'}
            import base64
            return {'path': change['path'], 'sha256': hashlib.sha256(base64.b64decode(change['content_base64'])).hexdigest()}
        if body['operation'] == 'publish_commit':
            assert body['expected_head'] == state['branch_head']
            state['branch_head'] = str(len(calls) % 10)*40
            return {'commit_sha': state['branch_head']}
        if body['operation'] == 'upsert_pull_request': return {'pull_request': {'number': 12}}
        if body['operation'] == 'merge_pull_request': return {'merge': {'merged': True, 'sha': 'b'*40}}
        raise AssertionError(body)
    monkeypatch.setattr(repair.github, '_request', request)
    for cycle in range(3):
        current = repair.invoke('repair_read', {'path': 'app.py'})
        text = f'fixed={cycle}\n'
        repair.invoke('repair_write', {'path': 'app.py', 'content': text, 'expected_sha256': current['sha256']})
        assert repair.invoke('repair_publish', {'title': 'fix deployment', 'body': 'Test in CI'})['pull_request']['number'] == 12
        assert repair.invoke('repair_merge', {'pull_number': 12, 'expected_head': state['branch_head']})['merge']['merged']
    assert len([c for c in calls if c['operation']=='publish_commit']) == 3
    assert len([c for c in calls if c['operation']=='validate_repair_edit']) == 3
    repair.invoke('repair_publish', {'title': 'fix deployment', 'body': 'Retry after response loss'})
    assert len([c for c in calls if c['operation']=='publish_commit']) == 3
    with pytest.raises(WorkspaceError):
        repair.invoke('repair_write', {'path': 'app.py', 'content': 'stale', 'expected_sha256': hashlib.sha256(b'broken\n').hexdigest()})
    with pytest.raises(WorkspaceError):
        repair.invoke('repair_read', {'path': '../credential'})
    (tmp_path/'link').symlink_to(tmp_path.parent/'outside')
    with pytest.raises(OSError):
        repair.invoke('repair_write', {'path': 'link', 'content': 'escape', 'expected_sha256': 'a'*64})


def test_gateway_refusal_prevents_local_edit(tmp_path, monkeypatch):
    (tmp_path / 'app.py').write_text('original')
    monkeypatch.setenv('ADP_ENGINE_OPERATIONS_STORY', 'true')
    monkeypatch.setenv('AGENT_TYPE', 'operations')
    monkeypatch.setenv('WORK_DIR', str(tmp_path))
    monkeypatch.setattr(repair.github, 'read_repository', lambda: {'repository': {'repository': 'example/service', 'default_branch_head': 'a'*40}})
    def refuse(_body):
        raise repair.github.MediatedRefused('repair path outside accepted scope')
    monkeypatch.setattr(repair.github, '_request', refuse)
    with pytest.raises(repair.github.MediatedRefused):
        repair.invoke('repair_write', {'path': 'app.py', 'content': 'changed', 'expected_sha256': hashlib.sha256(b'original').hexdigest()})
    assert (tmp_path / 'app.py').read_text() == 'original'


def test_repair_tasks_are_brokered_without_local_progress_files(tmp_path, monkeypatch):
    monkeypatch.setenv('ADP_ENGINE_OPERATIONS_STORY', 'true')
    monkeypatch.setenv('AGENT_TYPE', 'operations')
    monkeypatch.setenv('WORK_DIR', str(tmp_path))
    monkeypatch.setattr(repair.github, 'read_repository', lambda: {'repository': {'repository': 'example/service', 'default_branch_head': 'a'*40}})
    requests = []
    monkeypatch.setattr(repair.github, '_request', lambda payload: requests.append(payload) or {'operations_tasks': {'cycles': []}})
    assert repair.invoke('repair_tasks', {})['operations_tasks']['cycles'] == []
    repair.invoke('repair_progress', {'stage': 'diagnose', 'state': 'done', 'diagnosis_code': 'runtime_failed'})
    assert requests == [
        {'operation': 'read_repair_tasks'},
        {'operation': 'record_repair_task', 'task_stage': 'diagnose', 'task_state': 'done', 'task_cycle': 1, 'diagnosis_code': 'runtime_failed'},
    ]
    assert list(tmp_path.iterdir()) == []
