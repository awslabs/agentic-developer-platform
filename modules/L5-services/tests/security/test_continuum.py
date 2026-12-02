"""Native contract, uncertain submission, validation and patch integrity boundaries."""
import io
import json
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from types import SimpleNamespace

import pytest
from botocore.session import Session
from botocore.validate import validate_parameters

from l5_services.adapters.security.continuum import ContinuumAdapter, environment_configuration, source_prefix
from l5_services.continuum_eligibility import FIELD, WORK_FIELD, FINDING_STATES, ISSUE_STATES, manifest_digest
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
        deadline_at=NOW + timedelta(hours=4),
        input={'capability': 'vulnerability_remediation', 'sources': [source]},
        admission={'scope': scope, 'admitted_at': NOW.isoformat(), 'provider_identity': identity, 'connection_ref': {'source_connection_id': 'aws'}, 'continuum': {'source_bucket': 'example-source', 'integration_ref': dict(tenant_id='tenant', project_id='project', source_connection_id='aws', record_type='continuum_integration', record_id='integration1', record_revision=NOW.isoformat())}})
    run.manifest = dict(scope=scope, sources=[source], run_id=run.run_id, configuration_revision=1, binding_generation=2, coverage_mode='full_snapshot', files=[{'path': 'src/main.py', 'source_ref': source}], archive={'sha256': sha256(content).hexdigest(), 'bytes': len(content)})
    digest = sha256(json.dumps(run.manifest, sort_keys=True, separators=(',', ':')).encode()).hexdigest()
    attempt = SimpleNamespace(run_id=run.run_id, started_at=NOW, input_hash=digest, idempotency_token=sha256(f'tenant:{run.run_id}:{digest}'.encode()).hexdigest())
    class Archive:
        @asynccontextmanager
        async def get_archive_file(self, *_):
            path = tmp_path / 'source.zip'
            path.write_bytes(content)
            yield path
    class S3:
        objects = []
        current_content = content
        extra_keys = []
        def put_object(self, **body):
            self.objects.append(body['Key'])
        def head_object(self, **_):
            return {'ContentLength': len(content), 'Metadata': {'sha256': sha256(content).hexdigest()}, 'ETag': 'fixture'}
        def get_object(self, **_):
            return {'ContentLength': len(content), 'Body': io.BytesIO(self.current_content)}
        def list_objects_v2(self, **body):
            assert body['ExpectedBucketOwner'] == identity['account_id']
            return {'Contents': [{'Key': key} for key in [source_prefix(run) + 'source.zip', *self.extra_keys]]}
    class Native:
        calls = []
        environments = []
        scans = [{'scanRunId': 'scan1', 'origin': 'SCHEDULED', 'createdAt': NOW + timedelta(seconds=1)}]
        summaries = []
        scan_status = 'SUCCEEDED'
        environment_changed = False
        environment_read_raises = False
        def get_integration(self, **body):
            return dict(integrationId='integration1', integrationArn='arn:aws:continuum:us-east-1:000000000000:integrations/integration1', integrationType='S3', createdAt=NOW, providerDetails={'s3': {'bucket': 'example-source', 'roleArn': 'arn:aws:iam::000000000000:role/continuum/integrations/native'}})
        def list_environments(self, **body):
            return {'items': self.environments}
        def create_environment(self, **body):
            validate_parameters(body, MODEL.operation_model('CreateEnvironment').input_shape)
            self.calls.append(('environment', body))
            return {'environmentId': 'environment1'}
        def get_environment(self, **body):
            if self.environment_read_raises:
                raise TimeoutError('uncertain')
            return dict(environmentId='environment1', environmentArn='arn:aws:continuum:us-east-1:000000000000:environments/environment1', name='changed' if self.environment_changed else f'adp-{run.run_id}', status='ACTIVE', createdAt=NOW, updatedAt=NOW, configuration=environment_configuration(run))
        def create_code_scan(self, **body):
            pytest.fail('CreateEnvironment already starts the scan; an explicit scan would duplicate billing.')
        def get_code_scan(self, **body):
            validate_parameters(body, MODEL.operation_model('GetCodeScan').input_shape)
            return {'scan': {'scanRunId': 'scan1', 'origin': 'SCHEDULED', 'createdAt': NOW + timedelta(seconds=1), 'status': self.scan_status}}
        def list_code_scans(self, **_):
            return {'scans': self.scans}
        def list_code_findings(self, **body):
            validate_parameters(body, MODEL.operation_model('ListCodeFindings').input_shape)
            return {'items': self.summaries}
        def list_code_issues(self, **body):
            validate_parameters(body, MODEL.operation_model('ListCodeIssues').input_shape)
            return {'items': [self.issue] if hasattr(self, 'issue') else []}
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
    adapter = ContinuumAdapter(Archive(), clock=lambda: NOW + timedelta(seconds=2))
    ref = adapter._reference(run, 'environment1', 'scan1')
    run.native_job_ref = ref
    run.monitoring = {FIELD: dict(state='verified', code='continuum_source_verified', observed_at=NOW.isoformat(),
                                  native_job_ref=ref, manifest_sha256=manifest_digest(run))}
    run.monitoring[WORK_FIELD] = dict(state='settled', code='continuum_work_settled', observed_at=NOW.isoformat(),
        native_job_ref=ref, manifest_sha256=manifest_digest(run), scan_status='SUCCEEDED', inventory_complete=True,
        finding_counts=dict.fromkeys(FINDING_STATES, 0), issue_counts=dict.fromkeys(ISSUE_STATES, 0))
    return SimpleNamespace(run=run, attempt=attempt, native=native, s3=s3, provider=provider, adapter=adapter, ref=ref)


