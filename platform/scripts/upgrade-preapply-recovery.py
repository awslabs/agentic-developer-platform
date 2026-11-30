#!/usr/bin/env python3
"""Transfer a reviewed pre-apply context into a new canonical full update.

This is not partial-apply recovery. Original state must be byte-for-byte unchanged;
the new run still performs live preflight, worker preparation and fresh plans.
"""
import argparse
from contextlib import contextmanager
import fcntl
import hashlib
import importlib.util
import json
from pathlib import Path
import re
import shlex
import subprocess
import tempfile

SPEC = importlib.util.spec_from_file_location('recovery_checkpoints', Path(__file__).with_name('deploy-checkpoints.py'))
checkpoints = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(checkpoints)
MODULES = ('platform', 'gateway', 'webhook-ingress', 'agent-factory', 'agent-context')
SELECTORS = ('product-profile', 'product-onboarding')


def require(condition, message):
    if not condition:
        raise ValueError(message)


def digest(raw):
    return hashlib.sha256(raw).hexdigest()


def read_file(path):
    require(path.is_file() and not path.is_symlink(), 'Recovery evidence must be an original regular file')
    return path.read_bytes()


@contextmanager
def original_lock(checkpoint):
    # A previous installer must have exited, including its fail-closed trap.
    with Path(str(checkpoint) + '.lock').open('r') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ValueError('Original deployment is still running') from None
        yield


def bundle(checkpoint):
    files = {checkpoint: read_file(checkpoint)}
    original = json.loads(files[checkpoint])
    binding = original.get('binding', {})
    require(original.get('version') == 1 and original.get('status') in ('running', 'failed')
            and original.get('phases') == dict.fromkeys(checkpoints.PHASES, 'pending')
            and ('provisioning_started' not in original or original['provisioning_started'] is False),
            'Recovery requires an interrupted run with no recorded provisioning phase')
    require(re.fullmatch(r'[0-9]{12}', binding.get('account', ''))
            and re.fullmatch(r'[a-z0-9-]+', binding.get('region', ''))
            and binding.get('environment') in ('dev', 'staging', 'prod')
            and re.fullmatch(r'[0-9a-f]{40}', binding.get('source', ''))
            and all(re.fullmatch(r'[0-9a-f]{64}', binding.get(key, '')) for key in ('inputs', 'overrides')),
            'Original checkpoint binding is incomplete')
    options = binding.get('options', '').split(':')
    require(len(options) >= 5 and options[0] == 'true' and options[2:5] == ['false'] * 3,
            'Only a full update context can be recovered')
    require(checkpoint.parent.name == '.adp-deploy-checkpoints', 'Use the original canonical checkpoint')
    root = checkpoint.parent.parent
    source = subprocess.check_output(['git', '-C', str(root), 'rev-parse', 'HEAD'], text=True).strip()
    require(source == binding['source'], 'Original checkout source changed')
    require(not subprocess.check_output(['git', '-C', str(root), 'diff', 'HEAD', '--',
                '.', ':!environments', ':!*.tfvars', ':!.adp-deploy-state.json']),
            'Original deployment source has unreviewed edits')
    notes = original.get('notes', {})
    for selection in SELECTORS:
        receipt = Path(str(checkpoint) + '.' + selection + '.json')
        require(not receipt.exists() and not receipt.is_symlink() and selection + '-selection' not in notes,
                'Selection already ran; use normal recovery and reconcile its receipt')
    pointer = Path(str(checkpoint) + '.upgrade-path')
    files[pointer] = read_file(pointer)
    directory = Path(files[pointer].decode().strip())
    require(directory.is_absolute() and directory.is_dir() and not directory.is_symlink(),
            'Original upgrade path is unavailable')
    directory = directory.resolve()
    require(not (directory / 'worker-migration.json').exists()
            and not any(directory.rglob('*.tfplan')),
            'A migration or saved provisioning plan requires normal recovery')
    names = ['integration-before.json', 'engine-before.json', 'context.env', 'eks-access.json']
    names += [name + '.tfvars.json' for name in MODULES]
    names += [name + '-before.tfstate' for name in MODULES if (directory / (name + '-before.tfstate')).exists()]
    for name in names:
        files[directory / name] = read_file(directory / name)
    snapshot = json.loads(files[directory / 'integration-before.json'])
    require(snapshot.get('account') == binding['account'] and snapshot.get('environment') == binding['environment']
            and isinstance(snapshot.get('modules'), list) and len(set(snapshot['modules'])) == len(snapshot['modules'])
            and {'platform', 'gateway', 'webhook-ingress'} <= set(snapshot['modules']) <= set(MODULES),
            'Original integration snapshot differs from the checkpoint')
    for name in snapshot['modules']:
        require(directory / (name + '-before.tfstate') in files, 'Original module state is missing')
    for name in MODULES:
        values = json.loads(files[directory / (name + '.tfvars.json')])
        require(isinstance(values, dict) and values.get('environment') == binding['environment']
                and values.get('aws_region') == binding['region'], 'Preserved inputs belong to another target')
    engine = json.loads(files[directory / 'engine-before.json'])
    gateway = json.loads(files[directory / 'gateway.tfvars.json'])
    require(all(type(engine.get(key)) is bool for key in ('missing', 'desired_schedule_enabled', 'product_story_dispatch_enabled'))
            and gateway.get('orchestration_tick_schedule_enabled') is engine['desired_schedule_enabled']
            and gateway.get('orchestration_product_story_dispatch_enabled') is engine['product_story_dispatch_enabled'],
            'Original engine intent differs from its preserved inputs')
    context = {}
    for line in files[directory / 'context.env'].decode().splitlines():
        tokens = shlex.split(line)
        require(len(tokens) == 2 and tokens[0] == 'export' and '=' in tokens[1], 'Invalid original context')
        key, value = tokens[1].split('=', 1)
        require(key not in context, 'Duplicate original context setting')
        context[key] = value
    runtime = [name for name in snapshot['modules'] if name not in snapshot.get('preserved_image_builders', [])]
    require(set(context) == {'UPGRADE_MODULES', 'UPGRADE_BROKER_ENABLED', 'UPGRADE_NEEDS_EKS_ACCESS'}
            and context['UPGRADE_MODULES'] == ','.join(runtime)
            and context['UPGRADE_BROKER_ENABLED'] in ('true', 'false')
            and context['UPGRADE_NEEDS_EKS_ACCESS'] in ('true', 'false'), 'Original context scope is invalid')
    door = None
    if notes.get('worker-door-selection'):
        path = Path(notes['worker-door-selection'])
        files[path] = read_file(path)
        door = json.loads(files[path])
        require(door.get('selected') is True and all(door.get(k) == binding[k] for k in ('account', 'region', 'environment', 'source'))
                and re.fullmatch(r'[0-9a-f]{64}', door.get('state_sha256', ''))
                and isinstance(door.get('lineage'), str), 'Original worker Door selection is invalid')
    return original, directory, files, context, door


