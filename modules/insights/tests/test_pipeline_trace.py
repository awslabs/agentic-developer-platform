"""A sealed provider run is admitted once and joins only the correct story."""
import base64
import io
import json
import tempfile
from pathlib import Path
import unittest
import sys
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "worker"))

from test_pipeline_publication import source_page, MemoryStorage, SOURCE_KEY, WINDOW
from test_admission_contract import AdmissionS3
from s3_admission import S3Admission
from pipeline_admission import admit_pipelines, pipeline_records
from insights.pipelines import publisher
from story_trace import distinct_pipeline_observations, selected_story, story_edges


class PipelineTraceTest(unittest.TestCase):
    def test_collector_connection_changes_keep_provider_identity(self):
        from copy import deepcopy
        page, _, _ = source_page(native_id='125')
        duplicate = deepcopy(page)
        duplicate['page']['items'][0]['observation']['source_native_key']['NativeID'] = 'gitlab:GitlabPipeline:103:125'
        original = page['page']['items'][0]['observation']
        original['source_native_key']['NativeID'] = 'gitlab:GitlabPipeline:99:125'
        scope = {'tenant_id': 'tenant', 'project_id': 'project', 'window': WINDOW}
        records = pipeline_records([page, duplicate], scope)
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]['record_id'], 'gitlab:example-scope:pipeline:125')
        self.assertEqual(records[0]['source_snapshot'], original['source_snapshot'])

    def test_timeline_collapses_duplicate_bytes_but_preserves_changes_and_links(self):
        common = {'tenant_id': 'tenant', 'project_id': 'project', 'source_connection_id': 'connection',
                  'source_system': 'gitlab', 'source_scope': '8', 'record_type': 'pipeline_run',
                  'native_id': '125', 'native_sha256': 'a' * 64, 'record_revision': '1'}
        first = {**common, 'record_id': 'old-connection:125'}
        duplicate = {**common, 'record_id': 'new-connection:125'}
        changed = {**duplicate, 'native_sha256': 'b' * 64, 'record_revision': '2'}
        foreign = {**duplicate, 'source_connection_id': 'other'}
        self.assertEqual(distinct_pipeline_observations([first, duplicate, changed, foreign]), [first, changed, foreign])
        linked = {'record_type': 'test_run', 'run_ref': {key: duplicate[key] for key in (
            'tenant_id', 'project_id', 'source_connection_id', 'record_type', 'record_id', 'record_revision')}}
        self.assertEqual(distinct_pipeline_observations([first, duplicate, linked]), [first, duplicate, linked])

    def test_github_retry_attempts_remain_distinct(self):
        pages = []
        for attempt in (1, 2):
            page, _, _ = source_page(native_id='125')
            observation = page['page']['items'][0]['observation']
            observation['source_native_key']['Tool'] = 'github'
            raw = json.dumps({'id': 125, 'run_attempt': attempt, 'head_sha': 'a' * 40}).encode()
            observation.update(native_bytes=base64.b64encode(raw).decode(), native_sha256=publisher._digest(raw))
            pages.append(page)
        records = pipeline_records(pages, {'tenant_id': 'tenant', 'project_id': 'project', 'window': WINDOW})
        self.assertEqual([row['record_id'] for row in records], [
            'github:example-scope:pipeline:125:1', 'github:example-scope:pipeline:125:2'])
        self.assertEqual(len(distinct_pipeline_observations(records)), 2)

    def test_sealed_run_retains_sha_and_is_admitted_idempotently(self):
        page, _, _ = source_page()
        observation = page['page']['items'][0]['observation']
        raw = json.dumps({'id': 7, 'status': 'failed', 'sha': 'a' * 40, 'web_url': 'https://gitlab.example/pipelines/7'}).encode()
        observation.update(native_bytes=base64.b64encode(raw).decode(), native_sha256=publisher._digest(raw))
        descriptor = page['policies'][0]
        descriptor['observation_sha256'] = publisher._digest(publisher._go_json(observation))
        descriptor['descriptor_sha256'] = ''
        descriptor['descriptor_sha256'] = publisher._digest(publisher._go_json(descriptor))
        scope = {'tenant_id': 'example-tenant', 'project_id': 'example-project', 'product_id': 'example-product',
                 'consumer': 'worker', 'cell_id': 'example-cell', 'source_keys': [SOURCE_KEY], 'window': WINDOW,
                 'receipt': {'content_digest': 'b' * 64}}
        data, _ = publisher.project_batch([page], tenant_id=scope['tenant_id'], project_id=scope['project_id'],
            cell_id=scope['cell_id'], generation=2, window=WINDOW, observed_at=WINDOW['end'], source_keys=[SOURCE_KEY])
        import pyarrow.parquet as parquet
        self.assertEqual(parquet.read_table(io.BytesIO(data)).to_pylist()[0]['commit_sha'], 'a' * 40)
        with tempfile.TemporaryDirectory() as directory:
            sink = S3Admission(AdmissionS3(directory), 'bucket', 'key')
            for _ in range(2):
                admit_pipelines([page], scope, sink=sink, token='token', authorized=lambda: True, enabled=lambda: True)
            manifests = list(Path(directory).rglob('uploads/manifests/*.json'))
            self.assertEqual(len(manifests), 1)
            record, = pipeline_records([page], scope)
            self.assertEqual((record['source_commit'], record['outcome'], record['record_type']), ('a' * 40, 'failed', 'pipeline_run'))
            with self.assertRaises(PermissionError):
                admit_pipelines([page], scope, sink=sink, token='token', authorized=lambda: False, enabled=lambda: True)

    def test_multiple_revisions_of_one_run_have_valid_separate_admissions(self):
        from copy import deepcopy
        from insights.datasets import story_trace as history
        page, _, _ = source_page()
        later = deepcopy(page)
        later['page']['items'][0]['observation']['source_revision'] = 'later'
        scope = {'tenant_id': 'example-tenant', 'project_id': 'example-project', 'product_id': 'example-product',
                 'consumer': 'worker', 'source_keys': [SOURCE_KEY], 'window': WINDOW, 'receipt': {'content_digest': 'b' * 64}}
        with tempfile.TemporaryDirectory() as directory:
            storage = AdmissionS3(directory)
            sink = S3Admission(storage, 'bucket', 'key')
            admit_pipelines([page, later], scope, sink=sink, token='token', authorized=lambda: True, enabled=lambda: True)
            ids = [path.stem for path in Path(directory).rglob('uploads/manifests/*.json')]
            self.assertEqual(len(ids), 2)
            _, manifest = history.build(storage, 'bucket', sink, tenant_id=scope['tenant_id'], project_id=scope['project_id'],
                                         product_id=scope['product_id'], admission_ids=ids, generation=1)
            self.assertEqual(manifest['history']['row_count'], 2)

    def test_many_runs_batch_revisions_without_losing_history(self):
        from insights.datasets import story_trace as history
        pages = [source_page(native_id=str(number), revision=f"revision-{revision}")[0]
                 for number in range(12) for revision in range(3)]
        scope = {'tenant_id': 'example-tenant', 'project_id': 'example-project', 'product_id': 'example-product',
                 'consumer': 'worker', 'source_keys': [SOURCE_KEY], 'window': WINDOW, 'receipt': {'content_digest': 'c' * 64}}
        with tempfile.TemporaryDirectory() as directory:
            storage = AdmissionS3(directory)
            sink = S3Admission(storage, 'bucket', 'key')
            admit_pipelines(pages, scope, sink=sink, token='token', authorized=lambda: True, enabled=lambda: True)
            ids = [path.stem for path in Path(directory).rglob('uploads/manifests/*.json')]
            self.assertEqual(len(ids), 3)
            _, manifest = history.build(storage, 'bucket', sink, tenant_id=scope['tenant_id'], project_id=scope['project_id'],
                                         product_id=scope['product_id'], admission_ids=ids, generation=1)
            self.assertEqual(manifest['history']['row_count'], 36)

    def test_story_joins_head_and_merge_runs_without_cross_repository_matches(self):
        common = {'tenant_id': 'tenant', 'project_id': 'project', 'product_id': 'product',
                  'source_connection_id': 'connection', 'source_system': 'gitlab', 'source_scope': '8',
                  'record_revision': '1', 'event_time': '2026-11-28T09:00:00Z'}
        issue = {**common, 'record_type': 'story_issue', 'record_id': 'issue', 'native_id': '101', 'native_number': '6'}
        task = {**common, 'source_connection_id': 'adp.delivery', 'record_type': 'native_node', 'record_id': 'task',
                'flow_id': 'flow', 'node_id': 'task', 'payload': {'repository_connection': {'provider': 'gitlab',
                'instance': 'https://gitlab.example'}, 'provider_repository_id': 8, 'issue_ref': '6'}}
        binding = {**task, 'record_type': 'native_pr_binding', 'record_id': 'binding',
                   'payload': {'provider': 'gitlab', 'provider_repository_id': 8, 'pr_number': 15, 'head_sha': 'a' * 40}}
        merge = {**common, 'record_type': 'story_merge', 'record_id': 'merge', 'native_id': '200',
                 'native_number': '15', 'parent_native_id': '101', 'head_sha': 'a' * 40, 'merge_sha': 'b' * 40}
        pipeline = {**common, 'record_type': 'pipeline_run', 'record_id': 'ci', 'source_commit': 'b' * 40, 'outcome': 'failed'}
        foreign = {**pipeline, 'record_id': 'foreign', 'source_scope': '9'}
        unrelated = {**pipeline, 'record_id': 'unrelated', 'source_commit': 'c' * 40}
        deploy = {**common, 'source_system': 'deployment', 'record_type': 'deployment_attempt', 'record_id': 'deploy',
                  'source_document': {'native_kind': 'gitlab'}, 'source_commit': 'b' * 40}
        selected = {key: issue[key] for key in ('source_connection_id', 'source_system', 'source_scope', 'native_number')}
        rows, *_ = selected_story([issue, task, binding, merge, pipeline, foreign, unrelated, deploy], selected, 'product', 'https://gitlab.example')
        self.assertEqual({row['record_id'] for row in rows}, {'issue', 'task', 'binding', 'merge', 'ci', 'deploy'})
        edges, _ = story_edges(rows, rows)
        pairs = {(edge['from']['record_id'], edge['to']['record_id']) for edge in edges}
        self.assertTrue({('issue', 'task'), ('task', 'binding'), ('binding', 'merge'), ('merge', 'ci'), ('merge', 'deploy')} <= pairs)