async def test_submit_documented_request_and_clean_scan(scenario):
    s = scenario
    outcome = await s.adapter.submit(s.run, s.run.manifest, s.attempt, s.provider)
    assert outcome.classification == 'accepted' and outcome.native_job_ref == s.ref
    assert [name for name, _ in s.native.calls] == ['environment']
    assert s.native.calls[0][1]['configuration']['codeConfiguration']['environmentConfiguration']['patchCreationPolicy'] == 'ENABLED'
    assert s.native.calls[0][1]['configuration']['codeConfiguration']['environmentConfiguration']['scanFrequency'] == 'PT0H'
    assert s.native.calls[0][1]['configuration']['codeConfiguration']['sourceConfiguration']['s3Sources'][0]['contextPrefix'] == source_prefix(s.run) + '.adp-empty-context/'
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


@pytest.mark.parametrize('failure', ['environment_changed', 'environment_read_raises'])
async def test_uncertain_effect_never_reports_not_started(scenario, failure):
    s = scenario
    setattr(s.native, failure, True)
    assert (await s.adapter.submit(s.run, s.run.manifest, s.attempt, s.provider)).classification == 'unknown'
    assert s.native.calls[0][0] == 'environment'


@pytest.mark.parametrize('frequency', ['P1D', 'P2D', 'P7D', None])
async def test_native_recurring_scans_block_adoption_and_reconciliation(scenario, frequency):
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
    for outcome in [await s.adapter.reconcile_submit(s.run, s.attempt, s.provider),
                    await s.adapter.observe(s.run, s.ref, SimpleNamespace(), s.provider)]:
        assert outcome.classification == 'unknown'
        assert outcome.observation['code'] == 'continuum_environment_source_unverified'
    assert [name for name, _ in s.native.calls] == ['environment']


@pytest.mark.parametrize('count', [0, 1, 2])
async def test_reconcile_reads_only_and_requires_one_scan(scenario, count):
    s = scenario
    s.native.environments = [{'name': f'adp-{s.run.run_id}', 'environmentId': 'environment1'}]
    s.native.scans = [{'scanRunId': f'scan{i + 1}', 'origin': 'SCHEDULED', 'createdAt': NOW + timedelta(seconds=1)} for i in range(count)]
    outcome = await s.adapter.reconcile_submit(s.run, s.attempt, s.provider)
    assert outcome.classification == ('accepted' if count == 1 else 'unknown')
    assert not s.native.calls


