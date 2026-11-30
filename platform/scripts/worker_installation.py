#!/usr/bin/env python3
"""Internal, resumable worker startup used by the canonical installer.

Configuration happens with admission closed. Readiness is computed from the
installed runtime, never from a user-authored qualification report. The deeper
upgrade-workers.py certification remains available to release maintainers.
"""
import argparse
import importlib.util
import json
from pathlib import Path
import re
import subprocess
import sys
import time
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent))
import worker_marker
import internal_tasks
import internal_task_close
import agent_control_inputs

SPEC = importlib.util.spec_from_file_location('worker_upgrade', Path(__file__).with_name('upgrade-workers.py'))
workers = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(workers)
ROOT, require, aws, kube = workers.ROOT, workers.require, workers.aws, workers.kube
PAUSE = workers.PAUSE
INSTALLATION = 'adp.platform/worker-installation'


def read(directory):
    return json.loads((Path(directory) / 'worker-installation.json').read_text())


def save(directory, record):
    worker_marker.private_write(Path(directory) / 'worker-installation.json', json.dumps(record, indent=2))


def overlay(directory, module, values):
    path = Path(directory) / f'worker-installation-{module}.tfvars.json'
    current = json.loads(path.read_text()) if path.exists() else {}
    current.update(values)
    worker_marker.private_write(path, json.dumps(current))


def initial_mode(snapshot, live):
    """Separate never-admitted default preparation from an operator's pause."""
    require(isinstance(snapshot, dict) and isinstance(live, dict), 'Missing worker ownership or live preparation')
    rollout = workers.state.output(snapshot, 'worker_security_rollout', {})
    saved = workers.state.output(snapshot, 'release_configuration', {})
    require(snapshot.get('lineage') and isinstance(rollout, dict) and isinstance(saved, dict),
            'Invalid original worker ownership')
    require(type(rollout.get('active')) is bool and type(rollout.get('admission_paused')) is bool,
            'Original worker admission state is unknown')
    annotations = live.get('metadata', {}).get('annotations', {})
    paused = {k: v for k, v in annotations.items() if k.startswith('autoscaling.keda.sh/paused')}
    require(live.get('metadata', {}).get('uid') and live['metadata'].get('namespace') == 'adp-agents'
            and live['metadata'].get('name') == 'agent-scaledjob', 'Worker object identity is invalid')
    sa = live.get('spec', {}).get('jobTargetRef', {}).get('template', {}).get('spec', {}).get('serviceAccountName')
    require(sa == rollout.get('service_account'), 'Live worker identity differs from its canonical state')
    if INSTALLATION in annotations:
        previous = json.loads(annotations[INSTALLATION])
        require(isinstance(previous, dict) and previous.get('state_lineage') == snapshot['lineage']
                and previous.get('scaledjob_uid') == live['metadata']['uid']
                and previous.get('initial_mode') in ('fresh', 'prepared', 'serving', 'maintenance')
                and re.fullmatch('[0-9a-f]{40}', previous.get('source_sha', ''))
                and paused == {PAUSE: 'true'}, 'Interrupted worker installation identity changed')
        # A failure before the first Terraform pass can leave old Ready state
        # behind our live pause. Carry only original admission intent forward;
        # the new RC must still recheck every image/runtime/identity dependency.
        return previous['initial_mode']
    prepared = (rollout.get('prepared') is True and rollout.get('active') is False
                and rollout.get('admission_paused') is True and rollout.get('legacy_admin_retired') is False
                and sa == 'agent-scaledjob-sa' and saved.get('agent_authority_runtime_ready', False) is False
                and paused == {PAUSE: 'true'})
    carriers = [a for r, a in workers.state.resources(snapshot, 'terraform_data')
                if r['name'] == 'worker_security_rollout']
    carrier = carriers[0].get('input', {}).get('value') if len(carriers) == 1 else None
    if prepared and isinstance(carrier, dict) and set(carrier) == {'prepared', 'active', 'paused'} and all(
            carrier[k] is v for k, v in {'prepared': True, 'active': False, 'paused': True}.items()):
        return 'prepared'
    if (rollout.get('prepared') is True and rollout.get('active') is True
            and rollout.get('admission_paused') is True and rollout.get('legacy_admin_retired') is True
            and saved.get('agent_authority_runtime_ready') is False
            and sa == 'agent-authority-worker-sa' and paused == {PAUSE: 'true'}
            and isinstance(carrier, dict) and set(carrier) == {'prepared', 'active', 'paused'}
            and all(carrier[k] is True for k in carrier)):
        # A new fixed RC may finish the previous install's incomplete canonical
        # configuration. Previously ready, intentionally paused workers do not
        # match this contract and remain in maintenance.
        return 'prepared'
    if paused or rollout['admission_paused']:
        return 'maintenance'
    require(sa == ('agent-authority-worker-sa' if rollout['active'] else 'agent-scaledjob-sa'),
            'Unsupported serving worker identity')
    return 'serving'


