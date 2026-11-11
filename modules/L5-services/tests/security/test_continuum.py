"""Native contract, uncertain submission, validation and patch integrity boundaries."""
import io
import json
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from hashlib import sha256
from types import SimpleNamespace

import pytest
from botocore.session import Session
from botocore.validate import validate_parameters

from l5_services.adapters.security.continuum import ContinuumAdapter, environment_configuration, source_prefix
from l5_services.source_manifest import SourceIntegrityError

NOW = datetime(2026, 1, 1, tzinfo=UTC)
MODEL = Session().get_service_model('continuum')


@pytest.fixture
def scenario(tmp_path):
    content = b'sealed archive'
    source = dict(tenant_id='tenant', project_id='project', source_connection_id='git', record_type='repository_commit', record_id='repo', record_revision='a' * 40)
    identity = dict(account_id='000000000000', role_arn='arn:aws:iam::000000000000:role/connection', region='us-east-1')
    scope = dict(tenant_id='tenant', product_id='product', project_id='project', owner_id='owner')
    run = SimpleNamespace(service_id='security', tenant_id='tenant', product_id='product', project_id='project', run_id='11111111-1111-1111-1111-111111111111', configuration_revision=1, binding_generation=2, capture_limits={'max_bytes': 1000}, native_job_ref=None,
        input={'capability': 'vulnerability_remediation', 'sources': [source]},
        admission={'scope': scope, 'provider_identity': identity, 'connection_ref': {'source_connection_id': 'aws'}, 'continuum': {'source_bucket': 'example-source', 'integration_ref': dict(tenant_id='tenant', project_id='project', source_connection_id='aws', record_type='continuum_integration', record_id='integration1', record_revision=NOW.isoformat())}})
    run.manifest = dict(scope=scope, sources=[source], run_id=run.run_id, configuration_revision=1, binding_generation=2, coverage_mode='full_snapshot', files=[{'path': 'src/main.py', 'source_ref': source}], archive={'sha256': sha256(content).hexdigest(), 'bytes': len(content)})
    digest = sha256(json.dumps(run.manifest, sort_keys=True, separators=(',', ':')).encode()).hexdigest()
    attempt = SimpleNamespace(run_id=run.run_id, input_hash=digest, idempotency_token=sha256(f'tenant:{run.run_id}:{digest}'.encode()).hexdigest())
    class Archive:
        @asynccontextmanager
        async def get_archive_file(self, *_):
            path = tmp_path / 'source.zip'
            path.write_bytes(content)
            yield path
    class S3:
        objects = []
        def put_object(self, **body):
            self.objects.append(body['Key'])
        def head_object(self, **_):
            return {'ContentLength': len(content), 'Metadata': {'sha256': sha256(content).hexdigest()}, 'ETag': 'fixture'}
        def get_object(self, **_):
            return {'ContentLength': len(content), 'Body': io.BytesIO(content)}
        def list_objects_v2(self, **body):
            assert body['ExpectedBucketOwner'] == identity['account_id']
            return {'Contents': [{'Key': source_prefix(run) + 'source.zip'}]}
    class Native:
        calls = []
        environments = []
        scans = []
        summaries = []
        scan_status = 'SUCCEEDED'
        environment_changed = False
        scan_raises = False
        def get_integration(self, **body):
            return dict(integrationId='integration1', integrationArn='arn:aws:continuum:us-east-1:000000000000:integrations/integration1', integrationType='S3', createdAt=NOW, providerDetails={'s3': {'bucket': 'example-source', 'roleArn': 'arn:aws:iam::000000000000:role/continuum/integrations/native'}})
        def list_environments(self, **body):
            return {'items': self.environments}
        def create_environment(self, **body):
            validate_parameters(body, MODEL.operation_model('CreateEnvironment').input_shape)
            self.calls.append(('environment', body))
            return {'environmentId': 'environment1'}
        def get_environment(self, **body):
            return dict(environmentId='environment1', environmentArn='arn:aws:continuum:us-east-1:000000000000:environments/environment1', name='changed' if self.environment_changed else f'adp-{run.run_id}', status='ACTIVE', configuration=environment_configuration(run))
        def create_code_scan(self, **body):
            validate_parameters(body, MODEL.operation_model('CreateCodeScan').input_shape)
            self.calls.append(('scan', body))
            if self.scan_raises:
                raise TimeoutError('uncertain')
            return {'scan': {'scanRunId': 'scan1'}}
        def get_code_scan(self, **body):
            validate_parameters(body, MODEL.operation_model('GetCodeScan').input_shape)
            return {'scan': {'scanRunId': 'scan1', 'origin': 'MANUAL', 'status': self.scan_status}}
        def list_code_scans(self, **_):
            return {'scans': self.scans}
        def list_code_findings(self, **body):
            validate_parameters(body, MODEL.operation_model('ListCodeFindings').input_shape)
            return {'items': self.summaries}
        def get_code_finding(self, **_):
            return self.finding
        def get_code_issue(self, **_):
            return self.issue
        def list_code_issue_artifacts(self, **_):
            return {'items': [{'artifactId': 'patch1', 'artifactType': 'PATCH'}]}
        def get_code_issue_artifact(self, **_):
            return self.patch
    native, s3 = Native(), S3()
    provider = SimpleNamespace(**identity, client=lambda name, **_: {'continuum': native, 's3': s3}[name])
    adapter = ContinuumAdapter(Archive(), clock=lambda: NOW)
    ref = adapter._reference(run, 'environment1', 'scan1')
    return SimpleNamespace(run=run, attempt=attempt, native=native, s3=s3, provider=provider, adapter=adapter, ref=ref)