@pytest.mark.parametrize('status,expected', [('SUBMITTED','running'), ('WAITING_FOR_BUILD','running'), ('BUILDING','running'), ('SCANNING','running'), ('SUCCEEDED','completed'), ('FAILED','failed'), ('COMPLETED','unknown')])
async def test_native_status(scenario, status, expected):
    s = scenario
    s.native.scan_status = status
    assert (await s.adapter.observe(s.run, s.ref, s.attempt, s.provider)).classification == expected


def finding(s):
    s.native.summaries = [dict(findingId='finding1', findingArn='arn:aws:continuum:us-east-1:000000000000:environments/environment1/code-findings/finding1', environmentId='environment1', scanRunId='scan1', status='CONFIRMED', createdIssueId='issue1')]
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
    assert outcome.classification == ('unknown' if pending in {'unknown', 'detail'} else 'running')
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


async def test_collect_maps_extracted_archive_root_to_exact_manifest_source(scenario):
    s = scenario
    finding(s)
    s.run.manifest['files'][0]['path'] = 'libs/python/main.py'
    s.native.finding['filePath'] = 'python/main.py'
    proposal = s.native.patch['body']['patch']
    proposal['repositoryName'] = 'source'
    proposal['patch'] = 'diff --git a/python/main.py b/python/main.py\n'
    proposal['patchSha256'] = sha256(proposal['patch'].encode()).hexdigest()
    proposal['sizeBytes'] = len(proposal['patch'].encode())
    s.run.monitoring[FIELD]['manifest_sha256'] = manifest_digest(s.run)
    s.run.monitoring[WORK_FIELD]['manifest_sha256'] = manifest_digest(s.run)
    outcome = await s.adapter.collect(s.run, s.ref, s.attempt, s.provider)
    assert outcome.classification == 'completed'
    result = outcome.result
    assert result['findings'][0]['locations'] == [{'filePath': 'libs/python/main.py', 'lineStart': 1}]
    assert result['findings'][0]['source_refs'] == s.run.input['sources']
    assert result['continuum']['source_path_mapping']['repository_root'] == 'libs/'
    assert result['continuum']['source_path_mapping']['manifest_sha256'] == manifest_digest(s.run)
    assert result['continuum']['artifacts'][0]['body']['patch'] == proposal
    assert result['coverage'] == 'complete' and result['continuum']['fixed'] is False


async def test_collect_retains_patch_that_adds_a_regression_test(scenario):
    s = scenario
    finding(s)
    proposal = s.native.patch['body']['patch']
    proposal['patch'] += (
        'diff --git a/src/tests/new_test.py b/src/tests/new_test.py\n'
        'new file mode 100644\nindex 0000000..abc1234\n'
        '--- /dev/null\n+++ b/src/tests/new_test.py\n'
        '@@ -0,0 +1 @@\n+assert safe()\n'
    )
    proposal['sizeBytes'] = len(proposal['patch'].encode())
    proposal['patchSha256'] = sha256(proposal['patch'].encode()).hexdigest()
    original = json.dumps(proposal, sort_keys=True)
    outcome = await s.adapter.collect(s.run, s.ref, s.attempt, s.provider)
    assert outcome.classification == 'completed'
    assert outcome.result['coverage'] == 'complete' and outcome.result['finding_count'] == 1
    assert outcome.result['continuum']['fixed'] is False
    assert json.dumps(outcome.result['continuum']['artifacts'][0]['body']['patch'], sort_keys=True) == original
    assert outcome.result['continuum']['source_path_mapping']['repository_root'] == ''
    assert not s.native.calls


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
    if changed == 'scan':
        assert (await s.adapter.collect(s.run, s.ref, s.attempt, s.provider)).classification == 'unknown'
    else:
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


