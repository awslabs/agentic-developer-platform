"""First-version initialization must never become secret rotation/recovery."""
import copy
import importlib.util
import json
from pathlib import Path

import pytest

SPEC = importlib.util.spec_from_file_location('worker_marker', Path(__file__).parents[1] / 'worker_marker.py')
marker = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(marker)
ACCOUNT, REGION, ENV = '123456789012', 'us-east-1', 'dev'
NAME = 'adp/dev/webhook-ingress/marker-signing-key'
ARN = f'arn:aws:secretsmanager:{REGION}:{ACCOUNT}:secret:{NAME}-AbCd12'
OWNER = {'lineage': 'original-owner', 'resources': [{
    'mode': 'managed', 'type': 'aws_secretsmanager_secret', 'name': 'marker_signing_key',
    'instances': [{'attributes': {'arn': ARN, 'name': NAME}}],
}]}


class Secrets:
    def __init__(self):
        self.versions = []
        self.values = {}
        self.puts = []
        self.lose_ack = False

    def describe_secret(self, **kwargs):
        assert kwargs == {'SecretId': ARN}
        return {'ARN': ARN, 'Name': NAME}

    def list_secret_version_ids(self, **kwargs):
        assert kwargs['IncludeDeprecated'] is True
        assert kwargs['SecretId'] == ARN
        return {'ARN': ARN, 'Name': NAME, 'Versions': self.versions}

    def get_secret_value(self, **kwargs):
        version = kwargs['VersionId']
        assert kwargs['VersionStage'] == 'AWSCURRENT'
        assert any(v['VersionId'] == version and 'AWSCURRENT' in v['VersionStages'] for v in self.versions)
        return {'ARN': ARN, 'Name': NAME, 'VersionId': version, 'SecretString': self.values[version]}

    def put_secret_value(self, **kwargs):
        self.puts.append(kwargs)
        version = kwargs['ClientRequestToken']
        assert not self.versions, 'Initializer tried to replace an existing version'
        self.versions = [{'VersionId': version, 'VersionStages': ['AWSCURRENT']}]
        self.values[version] = kwargs['SecretString']
        if self.lose_ack:
            raise TimeoutError('acknowledgment lost')
        return {'ARN': ARN, 'VersionId': version}


def run(client, directory, owner=OWNER):
    return marker.initialize(client, directory, owner, ACCOUNT, REGION, ENV)


def test_pristine_container_receives_one_private_first_version_and_retries_are_reads(tmp_path):
    client = Secrets()
    result = run(client, tmp_path / 'new')
    assert result['phase'] == 'verified'
    assert len(client.puts) == 1
    assert client.puts[0]['ClientRequestToken'] == result['version_id']
    assert run(client, tmp_path / 'new') == result
    assert len(client.puts) == 1
    assert not (tmp_path / 'new/marker-initialization.key').exists()
    journal = tmp_path / 'new/marker-initialization.json'
    assert journal.stat().st_mode & 0o077 == 0
    assert client.puts[0]['SecretString'] not in journal.read_text()


def test_lost_ack_is_reconciled_by_exact_version_without_replacement(tmp_path):
    client = Secrets()
    client.lose_ack = True
    with pytest.raises(TimeoutError):
        run(client, tmp_path)
    pending = json.loads((tmp_path / 'marker-initialization.json').read_text())
    assert pending['phase'] == 'pending'
    assert (tmp_path / 'marker-initialization.key').stat().st_mode & 0o077 == 0
    result = run(client, tmp_path)
    assert result['version_id'] == pending['operation_id']
    assert len(client.puts) == 1


def test_valid_existing_value_and_version_are_preserved_repeatedly(tmp_path):
    client = Secrets()
    client.versions = [{'VersionId': 'existing', 'VersionStages': ['AWSCURRENT']}]
    client.values['existing'] = 'synthetic-existing-key-' * 3
    assert run(client, tmp_path)['phase'] == 'reused'
    assert run(client, tmp_path)['phase'] == 'reused'
    assert run(client, tmp_path)['version_id'] == 'existing'
    assert client.puts == []


def test_missing_current_with_history_on_later_page_never_seeds(tmp_path):
    client = Secrets()
    calls = []

    def pages(**kwargs):
        calls.append(kwargs)
        if 'NextToken' not in kwargs:
            return {'ARN': ARN, 'Name': NAME, 'NextToken': 'older-page'}
        return {'ARN': ARN, 'Name': NAME, 'Versions': [{'VersionId': 'old', 'VersionStages': []}]}

    client.list_secret_version_ids = pages
    with pytest.raises(ValueError, match='historical'):
        run(client, tmp_path)
    assert len(calls) == 2 and calls[1]['NextToken'] == 'older-page'
    assert client.puts == []


@pytest.mark.parametrize('value', ['', 'short', 'PLACEHOLDER-' * 10, 'x' * 8193])
def test_invalid_existing_value_is_not_repaired(tmp_path, value):
    client = Secrets()
    client.versions = [{'VersionId': 'existing', 'VersionStages': ['AWSCURRENT']}]
    client.values['existing'] = value
    with pytest.raises(ValueError, match='cannot replace'):
        run(client, tmp_path)
    assert client.puts == []


@pytest.mark.parametrize('description', [
    {'ARN': ARN, 'Name': NAME, 'DeletedDate': 'synthetic-date'},
    {'ARN': ARN, 'Name': 'different-key'},
    {'ARN': ARN.replace(ACCOUNT, '999999999999'), 'Name': NAME},
])
def test_deletion_or_identity_mismatch_never_writes(tmp_path, description):
    client = Secrets()
    client.describe_secret = lambda **kwargs: description
    with pytest.raises(ValueError, match='identity'):
        run(client, tmp_path)
    assert client.puts == []


def test_inventory_denial_does_not_mean_empty(tmp_path):
    client = Secrets()

    def deny(**kwargs):
        raise PermissionError('synthetic read denial')

    client.list_secret_version_ids = deny
    with pytest.raises(PermissionError):
        run(client, tmp_path)
    assert client.puts == []


def test_state_owner_change_refuses_before_secret_write(tmp_path):
    client = Secrets()
    run(client, tmp_path)
    changed = copy.deepcopy(OWNER)
    changed['lineage'] = 'replacement-owner'
    with pytest.raises(ValueError, match='owner changed'):
        run(client, tmp_path, changed)
    assert len(client.puts) == 1


def test_pending_attempt_cannot_adopt_another_writers_version(tmp_path):
    client = Secrets()
    client.lose_ack = True
    with pytest.raises(TimeoutError):
        run(client, tmp_path)
    client.versions = [{'VersionId': 'other-writer', 'VersionStages': ['AWSCURRENT']}]
    client.values['other-writer'] = 'synthetic-other-writer-' * 3
    with pytest.raises(ValueError, match='changed during'):
        run(client, tmp_path)
    assert len(client.puts) == 1
