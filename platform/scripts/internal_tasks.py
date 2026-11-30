#!/usr/bin/env python3
"""Internal human Task startup, bound to the canonical worker installation.

Only the normal Terraform owners change infrastructure/configuration. This
helper derives private inputs and reads actual readiness; it grants no human
enrollment, model budget, external admission or customer-account authority.
"""
import argparse
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time

SELECTION = 'internal_human_tasks_enabled'
READY = 'internal_human_tasks_admission_ready'


def require(condition, message):
    if not condition:
        raise ValueError(message)


def settings(state):
    value = state.get('outputs', {}).get('release_configuration', {}).get('value', {})
    require(isinstance(value, dict), 'Invalid retained Task configuration')
    return value


def choose(webhook, gateway, *, fresh=False, maintenance=False, explicit=None):
    """Old all-off defaults mean unconfigured; a configured disabled runtime is a hold."""
    require(explicit is None or type(explicit) is bool, 'Task selection must be boolean')
    if maintenance:
        return False, 'worker_maintenance'
    if explicit is False or webhook.get(SELECTION) is False:
        return False, 'explicit_disabled'
    if SELECTION in webhook:
        require(type(webhook[SELECTION]) is bool, 'Invalid retained internal Task selection')
        return webhook[SELECTION], 'retained_selection'
    if fresh:
        return True, 'fresh_default'
    configured = (gateway.get('task_api_prerequisites_enabled', False)
                  or gateway.get('task_api_artifact_bucket_name', '')
                  or any(gateway.get('task_api_flags', {}).values())
                  or any(webhook.get(key, False) for key in (
                      'task_api_admission_enabled', 'task_api_human_enabled',
                      'task_api_worker_enabled', 'task_api_recovery_enabled')))
    bindings = gateway.get('task_api_runtime_bindings', {})
    require(isinstance(bindings, dict), 'Invalid retained Task bindings')
    configured = configured or any(value for key, value in bindings.items()
                                  if key != 'worker_service_account')
    return (False, 'existing_task_configuration') if configured else (True, 'legacy_unconfigured_default')


def explicit_selection(path, key=SELECTION):
    if path is None or not path.exists():
        return None
    if path.suffix == '.json':
        value = json.loads(path.read_text()).get(key)
        require(value is None or type(value) is bool, 'Task selection must be boolean')
        return value
    values = re.findall(r'^\s*' + re.escape(key) + r'\s*=\s*(.*)$', path.read_text(), re.M)
    if not values:
        return None
    match = re.fullmatch(r'(true|false)\s*(?:#.*|//.*)?', values[0])
    require(len(values) == 1 and match, 'Internal Task selection must be one literal boolean')
    return match[1] == 'true'


def select(write_overlay, directory, record, webhook, gateway, explicit=None, destination_selection=None):
    selected, reason = choose(settings(webhook), settings(gateway), fresh=record['fresh'],
                              maintenance=record['initial_mode'] == 'maintenance', explicit=explicit)
    record['human_tasks'] = {'selected': selected, 'selection_reason': reason,
                             'declared_selection': settings(webhook).get(SELECTION, explicit is not False) if reason == 'worker_maintenance' else selected,
                             'phase': 'selected' if selected else 'held',
                             'original_webhook': {key: settings(webhook).get(key, False) for key in (
                                 'task_api_admission_enabled', 'task_api_human_enabled', 'task_api_worker_enabled', READY)}}
    destination = settings(gateway).get('persona_model_probe_destination_enabled', destination_selection)
    require(destination is None or type(destination) is bool, 'Invalid retained probe destination selection')
    record['human_tasks']['original_probe_destination_enabled'] = destination
    # Existing accepted Tasks retain their consumers until worker_installation
    # verifies the canonical admission-close plan and then drains the queue.
    write_overlay(directory, 'webhook-ingress', {SELECTION: record['human_tasks']['declared_selection'], READY: False})