async def test_pending_initial_scan_reconciles_without_another_native_mutation(scenario):
    s = scenario
    initial = s.native.scans
    s.native.scans = []
    first = await s.adapter.submit(s.run, s.run.manifest, s.attempt, s.provider)
    assert first.classification == 'unknown' and first.observation['code'] == 'continuum_initial_scan_unverified'
    s.native.environments = [{'name': f'adp-{s.run.run_id}', 'environmentId': 'environment1'}]
    s.native.scans = initial
    recovered = await s.adapter.reconcile_submit(s.run, s.attempt, s.provider)
    assert recovered.classification == 'accepted' and recovered.native_job_ref == s.ref
    assert [name for name, _ in s.native.calls] == ['environment']


@pytest.mark.parametrize('changed', ['default_context', 'foreign_context', 'context_object', 'source_replaced', 'context_added_during_read',
                                     'environment_predates_run', 'environment_modified', 'environment_in_future', 'scan_predates_environment', 'scan_in_future',
                                     'manual_scan', 'second_scan', 'foreign_latest', 'foreign_readback'])
async def test_resumed_operations_fail_closed_without_replaying_effects(scenario, changed):
    s = scenario
    s.native.environments = [{'name': f'adp-{s.run.run_id}', 'environmentId': 'environment1'}]
    original = s.native.get_environment

    def read_environment(**body):
        value = original(**body)
        source = value['configuration']['codeConfiguration']['sourceConfiguration']['s3Sources'][0]
        if changed == 'default_context':
            source['contextPrefix'] = 'context/'
        if changed == 'foreign_context':
            source['contextPrefix'] = 'another-product/'
        if changed == 'environment_predates_run':
            value['createdAt'] = NOW - timedelta(seconds=1)
        if changed == 'environment_modified':
            value['updatedAt'] = NOW + timedelta(seconds=1)
        if changed == 'environment_in_future':
            value['createdAt'] = value['updatedAt'] = NOW + timedelta(seconds=3)
        if changed == 'foreign_latest':
            value['configuration']['codeConfiguration']['latestScan'] = {**s.native.scans[0], 'scanRunId': 'foreign'}
        return value

    s.native.get_environment = read_environment
    if changed == 'context_object':
        s.s3.extra_keys = [source_prefix(s.run) + '.adp-empty-context/context.md']
    if changed == 'source_replaced':
        # Keep the original length and caller-supplied digest metadata.
        s.s3.current_content = b'x' * len(s.s3.current_content)
    if changed == 'context_added_during_read':
        original_get = s.s3.get_object

        def add_context_during_read(**request):
            s.s3.extra_keys = [source_prefix(s.run) + '.adp-empty-context/context.md']
            return original_get(**request)

        s.s3.get_object = add_context_during_read
    if changed == 'scan_predates_environment':
        s.native.scans = [{**s.native.scans[0], 'createdAt': NOW - timedelta(seconds=1)}]
    if changed == 'scan_in_future':
        s.native.scans = [{**s.native.scans[0], 'createdAt': NOW + timedelta(seconds=3)}]
    if changed == 'manual_scan':
        s.native.scans = [{**s.native.scans[0], 'origin': 'MANUAL'}]
    if changed == 'second_scan':
        s.native.scans = [*s.native.scans, {**s.native.scans[0], 'scanRunId': 'second'}]
    if changed == 'foreign_readback':
        s.native.get_code_scan = lambda **_: {'scan': {**s.native.scans[0], 'scanRunId': 'foreign'}}
    rejected_source = changed in {'default_context', 'foreign_context', 'context_object', 'source_replaced', 'context_added_during_read'}
    reconciled = await s.adapter.reconcile_submit(s.run, s.attempt, s.provider)
    assert reconciled.classification == ('accepted' if rejected_source else 'unknown')
    if rejected_source:
        assert reconciled.native_job_ref == s.ref and reconciled.observation['result_eligibility']['state'] == 'rejected'
    for method in [s.adapter.observe, s.adapter.collect]:
        # Production poll/collect receive WorkClaim, without original attempt fields.
        outcome = await method(s.run, s.ref, SimpleNamespace(native_job_ref=s.ref), s.provider)
        assert outcome.classification == ('completed' if rejected_source else 'unknown')
        assert outcome.observation['native_job_ref'] == s.ref
        assert outcome.result is None
        if rejected_source:
            assert outcome.observation['result_eligibility']['state'] == 'rejected'
        else:
            assert outcome.observation['outcome'] == 'unknown' and outcome.observation['code'].startswith('continuum_')
    assert not s.native.calls and not s.s3.objects