def identity(record):
    require(aws(record['region'], 'sts', 'get-caller-identity')['Account'] == record['account'],
            'Worker installation AWS account changed')
    require(workers.command('git', '-C', str(ROOT), 'rev-parse', 'HEAD').strip() == record['source_sha'],
            'Resume worker installation from its original source')


def snapshot(directory, record, module='webhook-ingress'):
    path = Path(directory) / f'worker-installation-{module}.tfstate'
    worker_marker.private_write(path, '')
    key = f"{record['environment']}/" + ('platform' if module == 'platform' else f'modules/{module}') + '/terraform.tfstate'
    aws(record['region'], 's3api', 'get-object', '--bucket', f"adp-terraform-state-{record['account']}", '--key', key, str(path))
    value = json.loads(path.read_text())
    require(value.get('lineage'), 'Canonical worker state has no lineage')
    if module == 'webhook-ingress':
        require(not record.get('state_lineage') or record['state_lineage'] == value['lineage'],
                'Original worker backend lineage changed')
    return value


def sync_engine(record, *args):
    subprocess.run(['python3', str(ROOT / 'modules/gateway/scripts/sync-gateway-engine.py'), *args,
                    '--account', record['account'], '--region', record['region'],
                    '--environment', record['environment']], check=True)


def pause_annotations(job, record):
    intent = {key: record[key] for key in ('state_lineage', 'scaledjob_uid', 'initial_mode', 'source_sha')}
    return dict(job['metadata'].get('annotations', {}), **{PAUSE: 'true', INSTALLATION: json.dumps(intent, sort_keys=True)})


def pause_and_drain(directory, record):
    job = workers.scaledjob()
    require(job['metadata']['uid'] == record['scaledjob_uid'], 'Worker object changed outside this installation')
    # The existing consumer must first finish queued work. Never purge a queue
    # or delete Jobs to make the installation appear ready.
    workers.check_queue(record)
    sync_engine(record, '--quiesce')
    record['pause_started'] = True
    save(directory, record)
    kube('patch', 'scaledjob', 'agent-scaledjob', '-n', 'adp-agents', '--type=json', '-p', json.dumps([
        {'op': 'test', 'path': '/metadata/resourceVersion', 'value': job['metadata']['resourceVersion']},
        {'op': 'add', 'path': '/metadata/annotations',
         'value': pause_annotations(job, record)}]))
    deadline, empty_since = time.monotonic() + 600, None
    while True:
        job = workers.scaledjob()
        require(job['metadata']['uid'] == record['scaledjob_uid'], 'Worker object changed during drain')
        try:
            require(any(c.get('type') == 'Paused' and c.get('status') == 'True'
                        for c in job.get('status', {}).get('conditions', [])), 'Waiting for KEDA pause')
            workers.check_drained()
            workers.check_queue(record)
            empty_since = time.monotonic() if empty_since is None else empty_since
        except ValueError:
            empty_since = None
        if empty_since is not None and time.monotonic() - empty_since >= 60:
            break
        require(time.monotonic() < deadline, 'Workers did not drain; installation remains incomplete and paused')
        time.sleep(10)