def owned(state, kind, name):
    rows = [i['attributes'] for r in state.get('resources', [])
            if r.get('mode') == 'managed' and not r.get('module') and r.get('type') == kind and r.get('name') == name
            for i in r.get('instances', []) if not i.get('deposed')]
    require(len(rows) == 1, f'Internal Tasks need one original owner for {kind}.{name}')
    return rows[0]


def bindings(record, webhook, factory):
    bucket = owned(factory, 'aws_s3_bucket', 'chat_artifacts')['bucket']
    request = owned(webhook, 'aws_dynamodb_table', 'webhook_events')
    authority = owned(webhook, 'aws_dynamodb_table', 'agent_authority')
    key = owned(webhook, 'aws_kms_key', 'dynamodb')['arn']
    queue = owned(webhook, 'aws_sqs_queue', 'agent_submit')
    producer = owned(webhook, 'aws_iam_role', 'lambda_execution')['arn']
    account, region = record['account'], record['region']
    prefix = f'arn:aws:dynamodb:{region}:{account}:table/'
    require(request['arn'] == prefix + request['name'] and authority['arn'] == prefix + authority['name'],
            'Task tables belong to another account or region')
    require(key.startswith(f'arn:aws:kms:{region}:{account}:key/')
            and producer.startswith(f'arn:aws:iam::{account}:role/')
            and queue['arn'] == f"arn:aws:sqs:{region}:{account}:{queue['name']}"
            and queue['url'] == f"https://sqs.{region}.amazonaws.com/{account}/{queue['name']}",
            'Task queue/key/producer belongs to another deployment')
    require(owned(factory, 'aws_s3_bucket', 'chat_artifacts')['arn'] == f'arn:aws:s3:::{bucket}',
            'Invalid factory artifact owner')
    return {'bucket': bucket, 'request_table': request['name'], 'authority_table': authority['name'],
            'kms_key_arn': key, 'queue_url': queue['url'], 'queue_arn': queue['arn'],
            'producer_role': producer, 'worker_service_account': 'agent-authority-worker-sa',
            'worker_image_digests': [record['worker_image'].split('@')[1]]}


def snapshot(owner, directory, record, module):
    state = owner.snapshot(directory, record, module)
    task = record['human_tasks']
    lineages = task.setdefault('state_lineages', {})
    require(not lineages.get(module) or lineages[module] == state['lineage'], 'Original Task owner lineage changed')
    lineages[module] = state['lineage']
    return state


def nonterminal_tasks(owner, record, table, deadline):
    """Operator-only strong reads; no payloads, GSI absence proof or workload grant."""
    count, cursor, seen = 0, None, set()
    for _ in range(100):
        require(time.monotonic() < deadline, 'Accepted Task drain exceeded its 600-second deadline')
        arguments = ['dynamodb', 'scan', '--table-name', table, '--consistent-read', '--select', 'COUNT',
                     '--filter-expression', '#kind = :task AND (attribute_not_exists(#state) OR NOT #state IN (:done,:failed,:cancelled))',
                     '--expression-attribute-names', json.dumps({'#kind': 'record_type', '#state': 'state'}),
                     '--expression-attribute-values', json.dumps({':task': {'S': 'TASK'}, ':done': {'S': 'completed'},
                         ':failed': {'S': 'failed'}, ':cancelled': {'S': 'cancelled'}}),
                     '--limit', '1000', '--no-paginate', '--cli-connect-timeout', '10', '--cli-read-timeout', '20']
        if cursor:
            arguments += ['--exclusive-start-key', json.dumps(cursor)]
        page = owner.aws(record['region'], *arguments)
        require(time.monotonic() < deadline, 'Accepted Task drain exceeded its 600-second deadline')
        require(type(page.get('Count')) is int and page['Count'] >= 0, 'Accepted Task drain count is unknown')
        count += page['Count']
        cursor = page.get('LastEvaluatedKey')
        if not cursor:
            return count
        require(isinstance(cursor, dict) and set(cursor) == {'event_id', 'arrived_at'}
                and all(isinstance(value, dict) and set(value) == {'S'} and isinstance(value['S'], str)
                        for value in cursor.values()), 'Unexpected original Task table pagination key')
        key = json.dumps(cursor, sort_keys=True)
        require(key not in seen, 'Accepted Task drain pagination did not advance')
        seen.add(key)
    raise ValueError('Accepted Task drain exceeded 100 pages; compatible consumers remain available')