async def test_environment_created_before_original_attempt_is_not_adopted(scenario):
    s = scenario
    s.attempt.started_at = NOW + timedelta(seconds=1)
    s.native.environments = [{'name': f'adp-{s.run.run_id}', 'environmentId': 'environment1'}]
    result = await s.adapter.reconcile_submit(s.run, s.attempt, s.provider)
    assert result.classification == 'unknown' and not s.native.calls


async def test_source_rejection_latches_after_bytes_are_restored(scenario):
    s = scenario
    original = s.s3.current_content
    s.s3.current_content = b'x' * len(original)
    observed = await s.adapter.observe(s.run, s.ref, SimpleNamespace(), s.provider)
    s.run.monitoring[FIELD] = observed.observation['result_eligibility']
    assert s.run.monitoring[FIELD]['state'] == 'rejected'
    s.s3.current_content = original
    s.native.get_code_finding = lambda **_: pytest.fail('Rejected source must never read finding details')
    result = await s.adapter.collect(s.run, s.ref, SimpleNamespace(), s.provider)
    assert result.classification == 'completed' and result.result is None
    assert result.observation['result_eligibility'] == s.run.monitoring[FIELD]


async def test_unavailable_source_reads_preserve_native_status_but_cannot_collect(scenario):
    s = scenario

    def unavailable(**_):
        raise TimeoutError('source read unavailable')

    s.s3.get_object = unavailable
    s.native.get_code_finding = lambda **_: pytest.fail('Unknown source must never read finding details')
    result = await s.adapter.collect(s.run, s.ref, SimpleNamespace(), s.provider)
    assert result.classification == 'completed' and result.result is None
    assert result.observation['result_eligibility']['state'] == 'unknown'
    assert result.observation['result_eligibility']['code'] == 'continuum_source_readback_unavailable'


async def test_collect_requires_previously_persisted_verified_eligibility(scenario):
    s = scenario
    s.run.monitoring = {}
    s.native.get_code_finding = lambda **_: pytest.fail('A direct collect cannot invent persisted eligibility')
    result = await s.adapter.collect(s.run, s.ref, SimpleNamespace(), s.provider)
    assert result.classification == 'completed' and result.result is None
    assert result.observation['result_eligibility']['state'] == 'verified'


@pytest.mark.parametrize('scan', ['SUCCEEDED', 'FAILED'])
async def test_initial_terminal_scan_defers_metadata_to_scoped_poll(scenario, scan):
    s = scenario
    s.native.scan_status = scan
    s.run.native_job_ref = None
    s.native.environments = [{'name': f'adp-{s.run.run_id}', 'environmentId': 'environment1'}]
    s.native.list_code_findings = lambda **_: pytest.fail('Reconcile credentials are not environment-scoped')
    s.native.list_code_issues = lambda **_: pytest.fail('Reconcile credentials are not environment-scoped')
    reply = await s.adapter.reconcile_submit(s.run, s.attempt, s.provider)
    assert reply.classification == 'accepted' and reply.native_job_ref == s.ref
    assert reply.observation['native_status'] == scan and reply.observation['outcome'] == 'unknown'
    assert reply.observation['work_quiescence']['code'] == 'continuum_work_scope_pending'


@pytest.mark.parametrize('scan', ['SUCCEEDED', 'FAILED'])
@pytest.mark.parametrize('fault', ['validating', 'remediating', 'foreign_scan', 'foreign_environment', 'foreign_arn',
    'duplicate_finding', 'duplicate_issue', 'extra_issue', 'missing_issue', 'missing_items', 'bad_items', 'repeated_token',
    'read_unavailable', 'unknown_issue_status'])