def gateway_recovery(snapshot, live, record):
    """Finish only an interrupted install's already-applied authority cutover.

    Webhook Terraform can enable the gateway ConfigMap before the subsequent
    engine plan runs. A new release must align that plan before gateway image
    parity is checked, without treating arbitrary live flag drift as intent.
    """
    annotations = live.get('metadata', {}).get('annotations', {})
    if INSTALLATION not in annotations:
        return None
    mode = initial_mode(snapshot, live)
    require(snapshot['lineage'] == record['state_lineage']
            and live['metadata']['uid'] == record['scaledjob_uid'] and mode == record['initial_mode'],
            'Interrupted gateway recovery owner or admission intent changed')
    rollout = workers.state.output(snapshot, 'worker_security_rollout', {})
    saved = workers.state.output(snapshot, 'release_configuration', {})
    if rollout['active'] is not True or saved.get('agent_authority_runtime_ready') is True:
        return None
    require(saved.get('agent_authority_runtime_ready') is False
            and all(saved.get(key) is True for key in (
                'agent_authority_prepared', 'agent_authority_enabled', 'agent_legacy_worker_admin_retired',
                'agent_authority_legacy_workers_drained', 'agent_worker_admission_paused'))
            and all(rollout.get(key) is True for key in ('prepared', 'admission_paused', 'legacy_admin_retired'))
            and rollout.get('service_account') == 'agent-authority-worker-sa',
            'Interrupted gateway recovery needs the paused, retired protected worker declaration')
    owners = [i['attributes'] for r in snapshot.get('resources', [])
              if r.get('mode') == 'managed' and r.get('type') == 'kubernetes_config_map'
              and r.get('name') == 'worker_gateway' and not r.get('module')
              for i in r.get('instances', []) if not i.get('deposed')]
    require(len(owners) == 1, 'Interrupted gateway recovery needs one canonical authority ConfigMap')
    metadata = owners[0].get('metadata', [])
    require(isinstance(metadata, list) and len(metadata) == 1 and isinstance(metadata[0], dict)
            and metadata[0].get('name') == 'adp-worker-authority-config'
            and metadata[0].get('namespace') == 'adp-gateway'
            and isinstance(metadata[0].get('uid'), str) and metadata[0]['uid']
            and isinstance(owners[0].get('data'), dict)
            and all(owners[0].get('data', {}).get(key) == 'true' for key in (
                'AGENT_AUTHORITY_ENABLED', 'ADP_WORK_CLAIMS_ENABLED')),
            'Interrupted gateway recovery ConfigMap differs from the protected worker declaration')
    require(type(snapshot.get('serial')) is int and snapshot['serial'] >= 0,
            'Interrupted gateway recovery state serial is invalid')
    return {'state_lineage': snapshot['lineage'], 'state_serial': snapshot['serial'],
            'scaledjob_uid': record['scaledjob_uid'], 'configmap_uid': metadata[0]['uid'],
            'interrupted_source_sha': json.loads(annotations[INSTALLATION])['source_sha']}


def apply_gateway_recovery(directory, record, recovery):
    if recovery is not None:
        require(record.get('pause_started') is True, 'Pause and drain workers before gateway recovery')
        # The ordinary gateway saved plan retains its image and schedule hold.
        # Do not alter readiness, admission, customer-source or Product settings.
        overlay(directory, 'gateway', {'orchestration_agent_authority_enabled': True})
        record['gateway_authority_recovery'] = recovery


def close_task_intake(directory, record, webhook, gateway):
    owner = SimpleNamespace(ROOT=ROOT, identity=identity, snapshot=snapshot, workers=workers,
                            kube=kube, save=save, overlay=overlay)
    task = record['human_tasks']
    prior = internal_tasks.settings(webhook)
    # Legacy scheduled producers could persist accepted Tasks independently of
    # the old worker flags. A default-on upgrade of an existing request owner
    # must inspect durable work rather than infer absence from those flags.
    existing_requests = any(resource.get('mode') == 'managed' and not resource.get('module')
        and resource.get('type') == 'aws_dynamodb_table' and resource.get('name') == 'webhook_events'
        and resource.get('instances') for resource in webhook.get('resources', []))
    task['drain_required'] = (task.get('drain_required', False)
        or prior.get('task_api_worker_enabled', False) or prior.get(internal_tasks.READY, False)
        or (task.get('selected') and existing_requests)
        or task.get('phase') in ('admitting', 'ready', 'failed_admission_uncertain', 'draining'))
    task['close_in_progress'] = True
    if task['drain_required']:
        task['drain'] = {'status': 'pending'}
    save(directory, record)
    internal_task_close.close(owner, directory, record, webhook, gateway)
    task['close_in_progress'] = False
    record.pop('failure_disposition', None)
    save(directory, record)