def drain(owner, directory, record):
    """Let recovery publish and settle accepted work before any consumer pause."""
    task = record['human_tasks']
    if not task.get('drain_required'):
        return
    owner.identity(record)
    current = snapshot(owner, directory, record, 'webhook-ingress')
    table = owned(current, 'aws_dynamodb_table', 'webhook_events')
    expected = f"arn:aws:dynamodb:{record['region']}:{record['account']}:table/{table['name']}"
    require(table['arn'] == expected, 'Accepted Task drain requires the original target-account request table')
    live = owner.aws(record['region'], 'dynamodb', 'describe-table', '--table-name', table['name'])['Table']
    require(live.get('TableArn') == expected and live.get('TableStatus') == 'ACTIVE', 'Original Task request table is not readable')
    deadline, empty_since = time.monotonic() + 600, None
    while True:
        require(time.monotonic() < deadline, 'Accepted Tasks have not drained in 600 seconds; compatible consumers remain available')
        pending = nonterminal_tasks(owner, record, table['name'], deadline)
        quiet = pending == 0
        if quiet:
            try:
                owner.workers.check_queue(record)
                owner.workers.check_drained()
            except ValueError:
                quiet = False
        task['drain'] = {'status': 'waiting', 'request_table_arn': expected, 'nonterminal_count': pending,
                         'deadline_seconds': 600, 'stable_empty_seconds': 60, 'max_pages_per_pass': 100}
        owner.save(directory, record)
        if quiet:
            empty_since = time.monotonic() if empty_since is None else empty_since
            if time.monotonic() - empty_since >= 60:
                task['drain']['status'] = 'drained'
                owner.save(directory, record)
                return
        else:
            empty_since = None
        time.sleep(10)


def prepare(owner, directory):
    record = owner.read(directory)
    owner.identity(record)
    task = record['human_tasks']
    if not task['selected']:
        return
    require(task['phase'] in ('selected', 'prepared'), 'Reconcile previous internal Task admission before restarting preparation')
    webhook = snapshot(owner, directory, record, 'webhook-ingress')
    factory = snapshot(owner, directory, record, 'agent-factory')
    gateway = snapshot(owner, directory, record, 'gateway')
    values = bindings(record, webhook, factory)
    require(not task.get('bindings') or task['bindings'] == values, 'Internal Task bindings changed during resume')
    task['bindings'] = values
    original = settings(gateway)
    runtime = dict(original.get('task_api_runtime_bindings', {}))
    runtime.update(queue_url=values['queue_url'], dispatch_producer_roles=[values['producer_role']],
                   recovery_producer_roles=[values['producer_role']], worker_service_account=values['worker_service_account'],
                   worker_image_digests=values['worker_image_digests'])
    flags = dict(original.get('task_api_flags', {}), admission=False, read=True, worker=True, recovery=True)
    owner.overlay(directory, 'gateway', {'task_api_prerequisites_enabled': True,
                  'task_api_artifact_bucket_name': values['bucket'], 'task_api_flags': flags,
                  'task_api_runtime_bindings': runtime})
    owner.overlay(directory, 'webhook-ingress', {SELECTION: True, READY: False,
                  'internal_task_artifact_bucket_name': values['bucket'],
                  'task_api_worker_enabled': True, 'task_api_recovery_enabled': True})
    task['phase'] = 'prepared'
    owner.save(directory, record)