async def test_rejected_sources_keep_metadata_only_capacity_until_complete_inventory(scenario, scan, fault):
    s = scenario
    finding(s)
    s.native.scan_status = scan
    s.s3.current_content = b'x' * len(s.s3.current_content)
    s.native.get_code_finding = lambda **_: pytest.fail('Rejected source cannot fetch detail')
    s.native.get_code_issue = lambda **_: pytest.fail('Rejected source cannot fetch issue detail')
    s.native.list_code_issue_artifacts = lambda **_: pytest.fail('Rejected source cannot fetch artifact metadata')
    if fault == 'validating':
        s.native.summaries[0]['status'] = 'VALIDATING'
    elif fault == 'remediating':
        s.native.issue['status'] = 'IN_PROGRESS'
    elif fault == 'foreign_scan':
        s.native.summaries[0]['scanRunId'] = 'foreign'
    elif fault == 'foreign_environment':
        s.native.summaries[0]['environmentId'] = 'foreign'
    elif fault == 'foreign_arn':
        s.native.issue['issueArn'] = s.native.issue['issueArn'].replace('000000000000', '999999999999')
    elif fault == 'duplicate_finding':
        s.native.summaries *= 2
    elif fault == 'duplicate_issue':
        s.native.list_code_issues = lambda **_: {'items': [s.native.issue, s.native.issue]}
    elif fault == 'extra_issue':
        s.native.summaries = []
    elif fault == 'missing_issue':
        s.native.list_code_issues = lambda **_: {'items': []}
    elif fault == 'missing_items':
        s.native.list_code_issues = lambda **_: {}
    elif fault == 'bad_items':
        s.native.list_code_issues = lambda **_: {'items': {}}
    elif fault == 'repeated_token':
        s.native.list_code_issues = lambda **_: {'items': [], 'nextToken': 'repeat'}
    elif fault == 'read_unavailable':
        def unavailable(**_):
            raise TimeoutError('unavailable')
        s.native.list_code_issues = unavailable
    elif fault == 'unknown_issue_status':
        s.native.issue['status'] = 'NEW_STATUS'
    reply = await s.adapter.collect(s.run, s.ref, SimpleNamespace(), s.provider)
    expected = 'pending' if fault in {'validating', 'remediating'} else 'unknown'
    assert reply.result is None and reply.classification == ('running' if expected == 'pending' else 'unknown')
    assert reply.observation['native_status'] == scan and reply.observation['result_eligibility']['state'] == 'rejected'
    proof = reply.observation['work_quiescence']
    assert proof['state'] == expected
    assert set(proof) == {'state', 'code', 'observed_at', 'native_job_ref', 'manifest_sha256', 'scan_status',
                          'inventory_complete', 'finding_counts', 'issue_counts'}
    assert 'title' not in json.dumps(proof) and 'patch' not in json.dumps(proof)


@pytest.mark.parametrize('scan', ['SUCCEEDED', 'FAILED'])
async def test_rejected_source_quiescence_requires_both_complete_empty_inventories(scenario, scan):
    s = scenario
    s.native.scan_status = scan
    s.s3.current_content = b'x' * len(s.s3.current_content)
    calls = []
    s.native.list_code_findings = lambda **_: calls.append('findings') or {'items': []}
    s.native.list_code_issues = lambda **_: calls.append('issues') or {'items': []}
    reply = await s.adapter.collect(s.run, s.ref, SimpleNamespace(), s.provider)
    assert calls == ['findings', 'issues']
    assert reply.result is None and reply.classification == ('completed' if scan == 'SUCCEEDED' else 'failed')
    assert reply.observation['work_quiescence']['state'] == 'settled'
    assert reply.observation['work_quiescence']['inventory_complete']