def drain_after_task_close(directory, record):
    task = record.get('human_tasks', {})
    draining = task.get('selected') or task.get('drain_required')
    if draining:
        # A previous attempt can have set pause_started already. Keep consumers
        # available if an accepted queue has not drained after intake closed.
        prior = task.get('phase_before_drain', task['phase'])
        task.update(phase='draining', phase_before_drain=prior)
        save(directory, record)
    if task.get('drain_required'):
        sync_engine(record, '--quiesce')
        owner = SimpleNamespace(identity=identity, snapshot=snapshot, aws=aws, workers=workers, save=save)
        internal_tasks.drain(owner, directory, record)
    pause_and_drain(directory, record)
    if draining:
        task['phase'] = task.pop('phase_before_drain')
        save(directory, record)


def prepare(directory, account, region, environment, fresh=False, task_selection_file=None, gateway_selection_file=None):
    directory = Path(directory)
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    binding = {'schema': 1, 'mode': 'automatic-installation', 'account': account, 'region': region,
               'environment': environment, 'source_sha': workers.command('git', '-C', str(ROOT), 'rev-parse', 'HEAD').strip()}
    if (directory / 'worker-installation.json').exists():
        record = read(directory)
        require(all(record.get(k) == v for k, v in binding.items()), 'Worker installation target or source changed')
        identity(record)
        # Resume incomplete preparation and re-establish the retained pause;
        # never reinterpret our own pause as a new operator maintenance choice.
        if record.get('scaledjob_uid'):
            # A same-source resume may have applied webhook configuration after
            # its old preflight snapshot. Read its original backend again.
            current = snapshot(directory, record)
            recovery = gateway_recovery(current, workers.scaledjob(), record)
            close_task_intake(directory, record, current, snapshot(directory, record, 'gateway'))
            drain_after_task_close(directory, record)
            apply_gateway_recovery(directory, record, recovery)
        overlay(directory, 'webhook-ingress', {'agent_worker_admission_paused': True,
                                               'agent_legacy_upgrade_role_arn': ''})
        overlay(directory, 'platform', {'agent_legacy_worker_admin_retired': True,
                                         'agent_authority_legacy_workers_drained': True})
        record['phase'] = 'prepared'
        save(directory, record)
        return record
    record = dict(binding, phase='preparing', fresh=fresh, initial_mode='fresh' if fresh else None)
    identity(record)
    recovery = None
    original, gateway = {}, {}
    if not fresh:
        original = json.loads((directory / 'webhook-ingress-preflight.tfstate').read_text())
        live = workers.scaledjob()
        record.update(state_lineage=original['lineage'], original_state_serial=original['serial'],
                      scaledjob_uid=live['metadata']['uid'], initial_mode=initial_mode(original, live),
                      customer_source_enabled=workers.state.output(original, 'release_configuration', {}).get(
                          'agent_task_source_isolation_confirmed', False))
        require(type(record['customer_source_enabled']) is bool, 'Invalid retained customer-source selection')
        recovery = gateway_recovery(original, live, record)
        gateway_path = directory / 'gateway-before.tfstate'
        gateway = json.loads(gateway_path.read_text()) if gateway_path.exists() else snapshot(directory, record, 'gateway')
    # Full installation includes live controls, independently of explanations.
    # A retained disable or deliberate maintenance pause remains authoritative.
    selected_control = agent_control_inputs.choose(
        internal_tasks.settings(original).get(agent_control_inputs.WORKER),
        internal_tasks.explicit_selection(task_selection_file, agent_control_inputs.WORKER),
        maintenance=record['initial_mode'] == 'maintenance')
    overlay(directory, 'webhook-ingress', {agent_control_inputs.WORKER: selected_control})
    record['agent_control_enabled'] = selected_control
    internal_tasks.select(overlay, directory, record, original, gateway,
                          internal_tasks.explicit_selection(task_selection_file),
                          internal_tasks.explicit_selection(gateway_selection_file, 'persona_model_probe_destination_enabled'))
    save(directory, record)
    close_task_intake(directory, record, original, gateway)
    if not fresh:
        drain_after_task_close(directory, record)
        apply_gateway_recovery(directory, record, recovery)
    overlay(directory, 'webhook-ingress', {'agent_worker_admission_paused': True, 'agent_legacy_upgrade_role_arn': ''})
    # This is the canonical owner of old EKS access. Any actual owned grant is
    # removed by its normal saved plan, never by this helper's Kubernetes calls.
    overlay(directory, 'platform', {'agent_legacy_worker_admin_retired': True,
                                     'agent_authority_legacy_workers_drained': True})
    record['phase'] = 'prepared'
    save(directory, record)
    return record