def prepare_destination(owner, directory):
    """Register only the inert platform-owned destination, after current migrations."""
    record = owner.read(directory)
    owner.identity(record)
    task = record['human_tasks']
    if not task['selected']:
        return
    if task.get('original_probe_destination_enabled') is False:
        task['probe_destination'] = {'status': 'held', 'reason': 'retained_explicit_disabled'}
        owner.save(directory, record)
        return
    require(task['phase'] == 'prepared', 'Prepare original Task bindings before its model destination')
    gateway = snapshot(owner, directory, record, 'gateway')
    current = settings(gateway)
    require(current.get('model_probe_enabled') is True,
            'Model probing is explicitly disabled; preserve the hold rather than claim Task readiness')
    identity = owner.aws(record['region'], 'sts', 'get-caller-identity')
    require(identity.get('Account') == record['account'], 'Probe destination installer account changed')
    deployment = owner.kube('get', 'deployment', 'bedrockgateway', '-n', 'adp-gateway')
    containers = deployment['spec']['template']['spec']['containers']
    require(any(c['name'] == 'bedrockgateway' and c['image'] == record['gateway_image'] for c in containers)
            and deployment['status'].get('observedGeneration', 0) >= deployment['metadata']['generation']
            and deployment['status'].get('updatedReplicas') == deployment['status'].get('availableReplicas')
            == deployment['spec']['replicas'] > 0, 'Probe destination setup requires the migrated current gateway image')
    result = json.loads(owner.workers.command('kubectl', 'exec', 'deployment/bedrockgateway', '-n', 'adp-gateway',
        '-c', 'bedrockgateway', '--', 'python', '-m', 'src.admin.persona_models.prepare_installer_probe_destination',
        '--account', record['account'], '--region', record['region'], '--environment', record['environment'],
        '--source-sha', record['source_sha'], '--operator-arn', identity['Arn']))
    require(result.get('account_id') == record['account'] and result.get('region') == record['region']
            and result.get('role_arn') == f"arn:aws:iam::{record['account']}:role/ADP-Agent-{record['environment']}-pmm-platform-probe"
            and result.get('external_id') == 'adp-platform:' + result.get('destination_id', ''),
            'Probe destination differs from the canonical platform identity')
    require(current.get('persona_model_probe_external_id') in (None, '', result['external_id']),
            'Probe destination conflicts with its original Terraform binding')
    owner.overlay(directory, 'gateway', {'persona_model_probe_destination_enabled': True,
                                         'persona_model_probe_external_id': result['external_id']})
    task['probe_destination'] = dict(result, status='prepared')
    owner.save(directory, record)


