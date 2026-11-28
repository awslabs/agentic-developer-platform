"""Admit factual CI runs from an already validated, sealed pipeline export."""

import json
import re

from insights.pipelines.publisher import _checked_bytes, _digest
from upload_sessions import ObjectDeclaration, SessionDeclaration, UploadSessions


def pipeline_records(pages, scope):
    records = []
    for page in pages:
        for item in page['page']['items']:
            observation = item.get('observation')
            if not observation:
                continue
            key = observation['source_native_key']
            if key['Kind'] != 'cicd_pipelines' or key['Tool'] not in ('github', 'gitlab'):
                continue
            raw = json.loads(_checked_bytes(observation, 'native_bytes'))
            normalized = json.loads(_checked_bytes(observation, 'normalized_bytes'))
            native_id = str(raw.get('id', key['NativeID']))
            run_id = native_id
            if key['Tool'] == 'github':
                run_id += ':' + str(raw.get('run_attempt', 1))
            title = normalized.get('Name')
            if not title or title.startswith(('gitlab:', 'github:')):
                title = f'Pipeline #{native_id}'
            sha = raw.get('sha') if key['Tool'] == 'gitlab' else raw.get('head_sha')
            if not isinstance(sha, str) or not re.fullmatch(r'[0-9a-f]{40}|[0-9a-f]{64}', sha):
                sha = None
            if raw.get('project_id') is not None and str(raw['project_id']) != key['Scope']:
                raise ValueError('pipeline repository differs from sealed source')
            observed = scope['window']['end']
            event_time = raw.get('updated_at') or raw.get('finished_at') or raw.get('created_at') or observed
            outcome = raw.get('conclusion') or raw.get('status') or normalized.get('OriginalStatus')
            records.append({
                'tenant_id': scope['tenant_id'], 'project_id': scope['project_id'],
                'source_connection_id': key['ConnectionID'], 'source_system': key['Tool'],
                'source_scope': key['Scope'], 'record_type': 'pipeline_run',
                'record_id': f"{key['Tool']}:{key['Scope']}:pipeline:{run_id}",
                'record_revision': observation['source_revision'], 'mapping_version': 'pipeline-trace/2',
                'native_id': native_id,
                'native_sha256': observation['native_sha256'], 'source_snapshot': observation['source_snapshot'],
                'source_policy_version': observation['source_policy_version'], 'binding': observation['binding'],
                'event_time': event_time, 'ingested_at': observed,
                'created_at': raw.get('created_at'), 'updated_at': raw.get('updated_at'),
                'source_commit': sha, 'outcome': outcome,
                'title': title,
                'url': raw.get('web_url') or raw.get('html_url'),
                'gaps': [] if sha else ['commit_identity_unavailable'],
            })
    # Collector-local connection IDs can change between jobs. Keep one copy of
    # each provider revision while retaining the selected sealed provenance.
    unique = {}
    for record in records:
        identity = tuple(record[field] for field in (
            'source_connection_id', 'record_id', 'record_revision', 'native_sha256'))
        unique.setdefault(identity, record)
    return list(unique.values())


def admit_pipelines(pages, scope, *, sink, token, authorized, enabled):
    records = pipeline_records(pages, scope)
    if not records:
        return
    if not authorized():
        raise PermissionError('publication authority changed')

    class Authority:
        def grant(self, credential, actor, tenant, project, product, source):
            return (authorized() and (tenant, project, product) ==
                    (scope['tenant_id'], scope['project_id'], scope['product_id']) and
                    source in {json.loads(key)['ConnectionID'] for key in scope['source_keys']})

    admission = UploadSessions(Authority(), sink, enabled=enabled)
    actor = {'org_id': scope['tenant_id'], 'user_id': scope['consumer']}
    # Keep repeated revisions in separate admissions; catalog identities stay unique.
    for source in sorted({record['source_connection_id'] for record in records}):
        # Each round contains at most one revision per run. Preserve each
        # run's revision order without starting a new upload for every run.
        rounds, occurrences = [], {}
        for record in records:
            if record['source_connection_id'] != source:
                continue
            position = occurrences.get(record['record_id'], 0)
            occurrences[record['record_id']] = position + 1
            if position == len(rounds):
                rounds.append([])
            rounds[position].append(record)
        batches = [group[start:start + 1000] for group in rounds for start in range(0, len(group), 1000)]
        for selected in batches:
            data = b''.join(json.dumps(record, sort_keys=True, separators=(',', ':')).encode() + b'\n' for record in selected)
            revision = scope['receipt']['content_digest']
            declaration = SessionDeclaration(
                product_id=scope['product_id'], source_connection_id=source, source_revision=revision,
                policy_revision=_digest(json.dumps(sorted({record['source_policy_version'] for record in selected})).encode()),
                idempotency_key=_digest(json.dumps(['pipeline-trace/2', source, revision, _digest(data)]).encode()),
                objects=[ObjectDeclaration(name='pipelines.jsonl', sha256=_digest(data), size=len(data),
                    record_count=len(selected), media_type='application/x-ndjson', schema_version='admission-v2')])
            session = admission.create(token, actor, scope['project_id'], declaration)
            if sink.upload_manifest(scope['tenant_id'], scope['project_id'], session['session_id']) is None:
                admission.upload(token, actor, scope['project_id'], session['session_id'], 0, data)
            admission.finalize(token, actor, scope['project_id'], session['session_id'])
            receipt = admission.admission(token, actor, scope['project_id'], session['session_id'])
            if receipt['state'] != 'admitted' or receipt['admission_id'] != session['session_id']:
                raise ValueError('pipeline admission readback mismatch')
    if not authorized():
        raise PermissionError('publication authority changed')
