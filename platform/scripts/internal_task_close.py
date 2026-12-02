"""Close installer-owned human Task intake before pausing compatible workers.

Called only by the normal installer. Every attempt uses a fresh, guarded plan
in the original webhook backend; an uncertain apply never permits worker pause.
"""
import copy
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
import time
from datetime import UTC, datetime

READY = 'internal_human_tasks_admission_ready'
FLAGS = ('ADP_TASK_API_ADMISSION_ENABLED',)
CONFIG = 'kubernetes_config_map.worker_gateway[0]'
ROLLOUT = 'terraform_data.worker_gateway_rollout[0]'
UNCERTAIN = {'admitting', 'ready', 'failed_admission_uncertain'}


def require(condition, message):
    if not condition:
        raise ValueError(message)


def digest(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def write(path, value):
    path = Path(path)
    with open(path, 'x', opener=lambda p, f: os.open(p, f, 0o600)) as stream:
        json.dump(value, stream, indent=2)
        stream.write('\n')


def settings(state):
    value = state.get('outputs', {}).get('release_configuration', {}).get('value', {})
    require(isinstance(value, dict), 'Invalid original Task configuration')
    return value


def owned(state, kind, name, *, required=True):
    rows = [instance['attributes'] for resource in state.get('resources', [])
            if resource.get('mode') == 'managed' and not resource.get('module')
            and resource.get('type') == kind and resource.get('name') == name
            for instance in resource.get('instances', []) if not instance.get('deposed')]
    require(len(rows) == 1 or (not required and not rows), 'Missing or ambiguous original Task admission owner')
    return rows[0] if rows else None


def stable_metadata(value):
    require(isinstance(value, list) and len(value) == 1, 'Invalid owned ConfigMap metadata')
    return {key: item for key, item in value[0].items() if key not in {'resource_version', 'generation'}}


def config_hash(data):
    # Terraform jsonencode uses Go's HTML escaping in its sorted compact JSON.
    encoded = json.dumps(data, sort_keys=True, separators=(',', ':'), ensure_ascii=False)
    for before, after in (('<', r'\u003c'), ('>', r'\u003e'), ('&', r'\u0026'), ('\u2028', r'\u2028'), ('\u2029', r'\u2029')):
        encoded = encoded.replace(before, after)
    return hashlib.sha256(encoded.encode()).hexdigest()


def triggers(value):
    value = value.get('triggers_replace')
    return value.get('value') if isinstance(value, dict) and set(value) == {'type', 'value'} else value


def validate_plan(plan, *, original, live_data, rollout_sha):
    """Close new intake while preserving accepted Tasks' human authorization."""
    require(not plan.get('errored') and not plan.get('deferred_changes'), 'Incomplete admission-close plan')
    config = owned(original, 'kubernetes_config_map', 'worker_gateway')
    carrier = owned(original, 'terraform_data', 'worker_gateway_rollout')
    expected = dict(live_data, **dict.fromkeys(FLAGS, 'false'))
    old_triggers = triggers(carrier)
    require(isinstance(old_triggers, dict) and set(old_triggers) == {'configuration', 'marker_version', 'rollout_script'},
            'Unexpected original gateway rollout carrier')
    seen, changes = set(), []
    for row in plan.get('resource_changes', []):
        address, change = row['address'], row['change']
        require(address not in seen, 'Duplicate admission-close plan resource')
        seen.add(address)
        require(not change.get('importing') and not row.get('previous_address'), 'Admission close cannot import or move resources')
        actions = change['actions']
        if row.get('mode') == 'data':
            require(actions in (['read'], ['no-op']), 'Unexpected data-source mutation')
            continue
        if actions == ['no-op'] and address not in (CONFIG, ROLLOUT):
            continue
        require(address in (CONFIG, ROLLOUT), 'Admission close changes an unrelated resource: ' + address)
        before, after = change.get('before'), change.get('after')
        require(isinstance(before, dict) and isinstance(after, dict), 'Admission close cannot create or remove an owner')
        if address == CONFIG:
            require(row['type'] == 'kubernetes_config_map' and actions in (['no-op'], ['update']), 'ConfigMap must retain its identity')
            require(before.get('data') == live_data and after.get('data') == expected
                    and stable_metadata(before['metadata']) == stable_metadata(config['metadata'])
                    and stable_metadata(after['metadata']) == stable_metadata(before['metadata']),
                    'Admission-close ConfigMap differs beyond the intake flag')
            for key in set(before) | set(after):
                if key not in {'data', 'metadata'}:
                    require(before.get(key) == after.get(key), 'Admission close changes another ConfigMap field')
            require(not change.get('after_unknown', {}).get('data'), 'Admission flags must be fully known')
        else:
            # terraform_data has no remote object. Source validation separately
            # excludes any destroy provisioner before its replacement is allowed.
            require(row['type'] == 'terraform_data' and actions in (['no-op'], ['delete', 'create'], ['create', 'delete']),
                    'Unexpected gateway rollout action')
            require(before.get('id') == carrier.get('id') and triggers(before) == old_triggers,
                    'Gateway rollout carrier changed outside its owner')
            require(triggers(after) == {'configuration': config_hash(expected), 'marker_version': old_triggers['marker_version'],
                                       'rollout_script': rollout_sha}, 'Gateway restart changes signing identity or configuration')
            require(before.get('input') == after.get('input'), 'Gateway rollout input changed')
        if actions != ['no-op']:
            changes.append({'address': address, 'actions': actions})
    require({CONFIG, ROLLOUT} <= seen, 'Admission close did not inspect both original owners')
    variables = plan.get('variables', {})
    require(variables.get(READY, {}).get('value') is False, 'Admission-close plan does not close internal intake')
    return changes


def validate_output_refresh(plan, *, original):
    """Reconcile only the retained intake setting, without adopting resource drift."""
    require(not plan.get('errored') and plan.get('complete', True) is not False
            and not plan.get('deferred_changes'), 'Incomplete admission-close output plan')
    require(all(check.get('status') == 'pass' for check in plan.get('checks', [])),
            'Admission-close output plan has unresolved checks')
    require(not plan.get('resource_changes') and not plan.get('resource_drift'),
            'Admission-close output reconciliation cannot change or refresh resource drift')
    require(plan.get('variables', {}).get(READY, {}).get('value') is False,
            'Admission-close output plan does not retain closed intake')
    outputs = plan.get('output_changes', {})
    require('release_configuration' in outputs, 'Admission-close output plan omits retained configuration')
    before = settings(original)
    for name, change in outputs.items():
        require(not change.get('after_unknown'), 'Admission-close output values must be fully known')
        if name == 'release_configuration':
            require(change.get('actions') == ['update'] and change.get('before') == before
                    and change.get('after') == dict(before, **{READY: False}),
                    'Admission-close output plan changes unrelated retained configuration')
        else:
            require(change.get('actions') == ['no-op'] and change.get('before') == change.get('after'),
                    'Admission-close output plan changes another output: ' + name)


def verify_closed_owner(updated, *, original, expected_data, metadata):
    actual = owned(updated, 'kubernetes_config_map', 'worker_gateway')
    require(updated['lineage'] == original['lineage'] and actual['data'] == expected_data
            and stable_metadata(actual['metadata']) == metadata,
            'Original webhook backend does not confirm the owned admission configuration')


def source_fence(owner, record):
    owner.identity(record)
    infra = Path(owner.ROOT) / 'modules/agent-factory/webhook-ingress/infra'
    script = infra.parent / 'scripts/rollout-worker-gateway.sh'
    config = infra / 'worker-gateway-config.tf'
    owner.workers.command('git', '-C', str(owner.ROOT), 'diff', '--exit-code', 'HEAD', '--',
                          str(infra), str(script), str(Path(__file__).resolve()))
    text = config.read_text()
    # This is the reviewed built-in restart carrier, never an arbitrary resource
    # with a deletion hook. Its source hash is fenced again immediately at apply.
    require(len(re.findall(r'resource\s+"terraform_data"\s+"worker_gateway_rollout"', text)) == 1
            and not re.search(r'\bwhen\s*=\s*"?destroy\b', text)
            and text.count('provisioner "local-exec"') == 1
            and 'command = "bash \\"${path.module}/../scripts/rollout-worker-gateway.sh\\""' in text,
            'Gateway restart carrier is not the canonical create-only provisioner')
    return {'config': digest(config), 'rollout': digest(script), 'helper': digest(__file__)}


def deployment_spec(deployment):
    result = copy.deepcopy(deployment['spec'])
    result.get('template', {}).get('metadata', {}).get('annotations', {}).pop('kubectl.kubernetes.io/restartedAt', None)
    return result


def retained_worker_image(record, configured, baseline):
    """Use the serving worker, never the environment file's release image."""
    containers = baseline['consumer']['spec']['jobTargetRef']['template']['spec']['containers']
    matches = [container.get('image', '') for container in containers if container.get('name') == 'agent-worker']
    require(len(matches) == 1 and re.fullmatch(
        rf"{record['account']}\.dkr\.ecr\.{re.escape(record['region'])}\.amazonaws\.com/adp-agent-runtime@sha256:[0-9a-f]{{64}}",
        matches[0]), 'Admission close needs the immutable installed worker image')
    require(matches[0].split('@')[1] in configured.get('agent_authority_worker_image_digests', []),
            'Installed worker image differs from its original release binding')
    return matches[0]


def verify_pod_owner(owner, pod, deployment_uid, replicasets):
    refs = [item for item in pod['metadata'].get('ownerReferences', []) if item.get('controller')]
    require(len(refs) == 1 and refs[0].get('kind') == 'ReplicaSet', 'Gateway pod has no unique ReplicaSet owner')
    reference = refs[0]
    if reference['uid'] not in replicasets:
        replicasets[reference['uid']] = owner.kube('get', 'replicaset', reference['name'], '-n', 'adp-gateway')
    replicaset = replicasets[reference['uid']]
    parents = [item for item in replicaset['metadata'].get('ownerReferences', []) if item.get('controller')]
    require(replicaset['metadata']['uid'] == reference['uid'] and len(parents) == 1
            and parents[0].get('kind') == 'Deployment' and parents[0].get('uid') == deployment_uid,
            'Gateway pod is not owned by the retained Deployment')


def wait_terminating(owner, baseline):
    """Old terminating pods can still finish admission requests; never delete them."""
    deadline = time.monotonic() + 300
    while True:
        deployment = owner.kube('get', 'deployment', 'bedrockgateway', '-n', 'adp-gateway')
        require(deployment['metadata']['uid'] == baseline['gateway_uid']
                and deployment_spec(deployment) == baseline['gateway_spec'],
                'Gateway identity changed while waiting for old admission requests')
        selector = ','.join(key + '=' + value for key, value in sorted(deployment['spec']['selector']['matchLabels'].items()))
        pods = owner.kube('get', 'pods', '-n', 'adp-gateway', '-l', selector)['items']
        terminating = [pod for pod in pods if pod['metadata'].get('deletionTimestamp')]
        if not terminating:
            return
        replicasets = {}
        for pod in terminating:
            verify_pod_owner(owner, pod, baseline['gateway_uid'], replicasets)
        require(time.monotonic() < deadline, 'Old gateway admission replicas did not terminate; consumers retained')
        time.sleep(5)


def runtime(owner, record, keys):
    """Read public workload/configuration facts and selected non-secret env keys."""
    job = owner.workers.scaledjob()
    require(job['metadata']['uid'] == record['scaledjob_uid'], 'Compatible consumer identity changed')
    deployment = owner.kube('get', 'deployment', 'bedrockgateway', '-n', 'adp-gateway')
    count = deployment['spec']['replicas']
    status = deployment['status']
    require(count > 0 and status.get('observedGeneration', 0) >= deployment['metadata']['generation']
            and all(status.get(key) == count for key in ('replicas', 'updatedReplicas', 'readyReplicas', 'availableReplicas')),
            'Gateway must finish its current rollout before closing Task admission')
    containers = [item for item in deployment['spec']['template']['spec']['containers'] if item['name'] == 'bedrockgateway']
    require(len(containers) == 1 and re.fullmatch(
        rf"{record['account']}\.dkr\.ecr\.{re.escape(record['region'])}\.amazonaws\.com/adp-gateway@sha256:[0-9a-f]{{64}}",
        containers[0]['image']), 'Gateway image must remain immutable in the target account')
    selector = ','.join(key + '=' + value for key, value in sorted(deployment['spec']['selector']['matchLabels'].items()))
    pods = owner.kube('get', 'pods', '-n', 'adp-gateway', '-l', selector)['items']
    require(not any(pod['metadata'].get('deletionTimestamp') for pod in pods), 'Gateway still has terminating admission replicas')
    require(len(pods) == count, 'Gateway still has mixed rollout replicas')
    values = []
    code = "import json,os;print(json.dumps({k:os.environ.get(k,'false') if k in %r else os.environ.get(k) for k in %r}))" % (FLAGS, sorted(keys))
    replicasets = {}
    for pod in pods:
        verify_pod_owner(owner, pod, deployment['metadata']['uid'], replicasets)
        states = [item for item in pod['status'].get('containerStatuses', []) if item['name'] == 'bedrockgateway']
        require(len(states) == 1 and states[0].get('ready') and states[0].get('imageID', '').endswith(containers[0]['image'].split('@')[1]),
                'Gateway pod does not serve the retained image')
        value = json.loads(owner.workers.command('kubectl', 'exec', pod['metadata']['name'], '-n', 'adp-gateway',
                                                '-c', 'bedrockgateway', '--', 'python', '-c', code))
        require(set(value) == set(keys) and all(value[name] in ('true', 'false') for name in FLAGS), 'Gateway intake readback unavailable')
        values.append(value)
    unchanged = [{key: value for key, value in row.items() if key not in FLAGS} for row in values]
    require(all(value == unchanged[0] for value in unchanged), 'Gateway replicas disagree on retained configuration')
    return {'consumer': {'uid': job['metadata']['uid'], 'spec': job['spec'], 'annotations': job['metadata'].get('annotations', {})},
            'gateway_uid': deployment['metadata']['uid'], 'gateway_spec': deployment_spec(deployment),
            'gateway_image': containers[0]['image'], 'other_environment': unchanged[0],
            'admission': [{key: value[key] for key in FLAGS} for value in values]}


def run(command, *, cwd, env, log):
    result = subprocess.run(command, cwd=cwd, env=env, capture_output=True, text=True)
    with open(log, 'x', opener=lambda p, f: os.open(p, f, 0o600)) as stream:
        stream.write(result.stdout + result.stderr)
    require(result.returncode == 0, 'Canonical admission-close operation failed; inspect ' + str(log))
    return result.stdout


def close(owner, directory, record, webhook, gateway):
    """Called before every worker pause, including an uncertain-admission resume."""
    directory = Path(directory)
    task = record['human_tasks']
    require(type(task.get('selected')) is bool, 'Select internal Tasks before closing admission')
    if record.get('fresh') and not webhook:
        task['admission_close'] = {'status': 'not_installed'}
        owner.save(directory, record)
        return
    configured = settings(webhook)
    # Independent external/human rollout selections are not authority for this
    # installer to close or replace someone else's admission intent.
    require(not any(configured.get(name, False) for name in ('task_api_admission_enabled', 'task_api_human_enabled')),
            'Separately enabled Task admission must be reconciled by its existing owner before pausing workers')
    was_uncertain = task.get('phase') in UNCERTAIN or task.get('admission_close', {}).get('status') in ('applying', 'failed')
    config = owned(webhook, 'kubernetes_config_map', 'worker_gateway', required=False)
    if config is None and not configured.get(READY, False) and not was_uncertain:
        # Before the Task configuration owner exists there is no installed
        # internal intake to close. The caller has already validated these
        # original snapshots; do not invent a runtime dependency for first use.
        task['admission_close'] = {'status': 'not_installed'}
        owner.save(directory, record)
        return
    owner.identity(record)
    require(webhook.get('lineage') == record['state_lineage'] and gateway.get('lineage'), 'Original Task owner lineage changed')
    require(owner.snapshot(directory, record) == webhook and owner.snapshot(directory, record, 'gateway') == gateway,
            'Original Task owner snapshot changed before admission close')
    require(config is not None, 'Open Task intake has no installer-owned admission ConfigMap')
    before_data = config['data']
    metadata = stable_metadata(config['metadata'])
    require(metadata.get('name') == 'adp-worker-authority-config' and metadata.get('namespace') == 'adp-gateway' and metadata.get('uid'),
            'Unexpected original admission ConfigMap')
    live = owner.kube('get', 'configmap', metadata['name'], '-n', metadata['namespace'])
    require(live['metadata']['uid'] == metadata['uid']
            and {k: v for k, v in live['data'].items() if k not in FLAGS} == {k: v for k, v in before_data.items() if k not in FLAGS}
            and all(live['data'].get(name) in ('true', 'false') for name in FLAGS), 'Live admission configuration changed outside the owned flags')
    keys = set(before_data) | set(FLAGS)
    baseline = runtime(owner, record, keys)
    open_runtime = any(value[name] != 'false' for value in baseline['admission'] for name in FLAGS)
    needs_close = configured.get(READY, False) or was_uncertain or open_runtime or any(live['data'][name] != 'false' for name in FLAGS)
    if not needs_close:
        task['admission_close'] = {'status': 'already_closed', 'webhook_lineage': webhook['lineage'], 'webhook_serial': webhook['serial']}
        owner.save(directory, record)
        return
    require(configured.get(READY, False) or was_uncertain, 'Open Task intake has no installer-owned admission receipt')
    source = source_fence(owner, record)
    attempt = Path(tempfile.mkdtemp(prefix='internal-task-close-', dir=directory))
    write(attempt / 'webhook-before.json', webhook)
    write(attempt / 'gateway-before.json', gateway)
    write(attempt / 'runtime-before.json', baseline)
    retained = directory / 'webhook-ingress.tfvars.json'
    inputs = json.loads(retained.read_text()) if retained.exists() else {}
    inputs.update(configured)
    inputs.update({READY: False, 'aws_region': record['region'], 'environment': record['environment'],
                   'agent_image': retained_worker_image(record, configured, baseline)})
    write(attempt / 'close.tfvars.json', inputs)
    backend = {'bucket': 'adp-terraform-state-' + record['account'],
               'key': record['environment'] + '/modules/webhook-ingress/terraform.tfstate', 'region': record['region'],
               'encrypt': True, 'dynamodb_table': 'adp-terraform-locks'}
    write(attempt / 'backend.json', backend)
    task['admission_close'] = {'status': 'planning', 'directory': str(attempt), 'source_sha': record['source_sha'],
                               'webhook_lineage': webhook['lineage'], 'webhook_serial': webhook['serial']}
    owner.save(directory, record)
    infra = Path(owner.ROOT) / 'modules/agent-factory/webhook-ingress/infra'
    try:
        # Keep provider Unix sockets below their path limit; never reuse another
        # module's Terraform data directory or a previous saved plan.
        with tempfile.TemporaryDirectory(prefix='adp-task-close-', dir='/tmp') as temporary:
            env = {key: value for key, value in os.environ.items() if not key.startswith(('TF_VAR_', 'TF_CLI_ARGS'))}
            env.update(TMPDIR=temporary, TF_DATA_DIR=str(Path(temporary) / 'terraform'), TF_WORKSPACE='default',
                       AWS_REGION=record['region'], AWS_DEFAULT_REGION=record['region'])
            def command(args, name):
                return run(['terraform', *args], cwd=infra, env=env, log=attempt / (name + '.log'))
            command(['init', '-input=false', '-reconfigure', '-backend-config=' + str(attempt / 'backend.json')], 'init')
            pulled = json.loads(command(['state', 'pull'], 'state-before'))
            require(pulled['lineage'] == webhook['lineage'] and pulled['serial'] == webhook['serial'], 'Original webhook backend moved before close')
            plan = attempt / 'close.tfplan'
            command(['plan', '-input=false', '-lock-timeout=30s', '-out=' + str(plan),
                     '-var-file=' + str(Path(owner.ROOT) / 'environments' / record['environment'] / 'modules/webhook-ingress.tfvars'),
                     '-var-file=' + str(attempt / 'close.tfvars.json'), '-target=' + CONFIG, '-target=' + ROLLOUT,
                     '-replace=' + ROLLOUT], 'plan')
            plan.chmod(0o600)
            shown = json.loads(command(['show', '-json', str(plan)], 'show'))
            write(attempt / 'plan.json', shown)
            changes = validate_plan(shown, original=webhook, live_data=live['data'], rollout_sha=source['rollout'])
            plan_hash = digest(plan)
            require(source_fence(owner, record) == source, 'Admission-close source changed after planning')
            require(owner.snapshot(directory, record) == webhook and owner.snapshot(directory, record, 'gateway') == gateway,
                    'Original backend changed after admission-close plan')
            current = runtime(owner, record, keys)
            require(current == baseline, 'Runtime changed after admission-close plan')
            task['admission_close'].update(status='applying', plan_sha256=plan_hash, changes=changes)
            owner.save(directory, record)
            require(digest(plan) == plan_hash, 'Admission-close saved plan changed')
            command(['apply', '-input=false', '-lock-timeout=30s', str(plan)], 'apply')
            updated = owner.snapshot(directory, record)
            verify_closed_owner(updated, original=webhook,
                                expected_data=dict(live['data'], **dict.fromkeys(FLAGS, 'false')), metadata=metadata)
            expected_settings = dict(configured, **{READY: False})
            if settings(updated) != expected_settings:
                # release_configuration depends on the independent GitLab owner,
                # so the narrow close graph can leave this aggregate output stale.
                # A full refresh-only plan must change precisely that output, never
                # reconcile unrelated resources or use a broad normal apply.
                require(settings(updated) == configured, 'Retained configuration changed outside admission close')
                output_plan = attempt / 'close-output.tfplan'
                command(['plan', '-refresh-only', '-input=false', '-lock-timeout=30s', '-out=' + str(output_plan),
                         '-var-file=' + str(Path(owner.ROOT) / 'environments' / record['environment'] / 'modules/webhook-ingress.tfvars'),
                         '-var-file=' + str(attempt / 'close.tfvars.json')], 'output-plan')
                output_plan.chmod(0o600)
                output_shown = json.loads(command(['show', '-json', str(output_plan)], 'output-show'))
                write(attempt / 'output-plan.json', output_shown)
                validate_output_refresh(output_shown, original=updated)
                output_hash = digest(output_plan)
                require(source_fence(owner, record) == source, 'Admission-close source changed before output reconciliation')
                require(owner.snapshot(directory, record) == updated and owner.snapshot(directory, record, 'gateway') == gateway,
                        'Original backend changed after admission-close output plan')
                task['admission_close']['output_reconciliation'] = {'plan_sha256': output_hash, 'status': 'applying'}
                owner.save(directory, record)
                require(digest(output_plan) == output_hash, 'Admission-close output saved plan changed')
                command(['apply', '-input=false', '-lock-timeout=30s', str(output_plan)], 'output-apply')
                task['admission_close']['output_reconciliation']['status'] = 'applied'
        wait_terminating(owner, baseline)
        updated = owner.snapshot(directory, record)
        require(owner.snapshot(directory, record, 'gateway') == gateway, 'Unrelated gateway backend changed during admission close')
        verify_closed_owner(updated, original=webhook,
                            expected_data=dict(live['data'], **dict.fromkeys(FLAGS, 'false')), metadata=metadata)
        require(settings(updated) == dict(configured, **{READY: False}),
                'Original webhook backend does not confirm closed admission')
        after = runtime(owner, record, keys)
        require(all(value[name] == 'false' for value in after['admission'] for name in FLAGS)
                and all(after[name] == baseline[name] for name in ('consumer', 'gateway_uid', 'gateway_spec', 'gateway_image', 'other_environment')),
                'Task admission did not close on every retained gateway replica')
        write(attempt / 'runtime-after.json', after)
        write(attempt / 'webhook-after.json', updated)
        task['admission_close'].update(status='closed', webhook_serial_after=updated['serial'], verified_at=datetime.now(UTC).isoformat())
        if task.get('phase') in UNCERTAIN:
            task['phase'] = 'selected' if task['selected'] else 'held'
        owner.overlay(directory, 'webhook-ingress', {READY: False})
        owner.save(directory, record)
    except Exception:
        task['admission_close']['status'] = 'failed'
        task['phase'] = 'failed_admission_uncertain'
        owner.save(directory, record)
        raise