def verify_storage(owner, record, webhook, gateway):
    b, region = record['human_tasks']['bindings'], record['region']
    for name in ('request_table', 'authority_table'):
        table = owner.aws(region, 'dynamodb', 'describe-table', '--table-name', b[name])['Table']
        require(table['TableArn'] == f"arn:aws:dynamodb:{region}:{record['account']}:table/{b[name]}"
                and table['TableStatus'] == 'ACTIVE' and table.get('SSEDescription', {}).get('Status') == 'ENABLED'
                and table['SSEDescription'].get('KMSMasterKeyArn') == b['kms_key_arn'], 'Task table identity/encryption is not ready')
        if name == 'request_table':
            require(any(i['IndexName'] == 'task-work-index' and i['IndexStatus'] == 'ACTIVE'
                        and i.get('KeySchema') == [{'AttributeName': 'task_work_shard', 'KeyType': 'HASH'},
                                                  {'AttributeName': 'task_due', 'KeyType': 'RANGE'}]
                        for i in table.get('GlobalSecondaryIndexes', [])), 'Task sparse work index is not ready')
    bucket_args = ('--bucket', b['bucket'], '--expected-bucket-owner', record['account'])
    public = owner.aws(region, 's3api', 'get-public-access-block', *bucket_args)['PublicAccessBlockConfiguration']
    require(all(public.get(key) is True for key in ('BlockPublicAcls', 'IgnorePublicAcls', 'BlockPublicPolicy', 'RestrictPublicBuckets')),
            'Task artifact bucket is not private')
    encryption = owner.aws(region, 's3api', 'get-bucket-encryption', *bucket_args)['ServerSideEncryptionConfiguration']['Rules']
    require(len(encryption) == 1 and encryption[0]['ApplyServerSideEncryptionByDefault']['SSEAlgorithm'] == 'AES256',
            'Task artifacts need the factory-owned AES256 encryption configuration')
    attributes = owner.aws(region, 'sqs', 'get-queue-attributes', '--queue-url', b['queue_url'],
                           '--attribute-names', 'QueueArn', 'FifoQueue', 'SqsManagedSseEnabled')['Attributes']
    require(attributes.get('QueueArn') == b['queue_arn'] and attributes.get('FifoQueue') == 'true'
            and attributes.get('SqsManagedSseEnabled') == 'true', 'Task delivery queue is not the encrypted owned FIFO')
    policy = owned(gateway, 'aws_iam_policy', 'gateway_task_api')
    version = owner.aws(region, 'iam', 'get-policy', '--policy-arn', policy['arn'])['Policy']
    actual = owner.aws(region, 'iam', 'get-policy-version', '--policy-arn', policy['arn'],
                       '--version-id', version['DefaultVersionId'])['PolicyVersion']['Document']
    require(actual == json.loads(policy['policy']), 'Live Task storage policy differs from its original Terraform owner')
    attachment = owned(gateway, 'aws_iam_role_policy_attachment', 'gateway_task_api')
    attached = owner.aws(region, 'iam', 'list-attached-role-policies', '--role-name', attachment['role'])['AttachedPolicies']
    require(attachment['policy_arn'] == policy['arn'] and any(p['PolicyArn'] == policy['arn'] for p in attached),
            'Task gateway storage policy is not attached')
    rule = owned(webhook, 'aws_cloudwatch_event_rule', 'task_recovery')
    live = owner.aws(region, 'events', 'describe-rule', '--name', rule['name'])
    require(live.get('Arn') == rule['arn'] and live.get('State') == 'ENABLED', 'Task recovery schedule is not ready')
    target = owned(webhook, 'aws_cloudwatch_event_target', 'task_recovery')
    targets = owner.aws(region, 'events', 'list-targets-by-rule', '--rule', rule['name'])['Targets']
    require(len(targets) == 1 and targets[0].get('Arn') == target['arn']
            and targets[0].get('Id') == target['target_id'], 'Task recovery targets differ from their owner')
    alias = owned(webhook, 'aws_lambda_alias', 'task_recovery')
    function = owner.aws(region, 'lambda', 'get-function-configuration', '--function-name', alias['function_name'],
                          '--qualifier', alias['name'])
    require(function.get('State') == 'Active' and function.get('LastUpdateStatus') == 'Successful'
            and function['Environment']['Variables'].get('ADP_TASK_API_RECOVERY_ENABLED') == 'true',
            'Task recovery Lambda is not ready')
    adapters = owned(webhook, 'aws_iam_role_policy', 'lambda_task_adapters')
    actual = owner.aws(region, 'iam', 'get-role-policy', '--role-name', adapters['role'],
                       '--policy-name', adapters['name'])['PolicyDocument']
    require(actual == json.loads(adapters['policy']), 'Task adapter IAM differs from the original owner')


def verify_worker_image(owner, record):
    pods = owner.kube('get', 'pods', '-n', 'adp-agents', '-l', 'app.kubernetes.io/name=agent-image-prepull')['items']
    candidates = []
    for pod in pods:
        if pod['metadata'].get('deletionTimestamp'):
            continue
        images = [c['image'] for c in pod['spec']['containers'] if c['name'] == 'prepull']
        statuses = [c for c in pod.get('status', {}).get('containerStatuses', []) if c['name'] == 'prepull']
        if (images == [record['worker_image']] and len(statuses) == 1 and statuses[0].get('ready')
                and statuses[0].get('imageID', '').endswith(record['worker_image'].split('@')[1])):
            candidates.append(pod)
    require(candidates, 'No ready canonical prepull pod is available to verify the exact Task runtime image')
    code = """import sys,pathlib,shutil
sys.path.insert(0,'/app')
from lib.task_commands import task_agent_command
command=task_agent_command('agent-task-flow-supervisor')
assert command[0]=='node' and '--embedded' in command and '--supervisor' in command
assert pathlib.Path(command[1]).is_file() and pathlib.Path(command[1]).stat().st_size > 0
assert pathlib.Path('/app/lib/task_host.py').is_file() and shutil.which('node')
print('packaged internal supervisor ready')
"""
    owner.workers.command('kubectl', 'exec', candidates[0]['metadata']['name'], '-n', 'adp-agents', '-c', 'prepull',
                          '--', 'python3', '-c', code)