async def test_submit_documented_request_and_clean_scan(scenario):
    s = scenario
    outcome = await s.adapter.submit(s.run, s.run.manifest, s.attempt, s.provider)
    assert outcome.classification == 'accepted' and outcome.native_job_ref == s.ref
    assert [name for name, _ in s.native.calls] == ['environment', 'scan']
    assert s.native.calls[0][1]['configuration']['codeConfiguration']['environmentConfiguration']['patchCreationPolicy'] == 'ENABLED'
    assert s.native.calls[0][1]['configuration']['codeConfiguration']['environmentConfiguration']['scanFrequency'] == 'PT0H'
    result = (await s.adapter.collect(s.run, s.ref, s.attempt, s.provider)).result
    assert result['coverage'] == 'complete' and result['finding_count'] == 0
    assert result['continuum']['fixed'] is False


@pytest.mark.parametrize('changed', ['account', 'scope', 'revision', 'connection', 'attempt', 'manifest', 'source_type'])
async def test_tamper_rejected_before_effect(scenario, changed):
    s = scenario
    if changed == 'account':
        s.provider.account_id = '999999999999'
    if changed == 'scope':
        s.run.manifest['scope'] = {}
    if changed == 'revision':
        s.run.manifest['configuration_revision'] = 2
    if changed == 'connection':
        s.run.admission['continuum']['integration_ref']['source_connection_id'] = 'foreign'
    if changed == 'attempt':
        s.attempt.idempotency_token = 'foreign'
    if changed == 'manifest':
        s.run.manifest['archive']['sha256'] = '0' * 64
    if changed == 'source_type':
        s.run.input['sources'][0]['record_type'] = 'repository'
    with pytest.raises(SourceIntegrityError):
        await s.adapter.submit(s.run, s.run.manifest, s.attempt, s.provider)
    assert s.native.calls == []


@pytest.mark.parametrize('failure', ['environment_changed', 'scan_raises'])
async def test_uncertain_effect_never_reports_not_started(scenario, failure):
    s = scenario
    setattr(s.native, failure, True)
    assert (await s.adapter.submit(s.run, s.run.manifest, s.attempt, s.provider)).classification == 'unknown'
    assert s.native.calls[0][0] == 'environment'


@pytest.mark.parametrize('frequency', ['P1D', 'P2D', 'P7D', None])
async def test_native_recurring_scans_block_explicit_scan_and_reconciliation(scenario, frequency):
    s = scenario
    original_readback = s.native.get_environment

    def changed_readback(**request):
        native = original_readback(**request)
        policy = native['configuration']['codeConfiguration']['environmentConfiguration']
        if frequency is None:
            policy.pop('scanFrequency')
        else:
            policy['scanFrequency'] = frequency
        return native

    s.native.get_environment = changed_readback
    assert (await s.adapter.submit(s.run, s.run.manifest, s.attempt, s.provider)).classification == 'unknown'
    assert [name for name, _ in s.native.calls] == ['environment']
    s.native.environments = [{'name': f'adp-{s.run.run_id}', 'environmentId': 'environment1'}]
    s.native.scans = [{'scanRunId': 'scan1', 'origin': 'MANUAL'}]
    with pytest.raises(SourceIntegrityError):
        await s.adapter.reconcile_submit(s.run, s.attempt, s.provider)
    with pytest.raises(SourceIntegrityError):
        await s.adapter.observe(s.run, s.ref, s.attempt, s.provider)
    assert [name for name, _ in s.native.calls] == ['environment']


@pytest.mark.parametrize('count', [0, 1, 2])
async def test_reconcile_reads_only_and_requires_one_scan(scenario, count):
    s = scenario
    s.native.environments = [{'name': f'adp-{s.run.run_id}', 'environmentId': 'environment1'}]
    s.native.scans = [{'scanRunId': f'scan{i}', 'origin': 'MANUAL'} for i in range(count)]
    outcome = await s.adapter.reconcile_submit(s.run, s.attempt, s.provider)
    assert outcome.classification == ('accepted' if count == 1 else 'unknown')
    assert not s.native.calls