def image(record, reference, repository):
    require(re.fullmatch(rf"{record['account']}\.dkr\.ecr\.{re.escape(record['region'])}\.amazonaws\.com/{repository}@sha256:[0-9a-f]{{64}}", reference),
            'Worker installation requires immutable target-account images')
    digest = reference.split('@')[1]
    found = aws(record['region'], 'ecr', 'describe-images', '--repository-name', repository,
                '--image-ids', f'imageDigest={digest}')['imageDetails']
    require(len(found) == 1 and found[0].get('imageDigest') == digest, 'Installed immutable image is unavailable')


def configure(directory, worker_image, gateway_image):
    record = read(directory)
    identity(record)
    for key, value, repository in [('worker_image', worker_image, 'adp-agent-runtime'), ('gateway_image', gateway_image, 'adp-gateway')]:
        require(not record.get(key) or record[key] == value, 'Worker installation image changed during resume')
        image(record, value, repository)
        record[key] = value
    current = snapshot(directory, record)
    job = workers.scaledjob()
    require(job['metadata'].get('annotations', {}).get(PAUSE) == 'true', 'Worker preparation lost its pause')
    require(not record.get('scaledjob_uid') or record['scaledjob_uid'] == job['metadata']['uid'], 'Worker object was replaced')
    record.update(state_lineage=current['lineage'], scaledjob_uid=job['metadata']['uid'])
    save(directory, record)
    if not record.get('pause_started'):
        pause_and_drain(directory, record)
    workers.check_drained()
    workers.check_queue(record)
    import boto3
    worker_marker.initialize(boto3.client('secretsmanager', region_name=record['region']), directory, current,
                             record['account'], record['region'], record['environment'])
    # Normal GitHub work does not need customer-role sessions. Preserve an
    # already selected source capability; never enable it for basic readiness.
    overlay(directory, 'webhook-ingress', {
        'agent_authority_prepared': True, 'agent_authority_enabled': True,
        'agent_authority_runtime_ready': False, 'agent_authority_legacy_workers_drained': True,
        'agent_legacy_worker_admin_retired': True, 'agent_worker_admission_paused': True,
        'shared_worker_continuation_enabled': False,
        'agent_task_source_isolation_confirmed': record.get('customer_source_enabled', False),
        'agent_image': worker_image, 'agent_authority_worker_image_digests': [worker_image.split('@')[1]],
    })
    record['phase'] = 'configured'
    save(directory, record)


def pin_image(directory, worker_image):
    record = read(directory)
    require(not record.get('worker_image') or record['worker_image'] == worker_image, 'Worker image changed during installation')
    image(record, worker_image, 'adp-agent-runtime')
    record['worker_image'] = worker_image
    overlay(directory, 'webhook-ingress', {'agent_image': worker_image,
                                          'agent_authority_worker_image_digests': [worker_image.split('@')[1]]})
    save(directory, record)


def tick(directory):
    record = read(directory)
    require(record['phase'] in ('configured', 'verified', 'admitting', 'ready', 'maintenance'), 'Configure workers before engine wiring')
    overlay(directory, 'gateway', {'orchestration_agent_authority_enabled': True})