def gateway_pods(owner, record, expected):
    deployment = owner.kube('get', 'deployment', 'bedrockgateway', '-n', 'adp-gateway')
    count = deployment['spec']['replicas']
    require(count > 0 and deployment['status'].get('observedGeneration', 0) >= deployment['metadata']['generation']
            and deployment['status'].get('updatedReplicas') == deployment['status'].get('availableReplicas') == count,
            'Gateway rollout is incomplete')
    pods = owner.kube('get', 'pods', '-n', 'adp-gateway', '-l', 'app=bedrockgateway')['items']
    pods = [p for p in pods if not p['metadata'].get('deletionTimestamp')]
    require(len(pods) == count, 'Gateway rollout still has mixed replicas')
    code = """import json,os
from src.agentauth.routes import get_agent_runtime
from src.agentauth.task_agent_runtime import get_task_agent_runtime
assert get_task_agent_runtime() is get_agent_runtime()
from cryptography.hazmat.primitives.serialization import load_pem_private_key
key=load_pem_private_key(os.environ['AGENT_CONTROL_ENVELOPE_SIGNING_KEY'].encode(),None)
message=b'adp-task-runtime-readiness'; key.public_key().verify(key.sign(message),message)
expected=json.loads(%r)
assert all(os.environ.get(k)==v for k,v in expected.items()), 'Task runtime bindings differ'
print('internal Task runtime verified')
""" % json.dumps(expected)
    for pod in pods:
        containers = [c for c in pod['spec']['containers'] if c['name'] == 'bedrockgateway']
        status = [c for c in pod.get('status', {}).get('containerStatuses', []) if c['name'] == 'bedrockgateway']
        require(len(containers) == len(status) == 1 and containers[0]['image'] == record['gateway_image']
                and status[0].get('ready') and status[0].get('imageID', '').endswith(record['gateway_image'].split('@')[1]),
                'Gateway replica does not run the exact ready image')
        owner.workers.command('kubectl', 'exec', pod['metadata']['name'], '-n', 'adp-gateway', '-c', 'bedrockgateway',
                              '--', 'python', '-c', code)