async def test_metadata_inventory_pagination_is_complete(scenario):
    s = scenario
    finding(s)
    pages = []
    def paged(**request):
        pages.append(request.get('nextToken'))
        return {'items': [], 'nextToken': 'next'} if 'nextToken' not in request else {'items': s.native.summaries}
    s.native.list_code_findings = paged
    reply = await s.adapter.observe(s.run, s.ref, SimpleNamespace(), s.provider)
    assert pages == [None, 'next']
    assert reply.classification == 'completed' and reply.observation['work_quiescence']['finding_counts']['CONFIRMED'] == 1


@pytest.mark.parametrize('changed', ['new_finding', 'replacement_finding', 'changed_issue'])
async def test_final_inventory_cannot_publish_omitted_or_changed_collected_evidence(scenario, changed):
    s = scenario
    finding(s)
    original = s.native.get_code_issue_artifact
    def mutate(**request):
        answer = original(**request)
        replacement = {**s.native.summaries[0], 'findingId': 'finding2',
            'findingArn': s.native.summaries[0]['findingArn'].replace('finding1', 'finding2')}
        if changed == 'new_finding':
            s.native.summaries.append(replacement)
        elif changed == 'replacement_finding':
            s.native.summaries = [replacement]
        else:
            s.native.issue['status'] = 'FAILED'
        return answer
    s.native.get_code_issue_artifact = mutate
    reply = await s.adapter.collect(s.run, s.ref, SimpleNamespace(), s.provider)
    assert reply.result is None and reply.classification == 'unknown'
    assert reply.observation['work_quiescence']['code'] == 'continuum_work_inventory_unverified'


async def test_quiescence_counts_must_match_the_collected_snapshot(scenario):
    s = scenario
    finding(s)
    calls = 0
    def varying(**_):
        nonlocal calls
        calls += 1
        extra = {**s.native.summaries[0], 'findingId': 'finding2',
            'findingArn': s.native.summaries[0]['findingArn'].replace('finding1', 'finding2')}
        return {'items': [*s.native.summaries, extra] if calls == 3 else s.native.summaries}
    s.native.list_code_findings = varying
    reply = await s.adapter.collect(s.run, s.ref, SimpleNamespace(), s.provider)
    assert calls == 4 and reply.result is None and reply.classification == 'unknown'
    assert reply.observation['work_quiescence']['code'] == 'continuum_work_inventory_unverified'


@pytest.mark.parametrize('source', ['verified', 'rejected', 'unknown'])
@pytest.mark.parametrize('work', ['settled', 'pending', 'unknown'])
async def test_public_observation_uses_the_versioned_contract(scenario, source, work):
    from pathlib import Path
    from jsonschema import Draft202012Validator

    s = scenario
    if source == 'rejected':
        s.s3.current_content = b'x' * len(s.s3.current_content)
    elif source == 'unknown':
        def unavailable_source(**_):
            raise TimeoutError('unavailable source')
        s.s3.get_object = unavailable_source
    if work == 'pending':
        s.native.scan_status = 'SCANNING'
    elif work == 'unknown':
        def unavailable_work(**_):
            raise TimeoutError('unavailable inventory')
        s.native.list_code_issues = unavailable_work
    reply = await s.adapter.observe(s.run, s.ref, SimpleNamespace(), s.provider)
    document = json.loads((Path(__file__).resolve().parents[4] / 'docs/l5-services/contracts/v1/schemas.json').read_text())
    Draft202012Validator({**document, '$ref': '#/$defs/ProviderObservation'}).validate(reply.observation)
    assert reply.observation['result_eligibility']['state'] == source
    assert reply.observation['work_quiescence']['state'] == work


def test_failed_native_scan_cannot_be_published_as_a_result(scenario):
    from copy import deepcopy
    from l5_services.continuum_eligibility import require_result_eligibility

    s = scenario
    s.run.monitoring[WORK_FIELD]['scan_status'] = 'FAILED'
    collected = {'native_job_ref': s.ref, 'result_eligibility': deepcopy(s.run.monitoring[FIELD]),
                 'work_quiescence': deepcopy(s.run.monitoring[WORK_FIELD])}
    with pytest.raises(ValueError, match='settled scan'):
        require_result_eligibility(s.run, collected, now=NOW)