def verify_iam(record, current):
    """Compare real role identities/policies with their canonical applied owner."""
    for name in ('agent_authority_worker', 'agent_scaledjob'):
        rows = [a for r, a in workers.state.resources(current, 'aws_iam_role') if r['name'] == name]
        require(len(rows) == 1, 'Worker IAM role has no unique canonical owner')
        owned = rows[0]
        live = aws(record['region'], 'iam', 'get-role', '--role-name', owned['name'])['Role']
        require(live.get('Arn') == owned['arn'] and live.get('RoleId') == owned['unique_id']
                and live.get('AssumeRolePolicyDocument') == json.loads(owned['assume_role_policy'])
                and live.get('PermissionsBoundary', {}).get('PermissionsBoundaryArn') == owned.get('permissions_boundary')
                and owned.get('permissions_boundary'), 'Worker IAM identity/trust/boundary differs from canonical state')
        require(not aws(record['region'], 'iam', 'list-attached-role-policies', '--role-name', owned['name'])['AttachedPolicies'],
                'Worker role still has external managed policy attachments')
        policies = [a for _, a in workers.state.resources(current, 'aws_iam_role_policy') if a.get('role') == owned['name']]
        live_names = aws(record['region'], 'iam', 'list-role-policies', '--role-name', owned['name'])['PolicyNames']
        require(sorted(live_names) == sorted(p['name'] for p in policies), 'Worker role has unmanaged inline permissions')
        for policy in policies:
            actual = aws(record['region'], 'iam', 'get-role-policy', '--role-name', owned['name'], '--policy-name', policy['name'])
            require(actual['PolicyDocument'] == json.loads(policy['policy']), 'Worker inline policy differs from its canonical owner')
        boundary = owned['permissions_boundary']
        versions = aws(record['region'], 'iam', 'get-policy', '--policy-arn', boundary)['Policy']
        actual = aws(record['region'], 'iam', 'get-policy-version', '--policy-arn', boundary,
                     '--version-id', versions['DefaultVersionId'])['PolicyVersion']['Document']
        documents = [a for _, a in workers.state.resources(current, 'aws_iam_policy') if a.get('arn') == boundary]
        require(len(documents) == 1 and actual == json.loads(documents[0]['policy']), 'Worker boundary differs from applied policy')


def verify_cluster_access(record):
    # Basic startup retires only this platform's old worker grants. Cross-account
    # customer-source sessions remain disabled unless separately configured.
    import yaml
    cluster = f"adp-{record['environment']}-eks-cluster"
    roles = {f"arn:aws:iam::{record['account']}:role/adp-{record['environment']}-{suffix}"
             for suffix in ('agent-scaledjob-role', 'agent-authority-worker-role')}
    description = aws(record['region'], 'eks', 'describe-cluster', '--name', cluster)['cluster']
    require(description.get('arn') == f"arn:aws:eks:{record['region']}:{record['account']}:cluster/{cluster}",
            'Worker access check reached another cluster')
    mode = description.get('accessConfig', {}).get('authenticationMode')
    require(mode in ('API', 'API_AND_CONFIG_MAP'), 'Worker cluster needs canonical EKS access migration')
    entries = aws(record['region'], 'eks', 'list-access-entries', '--cluster-name', cluster)['accessEntries']
    require(not roles.intersection(entries), 'Worker role retains EKS API access; reconcile the owning platform plan')
    if mode == 'API_AND_CONFIG_MAP':
        data = kube('get', 'configmap', 'aws-auth', '-n', 'kube-system')['data']
        mappings = yaml.safe_load(data.get('mapRoles', '[]')) or []
        accounts = yaml.safe_load(data.get('mapAccounts', '[]')) or []
        require(not roles.intersection(row.get('rolearn') for row in mappings)
                and record['account'] not in {str(a) for a in accounts},
                'Worker retains legacy Kubernetes access; reconcile its canonical owner')