def verify(owner, directory, *, admitted=False):
    record = owner.read(directory)
    owner.identity(record)
    task = record['human_tasks']
    if not task['selected']:
        return record
    require(record['phase'] == 'ready', 'Verify and start compatible protected workers before internal Tasks')
    b = task['bindings']
    webhook = snapshot(owner, directory, record, 'webhook-ingress')
    gateway = snapshot(owner, directory, record, 'gateway')
    configured = settings(webhook)
    require(configured.get(READY) is admitted and configured.get(SELECTION) is True
            and configured.get('task_api_worker_enabled') is True and configured.get('task_api_recovery_enabled') is True
            and configured.get('internal_task_artifact_bucket_name') == b['bucket'], 'Canonical Task configuration differs')
    verify_storage(owner, record, webhook, gateway)
    verify_worker_image(owner, record)
    job = owner.workers.scaledjob()
    require(job['metadata']['uid'] == record['scaledjob_uid']
            and not any(k.startswith('autoscaling.keda.sh/paused') for k in job['metadata'].get('annotations', {}))
            and any(c.get('type') == 'Ready' and c.get('status') == 'True' for c in job.get('status', {}).get('conditions', [])),
            'Compatible Task consumers are not ready')
    spec = job['spec']['jobTargetRef']['template']['spec']
    container = next(c for c in spec['containers'] if c['name'] == 'agent-worker')
    require(spec['serviceAccountName'] == b['worker_service_account'] and container['image'] == record['worker_image']
            and {'name': 'ADP_TASK_API_WORKER_ENABLED', 'value': 'true'} in container.get('env', []),
            'Task worker does not select the verified image, projected identity and Task entrypoint')
    for verb, resource, namespace in [('create', 'tokenreviews.authentication.k8s.io', None), ('get', 'pods', 'adp-agents')]:
        command = ['kubectl', 'auth', 'can-i', verb, resource, '--as=system:serviceaccount:adp-gateway:gateway-service']
        if namespace:
            command += ['-n', namespace]
        require(owner.workers.command(*command).strip() == 'yes', 'Gateway lacks Task workload verification RBAC')
    expected = {'ADP_TASK_API_ADMISSION_ENABLED': str(admitted).lower(), 'ADP_TASK_API_HUMAN_ENABLED': 'true',
                'ADP_TASK_API_READ_ENABLED': 'true', 'ADP_TASK_API_WORKER_ENABLED': 'true', 'ADP_TASK_API_RECOVERY_ENABLED': 'true',
                'ADP_TASK_API_QUEUE_URL': b['queue_url'], 'TASK_ARTIFACT_BUCKET_NAME': b['bucket'],
                'WEBHOOK_EVENTS_TABLE': b['request_table'], 'AGENT_AUTHORITY_TABLE': b['authority_table'],
                'ADP_TASK_DISPATCH_PRODUCER_ROLES': b['producer_role'], 'ADP_TASK_RECOVERY_PRODUCER_ROLES': b['producer_role'],
                'ADP_TASK_WORKER_SERVICE_ACCOUNT': b['worker_service_account'],
                'ADP_TASK_WORKER_IMAGE_DIGESTS': ','.join(b['worker_image_digests'])}
    gateway_pods(owner, record, expected)
    task['runtime_checks'] = ['original_owners', 'encrypted_storage_and_index', 'gateway_policy_attachment',
                              'task_recovery', 'compatible_consumers', 'packaged_supervisor', 'workload_rbac', 'all_gateway_replicas']
    owner.save(directory, record)
    return record


def admit(owner, directory):
    record = verify(owner, directory)
    task = record['human_tasks']
    if not task['selected']:
        return
    require(task.get('model_proof', {}).get('status') == 'ready', 'Exact supervisor model proof is incomplete')
    # Persist uncertainty BEFORE either owner can open admission. A failed apply
    # must retain these verified consumers until an original-owner close plan.
    task['phase'] = 'admitting'
    owner.save(directory, record)
    owner.overlay(directory, 'webhook-ingress', {READY: True})
    path = Path(directory) / 'worker-installation-gateway.tfvars.json'
    flags = json.loads(path.read_text())['task_api_flags']
    owner.overlay(directory, 'gateway', {'task_api_flags': dict(flags, admission=True)})


def complete(owner, directory):
    record = verify(owner, directory, admitted=True)
    task = record['human_tasks']
    if task['selected']:
        require(task['phase'] in ('admitting', 'ready'), 'Internal Task admission was not verified')
        task['phase'] = 'ready'
        owner.save(directory, record)


def engine_ready(owner, directory):
    record = owner.read(directory)
    require(record.get('account') == os.environ.get('ACCOUNT_ID') and record.get('phase') in ('ready', 'maintenance'),
            'Worker installation has not completed for this account')
    task = record.get('human_tasks', {})
    require(task.get('phase') == ('ready' if task.get('selected') else 'held'),
            'Internal Task installation has not completed')


if __name__ == '__main__':
    import worker_installation as owner
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('stage', choices=('prepare', 'prepare_destination', 'verify', 'admit', 'complete', 'engine_ready'))
    parser.add_argument('--directory', type=Path, required=True)
    args = parser.parse_args()
    try:
        globals()[args.stage](owner, args.directory)
    except (ValueError, KeyError, OSError, TypeError, StopIteration, subprocess.SubprocessError) as error:
        sys.exit('Internal Task installation incomplete: ' + str(error))
