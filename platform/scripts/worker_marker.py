#!/usr/bin/env python3
"""Initialize only the first version of the Terraform-owned worker marker key.

The private journal and payload survive an uncertain Put response, so a resume
uses the same Secrets Manager idempotency token and never rotates an existing key.
"""
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import uuid


def require(condition, message):
    if not condition:
        raise ValueError(message)


def private_write(path, value):
    path = Path(path)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    temporary = path.with_name(path.name + '.tmp')
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
    os.fchmod(fd, 0o600)
    with os.fdopen(fd, 'w') as stream:
        stream.write(value)
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(temporary, path)
    parent_fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(parent_fd)
    finally:
        os.close(parent_fd)


def valid_key(value):
    return (isinstance(value, str) and 32 <= len(value) <= 8192
            and not value.strip().upper().startswith('PLACEHOLDER'))


def initialize(client, directory, snapshot, account, region, environment):
    """Return non-secret version evidence, never create/rotate/recover a container."""
    name = f'adp/{environment}/webhook-ingress/marker-signing-key'
    instances = [i['attributes'] for r in snapshot.get('resources', [])
                 if r.get('mode') == 'managed' and r.get('type') == 'aws_secretsmanager_secret'
                 and r.get('name') == 'marker_signing_key' and not r.get('module')
                 for i in r.get('instances', []) if not i.get('deposed')]
    require(len(instances) == 1 and snapshot.get('lineage'), 'Marker key has no unique canonical Terraform owner')
    arn = instances[0].get('arn')
    require(instances[0].get('name') == name and re.fullmatch(
        rf'arn:aws:secretsmanager:{re.escape(region)}:{account}:secret:{re.escape(name)}-[A-Za-z0-9]{{6}}', arn or ''),
        'Marker key state belongs to another target')
    directory = Path(directory)
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    journal_path, payload_path = directory / 'marker-initialization.json', directory / 'marker-initialization.key'
    binding = {'secret_arn': arn, 'state_lineage': snapshot['lineage']}
    journal = json.loads(journal_path.read_text()) if journal_path.exists() else None
    require(not journal or all(journal.get(k) == v for k, v in binding.items()), 'Marker initialization owner changed')
    description = client.describe_secret(SecretId=arn)
    require(description.get('ARN') == arn and description.get('Name') == name and not description.get('DeletedDate'),
            'Marker key identity is invalid or scheduled for deletion')
    versions, token, seen = [], None, set()
    while True:
        page = client.list_secret_version_ids(SecretId=arn, IncludeDeprecated=True,
                                              **({'NextToken': token} if token else {}))
        require(page.get('ARN') == arn and page.get('Name') == name, 'Marker version inventory identity mismatch')
        rows = page.get('Versions', [])
        require(isinstance(rows, list) and all(isinstance(v, dict) and v.get('VersionId') for v in rows),
                'Marker version inventory is malformed')
        versions.extend(rows)
        token = page.get('NextToken')
        if not token:
            break
        require(isinstance(token, str) and token not in seen, 'Marker version inventory pagination is invalid')
        seen.add(token)
    current = [v for v in versions if 'AWSCURRENT' in v.get('VersionStages', [])]
    require(len(current) <= 1, 'Marker key has ambiguous current versions')
    if current:
        version = current[0]['VersionId']
        result = client.get_secret_value(SecretId=arn, VersionId=version, VersionStage='AWSCURRENT')
        require(result.get('ARN') == arn and result.get('Name') == name and result.get('VersionId') == version
                and valid_key(result.get('SecretString')), 'Existing marker key is invalid; automatic initialization cannot replace it')
        if journal and journal.get('phase') != 'reused':
            require(version == journal.get('operation_id') and hashlib.sha256(result['SecretString'].encode()).hexdigest()
                    == journal.get('payload_sha256'), 'Marker key changed during first-version initialization')
        receipt = {**binding, 'version_id': version, 'phase': 'verified' if journal and 'operation_id' in journal else 'reused'}
        if journal and 'operation_id' in journal:
            receipt.update({k: journal[k] for k in ('operation_id', 'payload_sha256')})
        private_write(journal_path, json.dumps(receipt))
        payload_path.unlink(missing_ok=True)
        return receipt
    require(not versions, 'Marker key has historical versions but no AWSCURRENT; recovery is not installation')
    require(not journal or journal.get('phase') == 'pending', 'Previously verified marker key lost its current version')
    if not journal:
        # Persist payload first, then bind it to a stable operation before Put.
        # A crash before the journal cannot have sent a request; an existing
        # unjournaled payload is therefore safe to reuse without rotation.
        if not payload_path.exists():
            fd = os.open(payload_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
            with os.fdopen(fd, 'w') as stream:
                stream.write(secrets.token_urlsafe(64))
                stream.flush()
                os.fsync(stream.fileno())
        payload = payload_path.read_text()
        require(valid_key(payload), 'Private marker initialization payload is invalid')
        journal = {**binding, 'phase': 'pending', 'operation_id': str(uuid.uuid4()),
                   'payload_sha256': hashlib.sha256(payload.encode()).hexdigest()}
        private_write(journal_path, json.dumps(journal))
    require(payload_path.is_file() and not payload_path.is_symlink() and payload_path.stat().st_mode & 0o077 == 0,
            'Private marker initialization recovery payload is unavailable or not private')
    payload = payload_path.read_text()
    require(hashlib.sha256(payload.encode()).hexdigest() == journal['payload_sha256'], 'Marker initialization payload changed')
    result = client.put_secret_value(SecretId=arn, ClientRequestToken=journal['operation_id'],
                                     SecretString=payload, VersionStages=['AWSCURRENT'])
    require(result.get('ARN') == arn and result.get('VersionId') == journal['operation_id'],
            'Marker initialization acknowledgment did not match its operation')
    version = client.get_secret_value(SecretId=arn, VersionId=journal['operation_id'], VersionStage='AWSCURRENT')
    require(version.get('ARN') == arn and version.get('Name') == name and version.get('VersionId') == journal['operation_id']
            and version.get('SecretString') == payload, 'Marker first-version readback failed')
    receipt = dict(journal, phase='verified', version_id=journal['operation_id'])
    private_write(journal_path, json.dumps(receipt))
    payload_path.unlink(missing_ok=True)
    return receipt