def verify(directory):
    record = read(directory)
    identity(record)
    require(record['phase'] in ('configured', 'verified', 'admitting', 'failed_paused'), 'Workers are not configured for readiness checks')
    current = snapshot(directory, record)
    workers.check_drained()
    workers.check_queue(record)
    job = workers.scaledjob()
    require(job['metadata']['uid'] == record['scaledjob_uid'] and job['metadata'].get('annotations', {}).get(PAUSE) == 'true',
            'Worker admission must remain paused during readiness checks')
    spec = job['spec']['jobTargetRef']['template']['spec']
    fragment = json.loads((ROOT / 'modules/agent-factory/webhook-ingress/infra/protected-worker-pod.json').read_text())
    container = next(c for c in spec['containers'] if c['name'] == 'agent-worker')
    require(spec['serviceAccountName'] == fragment['serviceAccountName'] and container['image'] == record['worker_image'],
            'Worker template does not select its protected identity and immutable image')
    for key in ('env', 'volumeMounts'):
        require(all(value in container.get(key, []) for value in fragment['container'][key]), 'Worker workload identity projection is incomplete')
    require(all(value in spec.get('volumes', []) for value in fragment['volumes']), 'Worker token/key volumes are incomplete')
    verify_iam(record, current)
    verify_cluster_access(record)
    account, environment = record['account'], record['environment']
    role = f'arn:aws:iam::{account}:role/adp-{environment}-agent-authority-worker-role'
    sa = kube('get', 'serviceaccount', fragment['serviceAccountName'], '-n', 'adp-agents')
    require(sa['metadata'].get('annotations', {}).get('eks.amazonaws.com/role-arn') == role, 'Protected service account role is incorrect')
    config = kube('get', 'configmap', 'adp-worker-authority-config', '-n', 'adp-gateway')['data']
    require(all(config.get(k) == 'true' for k in ('AGENT_AUTHORITY_ENABLED', 'ADP_RUN_TASKS_ENABLED', 'ADP_WORK_CLAIMS_ENABLED'))
            and config.get('AGENT_WORKER_IMAGE_DIGESTS') == record['worker_image'].split('@')[1]
            and config.get('AGENT_TASK_SOURCE_ISOLATION_CONFIRMED') == str(record.get('customer_source_enabled', False)).lower(),
            'Gateway worker authority configuration is incomplete')
    # The server process validates real signing material and the default task
    # verifier without creating a run, granting a fake human, or contacting SCM.
    code = """import os
from src.agentauth.routes import get_agent_runtime
from src.agentauth.task_agent_runtime import get_task_agent_runtime
from cryptography.hazmat.primitives.serialization import load_pem_private_key
assert os.environ.get('AGENT_AUTHORITY_ENABLED') == 'true'
assert get_task_agent_runtime() is get_agent_runtime()
key = load_pem_private_key(os.environ['AGENT_CONTROL_ENVELOPE_SIGNING_KEY'].encode(), None)
message = b'adp-installation-signing-readiness'
key.public_key().verify(key.sign(message), message)
assert len(os.environ['AGENT_RUN_CREDENTIAL_KEY']) >= 32
assert len(os.environ['ADP_MARKER_SIGNING_KEY']) >= 32
print('worker runtime and signing ready')
"""
    workers.command('kubectl', 'exec', 'deployment/bedrockgateway', '-n', 'adp-gateway', '-c', 'bedrockgateway', '--', 'python', '-c', code)
    sync_engine(record, '--verify-only', '--image', record['gateway_image'])
    flags = aws(record['region'], 'lambda', 'get-function-configuration', '--function-name',
                f'adp-{environment}-orchestration-tick')['Environment']['Variables']
    require(all(flags.get(k) == 'true' for k in ('AGENT_AUTHORITY_ENABLED', 'ADP_WORK_CLAIMS_ENABLED')), 'Gateway/tick worker authority differs')
    record['checks'] = ['canonical_state', 'queue_drained', 'protected_identity', 'immutable_images', 'workload_token',
                        'iam_boundary_and_retirement', 'gateway_runtime_and_signing', 'gateway_tick_parity']
    record['phase'] = 'verified'
    save(directory, record)


def admit(directory):
    verify(directory)
    record = read(directory)
    paused = record['initial_mode'] == 'maintenance'
    overlay(directory, 'webhook-ingress', {'agent_authority_runtime_ready': True, 'agent_worker_admission_paused': paused})
    record['phase'] = 'admitting'
    save(directory, record)