def fingerprint(files):
    return digest(json.dumps({str(path): digest(raw) for path, raw in files.items()}, sort_keys=True).encode())


def aws_json(region, *args):
    result = subprocess.run(['aws', *args, '--region', region, '--output', 'json'], capture_output=True, text=True)
    require(result.returncode == 0, f'Cannot read AWS {args[0]} {args[1]} for recovery')
    return json.loads(result.stdout)


def read_state(binding, name):
    key = binding['environment'] + '/' + ('platform' if name == 'platform' else 'modules/' + name) + '/terraform.tfstate'
    with tempfile.TemporaryDirectory(prefix='adp-recovery-state-') as temporary:
        path = Path(temporary) / 'state.json'
        aws_json(binding['region'], 's3api', 'get-object', '--bucket', 'adp-terraform-state-' + binding['account'],
                 '--expected-bucket-owner', binding['account'], '--key', key, str(path))
        return path.read_bytes()


def prepare(checkpoint, current_checkpoint, destination, *, identity=None, state_reader=None):
    original, directory, files, context, door = bundle(checkpoint)
    current = json.loads(read_file(current_checkpoint))
    binding = current.get('binding', {})
    require(checkpoint.resolve() != current_checkpoint.resolve() and destination.resolve() != directory
            and directory not in destination.resolve().parents,
            'Recovery requires a new checkpoint and context directory')
    require(current.get('provisioning_started') is False and current.get('phases') == dict.fromkeys(checkpoints.PHASES, 'pending')
            and current.get('status') == 'running', 'New run already started provisioning')
    require(all(binding.get(key) == original['binding'][key] for key in ('account', 'region', 'environment', 'options')),
            'New recovery target or selections differ from the original run')
    expected = dict(checkpoint=str(checkpoint.resolve()), sha256=fingerprint(files))
    require(binding.get('preapply_recovery') == expected, 'Original recovery evidence changed after checkpoint binding')
    require(not destination.is_symlink() and (not destination.exists() or not any(destination.iterdir())),
            'Recovery destination must be a new empty directory')
    observed = identity() if identity else aws_json(binding['region'], 'sts', 'get-caller-identity')
    require(observed.get('Account') == binding['account'], 'Recovery AWS account differs from the checkpoint')
    state_reader = state_reader or (lambda name: read_state(binding, name))
    checked = {}
    for name in MODULES:
        path = directory / (name + '-before.tfstate')
        if path not in files:
            continue
        current_raw = state_reader(name)
        require(current_raw == files[path], f'Original {name} backend changed; use normal partial-apply recovery')
        state = json.loads(current_raw)
        require(state.get('version') == 4 and isinstance(state.get('lineage'), str) and type(state.get('serial')) is int,
                'Original Terraform state metadata is incomplete')
        checked[name] = dict(sha256=digest(current_raw), lineage=state['lineage'], serial=state['serial'])
    if door:
        current_raw = state_reader('worker-door')
        state = json.loads(current_raw)
        require(digest(current_raw) == door['state_sha256'] and state.get('lineage') == door['lineage'],
                'Original worker Door backend changed')
        new_door = json.loads(read_file(Path(current.get('notes', {}).get('worker-door-selection', ''))))
        require(new_door.get('selected') is True and new_door.get('state_sha256') == door['state_sha256']
                and new_door.get('lineage') == door['lineage'], 'Fresh worker Door discovery changed')
        checked['worker-door'] = dict(sha256=digest(current_raw), lineage=state['lineage'], serial=state['serial'])
    destination.mkdir(parents=True, mode=0o700, exist_ok=True)
    destination.chmod(0o700)
    for path, raw in files.items():
        if path.parent != directory or path.name == 'context.env':
            continue
        target = destination / path.name
        with target.open('xb') as output:
            output.write(raw)
        target.chmod(0o600)
    # Never execute arbitrary shell from an earlier context or transfer worker
    # journals, selector receipts, Terraform plans, readiness or model proofs.
    target = destination / 'context.env'
    target.write_text(''.join(f'export {key}={shlex.quote(value)}\n' for key, value in context.items()))
    target.chmod(0o600)
    receipt = dict(schema=1, original_checkpoint=str(checkpoint), original_source=original['binding']['source'],
                   new_source=binding['source'], original_context=str(directory), recovery_fingerprint=expected['sha256'],
                   original_states=checked, copied_files={path.name: digest((destination / path.name).read_bytes())
                                                         for path in files if path.parent == directory},
                   legacy_phase_history='provisioning_started' not in original,
                   limitation='Unchanged state does not prove absence of unrecorded AWS side effects; live preflight and fresh plans remain required.')
    target = destination / 'preapply-recovery.json'
    target.write_text(json.dumps(receipt, indent=2) + '\n')
    target.chmod(0o600)
    return receipt


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=('fingerprint', 'prepare'))
    parser.add_argument('--checkpoint', required=True, type=Path)
    parser.add_argument('--current-checkpoint', type=Path)
    parser.add_argument('--directory', type=Path)
    args = parser.parse_args()
    try:
        with original_lock(args.checkpoint):
            if args.action == 'fingerprint':
                print(fingerprint(bundle(args.checkpoint)[2]))
            else:
                require(args.current_checkpoint is not None and args.directory is not None, 'New checkpoint and context are required')
                result = prepare(args.checkpoint, args.current_checkpoint, args.directory)
                print(f"Original backends reconciled ({len(result['original_states'])}); normal preflight and fresh plans remain required")
    except (ValueError, OSError, KeyError, TypeError, AttributeError, subprocess.CalledProcessError) as error:
        parser.exit(2, f'Pre-apply recovery error: {error}\n')


if __name__ == '__main__':
    main()