@pytest.mark.parametrize('status,expected', [('SUBMITTED','running'), ('WAITING_FOR_BUILD','running'), ('BUILDING','running'), ('SCANNING','running'), ('SUCCEEDED','completed'), ('FAILED','failed'), ('COMPLETED','unknown')])
async def test_native_status(scenario, status, expected):
    s = scenario
    s.native.scan_status = status
    assert (await s.adapter.observe(s.run, s.ref, s.attempt, s.provider)).classification == expected


def finding(s):
    s.native.summaries = [dict(findingId='finding1', environmentId='environment1', scanRunId='scan1', status='CONFIRMED')]
    s.native.finding = {**s.native.summaries[0], 'filePath': 'src/main.py', 'lineNumber': 1, 'severity': 'HIGH', 'createdIssueId': 'issue1', 'validation': {'verdict': 'TRUE_POSITIVE'}}
    s.native.issue = dict(issueId='issue1', issueArn='arn:aws:continuum:us-east-1:000000000000:environments/environment1/code-issues/issue1', findingIds=['finding1'], status='COMPLETED')
    content = 'diff --git a/src/main.py b/src/main.py\n'
    s.native.patch = dict(artifactId='patch1', artifactType='PATCH', body={'patch': {'patch': content, 'format': 'GIT_DIFF', 'patchSha256': sha256(content.encode()).hexdigest(), 'sizeBytes': len(content), 'delivery': {'status': 'DELIVERED'}}})


@pytest.mark.parametrize('pending', ['summary', 'detail', 'issue', 'unknown'])
async def test_waits_for_validation_and_remediation(scenario, pending):
    s = scenario
    finding(s)
    if pending == 'summary':
        s.native.summaries[0]['status'] = 'SUBMITTED'
    if pending == 'detail':
        s.native.finding['status'] = 'VALIDATING'
    if pending == 'issue':
        s.native.issue['status'] = 'IN_PROGRESS'
    if pending == 'unknown':
        s.native.summaries[0]['status'] = 'NEW_NATIVE_STATUS'
    outcome = await s.adapter.collect(s.run, s.ref, s.attempt, s.provider)
    assert outcome.classification == ('unknown' if pending == 'unknown' else 'running')
    assert outcome.result is None


async def test_patch_is_review_evidence_not_fix(scenario):
    s = scenario
    finding(s)
    result = (await s.adapter.collect(s.run, s.ref, s.attempt, s.provider)).result
    assert result['findings'][0]['validation'] == 'supported'
    assert result['continuum']['fixed'] is False
    assert result['continuum']['remediation_state'] == 'review_required'
    assert result['continuum']['artifacts'][0]['body'] == s.native.patch['body']
    s.native.issue['status'] = 'FAILED'
    assert (await s.adapter.collect(s.run, s.ref, s.attempt, s.provider)).result['coverage'] == 'partial'


@pytest.mark.parametrize('changed', ['scan', 'finding', 'issue', 'patch', 'size'])
async def test_foreign_or_changed_evidence_rejected(scenario, changed):
    s = scenario
    finding(s)
    if changed == 'scan':
        s.native.summaries[0]['scanRunId'] = 'foreign'
    if changed == 'finding':
        s.native.finding['environmentId'] = 'foreign'
    if changed == 'issue':
        s.native.issue['findingIds'] = ['foreign']
    if changed == 'patch':
        s.native.patch['body']['patch']['patch'] += 'changed'
    if changed == 'size':
        s.native.patch['body']['patch']['sizeBytes'] += 1
    with pytest.raises(SourceIntegrityError):
        await s.adapter.collect(s.run, s.ref, s.attempt, s.provider)


async def test_cancel_does_not_delete_history(scenario):
    s = scenario
    assert (await s.adapter.cancel(s.run, s.ref, s.attempt, s.provider)).classification == 'unknown'
    assert not s.native.calls


async def test_dependency_finding_without_code_location_keeps_repository_scope(scenario):
    s = scenario
    finding(s)
    s.native.finding.pop('filePath')
    result = (await s.adapter.collect(s.run, s.ref, s.attempt, s.provider)).result
    assert result['findings'][0]['locations'] == []
    assert result['findings'][0]['source_refs'] == s.run.input['sources']


async def test_remediation_proposal_without_native_digest_is_retained_for_review(scenario):
    s = scenario
    finding(s)
    patch = s.native.patch['body']['patch']
    patch.pop('patchSha256')
    s.native.patch = {'artifactId':'proposal','artifactType':'REMEDIATION_PROPOSAL','body':{'remediationProposal':patch}}
    s.native.list_code_issue_artifacts = lambda **_: {'items':[{'artifactId':'proposal','artifactType':'REMEDIATION_PROPOSAL'}]}
    result = (await s.adapter.collect(s.run,s.ref,s.attempt,s.provider)).result
    assert result['continuum']['remediation_state'] == 'review_required'
    assert result['continuum']['fixed'] is False