def complete(directory):
    record = read(directory)
    require(record['phase'] in ('admitting', 'ready', 'maintenance'), 'Workers were not checked before admission')
    identity(record)
    current = snapshot(directory, record)
    configured = workers.state.output(current, 'release_configuration', {})
    require(configured.get('agent_authority_runtime_ready') is True and configured.get('agent_authority_enabled') is True,
            'Canonical state does not contain verified worker readiness')
    maintenance = record['initial_mode'] == 'maintenance'
    deadline = time.monotonic() + 180
    while True:
        job = workers.scaledjob()
        require(job['metadata']['uid'] == record['scaledjob_uid'], 'Worker object changed during admission')
        annotations = {k: v for k, v in job['metadata'].get('annotations', {}).items() if k.startswith('autoscaling.keda.sh/paused')}
        require(annotations == ({PAUSE: 'true'} if maintenance else {}), 'Worker admission changed outside the canonical apply')
        conditions = job.get('status', {}).get('conditions', [])
        if maintenance or (any(c.get('type') == 'Ready' and c.get('status') == 'True' for c in conditions)
                           and not any(c.get('type') == 'Paused' and c.get('status') == 'True' for c in conditions)):
            break
        require(time.monotonic() < deadline, 'KEDA has not enabled ready worker admission')
        time.sleep(5)
    record['phase'] = 'maintenance' if maintenance else 'ready'
    if INSTALLATION in job['metadata'].get('annotations', {}):
        annotations = dict(job['metadata']['annotations'])
        del annotations[INSTALLATION]
        kube('patch', 'scaledjob', 'agent-scaledjob', '-n', 'adp-agents', '--type=json', '-p', json.dumps([
            {'op': 'test', 'path': '/metadata/resourceVersion', 'value': job['metadata']['resourceVersion']},
            {'op': 'add', 'path': '/metadata/annotations', 'value': annotations}]))
    save(directory, record)
    print('Worker runtime ready; existing operator pause preserved' if maintenance else 'Protected agents ready')


def fail_closed(directory):
    if not (Path(directory) / 'worker-installation.json').exists():
        return
    record = read(directory)
    if not record.get('pause_started'):
        return
    identity(record)
    task = record.get('human_tasks', {})
    if (task.get('phase') in ('admitting', 'ready', 'failed_admission_uncertain', 'draining')
            or task.get('close_in_progress') or (task.get('drain_required') and task.get('drain', {}).get('status') != 'drained')):
        # An admission apply can succeed before its readback fails. Do not
        # strand accepted Tasks by removing their already-verified consumers.
        if record['human_tasks']['phase'] != 'draining':
            record['human_tasks']['phase'] = 'failed_admission_uncertain'
        record['failure_disposition'] = 'retain_compatible_consumers_pending_original_owner_admission_close'
        save(directory, record)
        print('Internal Task admission or drain needs reconciliation; compatible consumers retained. Resume the original owner.', file=sys.stderr)
        return
    job = workers.scaledjob()
    require(job['metadata']['uid'] == record['scaledjob_uid'], 'Cannot pause an externally replaced worker object')
    kube('patch', 'scaledjob', 'agent-scaledjob', '-n', 'adp-agents', '--type=json', '-p', json.dumps([
        {'op': 'test', 'path': '/metadata/resourceVersion', 'value': job['metadata']['resourceVersion']},
        {'op': 'add', 'path': '/metadata/annotations', 'value': pause_annotations(job, record)}]))
    sync_engine(record, '--quiesce')
    overlay(directory, 'webhook-ingress', {'agent_worker_admission_paused': True, 'agent_authority_runtime_ready': False})
    record['phase'] = 'failed_paused'
    save(directory, record)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('stage', choices=('prepare', 'pin-image', 'configure', 'tick', 'verify', 'admit', 'complete', 'fail_closed'))
    parser.add_argument('--directory', type=Path, required=True)
    for option in ('account', 'region', 'environment', 'worker-image', 'gateway-image'):
        parser.add_argument('--' + option)
    parser.add_argument('--task-selection-file', type=Path)
    parser.add_argument('--gateway-selection-file', type=Path)
    parser.add_argument('--fresh', action='store_true')
    args = parser.parse_args()
    try:
        if args.stage == 'prepare':
            prepare(args.directory, args.account, args.region, args.environment, args.fresh,
                    args.task_selection_file, args.gateway_selection_file)
        elif args.stage == 'configure':
            configure(args.directory, args.worker_image, args.gateway_image)
        elif args.stage == 'pin-image':
            pin_image(args.directory, args.worker_image)
        else:
            globals()[args.stage](args.directory)
    except (ValueError, KeyError, OSError, TypeError, StopIteration, subprocess.SubprocessError) as error:
        raise SystemExit('Worker installation incomplete: ' + str(error))
