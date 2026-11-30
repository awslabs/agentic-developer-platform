"""Exercise early selector resume and original-context recovery without cloud writes."""
import copy
import fcntl
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[3]
SCRIPTS = ROOT / 'platform/scripts'


def load(name, filename):
    spec = importlib.util.spec_from_file_location(name, SCRIPTS / filename)
    result = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(result)
    return result


checkpoints = load('preapply_checkpoints', 'deploy-checkpoints.py')
recovery = load('preapply_recovery', 'upgrade-preapply-recovery.py')


def save(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value) + '\n')


class SelectorResumeTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.path = Path(temporary.name)
        self.checkpoint = self.path / 'checkpoint.json'
        self.binding = dict(account='123456789012', region='us-east-1', environment='dev', source='a' * 40)
        checkpoints.initialize(self.checkpoint, self.binding)
        self.gateway = self.path / 'gateway.json'
        save(self.gateway, {'unrelated': 'preserved'})
        aws = self.path / 'aws'
        aws.write_text('''#!/usr/bin/env python3
import json, os, sys
assert sys.argv[1:3] == ["ssm", "get-parameters"]
name = sys.argv[sys.argv.index("--names") + 1]
print(json.dumps({"Parameters": [{"Name": name, "Type": "String", "Value": os.environ.get("LIVE_VALUE", "true") }]}))
''')
        aws.chmod(0o755)

    def run_selectors(self, **env):
        # Execute the actual canonical block, including both independent receipt
        # decisions and the real helpers; replace only the read-only AWS boundary.
        source = (SCRIPTS / 'deploy-all.sh').read_text()
        start = source.index('  PRODUCT_INPUT_ARGS=()')
        block = source[start:source.index('\nfi', start)]
        shell = '''set -euo pipefail
source "$SCRIPT_DIR/deploy-checkpoints.sh"
fail() { echo "$*" >&2; exit 1; }
UPDATE_MODE=true
RESUME=true
PRODUCT_PROFILE_MODE=""
PRODUCT_ONBOARDING_MODE=""
SKIP_FRONTEND=false
''' + block
        return subprocess.run(['bash', '-c', shell], capture_output=True, text=True, env=dict(
            os.environ, PATH=str(self.path) + os.pathsep + os.environ['PATH'],
            SCRIPT_DIR=str(SCRIPTS), UPGRADE_RUN_DIR=str(self.path),
            GATEWAY_UPDATE_VAR_FILE=str(self.gateway), DEPLOY_CHECKPOINT_FILE=str(self.checkpoint),
            ACCOUNT_ID='123456789012', AWS_REGION='us-east-1', ENVIRONMENT='dev', **env))

    def prepare_preserved(self):
        (self.path / 'gateway.tfvars.json').write_bytes(self.gateway.read_bytes())

    def receipt(self, selection):
        return Path(str(self.checkpoint) + '.' + selection + '.json')

    def test_resume_before_either_selector_and_then_existing_receipts(self):
        self.prepare_preserved()
        checkpoints.initialize(self.checkpoint, self.binding, resume=True)
        first = self.run_selectors()
        self.assertEqual(first.returncode, 0, first.stderr)
        receipts = {name: self.receipt(name).read_bytes() for name in recovery.SELECTORS}
        self.assertEqual(json.loads((self.path / 'gateway.tfvars.json').read_text()),
                         {'unrelated': 'preserved', 'product_profile_enabled': True, 'product_onboarding_enabled': True})
        second = self.run_selectors()
        self.assertEqual(second.returncode, 0, second.stderr)
        self.assertEqual(receipts, {name: self.receipt(name).read_bytes() for name in recovery.SELECTORS})

    def test_interruption_between_selectors_initializes_only_the_missing_one(self):
        self.prepare_preserved()
        save(self.receipt('product-profile'), {'binding': dict(
            account='123456789012', region='us-east-1', environment='dev', mode='', update=True),
            'before': True, 'selected': True})
        original = self.receipt('product-profile').read_bytes()
        result = self.run_selectors()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.receipt('product-profile').read_bytes(), original)
        self.assertTrue(self.receipt('product-onboarding').exists())

    def test_missing_receipt_after_phase_attempt_remains_closed_after_resume(self):
        self.prepare_preserved()
        subprocess.run(['python3', str(SCRIPTS / 'deploy-checkpoints.py'), str(self.checkpoint), 'running', 'bootstrap'], check=True)
        checkpoints.initialize(self.checkpoint, self.binding, resume=True)
        state = json.loads(self.checkpoint.read_text())
        self.assertTrue(state['provisioning_started'])
        self.assertTrue(all(value == 'pending' for value in state['phases'].values()))
        result = self.run_selectors()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('possible provisioning', result.stderr)
        self.assertFalse(any(self.receipt(name).exists() for name in recovery.SELECTORS))

    def test_unknown_history_or_recorded_selection_cannot_recreate_a_missing_receipt(self):
        self.prepare_preserved()
        base = json.loads(self.checkpoint.read_text())
        for change in ('legacy', 'note', 'invalid-marker'):
            state = copy.deepcopy(base)
            if change == 'legacy':
                state.pop('provisioning_started')
            elif change == 'note':
                state['notes'] = {'product-profile-selection': 'true'}
            else:
                state['provisioning_started'] = 0
            save(self.checkpoint, state)
            result = self.run_selectors()
            self.assertNotEqual(result.returncode, 0, change)
            self.assertFalse(self.receipt('product-profile').exists())

    def test_existing_corrupt_changed_target_and_changed_live_receipts_still_fail(self):
        self.prepare_preserved()
        self.assertEqual(self.run_selectors().returncode, 0)
        for selection in recovery.SELECTORS:
            receipt = self.receipt(selection)
            original = receipt.read_bytes()
            for changed in ('corrupt', 'target'):
                if changed == 'corrupt':
                    receipt.write_text('{')
                else:
                    document = json.loads(original)
                    document['binding']['account'] = '000000000000'
                    save(receipt, document)
                self.assertNotEqual(self.run_selectors().returncode, 0, (selection, changed))
                receipt.write_bytes(original)
        self.assertNotEqual(self.run_selectors(LIVE_VALUE='false').returncode, 0)


class PreapplyRecoveryTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.path = Path(temporary.name)
        root = self.path / 'original'
        root.mkdir()
        (root / 'source').write_text('reviewed installer\n')
        subprocess.run(['git', 'init', '-q', str(root)], check=True)
        subprocess.run(['git', '-C', str(root), 'add', '.'], check=True)
        subprocess.run(['git', '-C', str(root), '-c', 'user.name=Test', '-c', 'user.email=test@example.com',
                        'commit', '-qm', 'fixture'], check=True)
        source = subprocess.check_output(['git', '-C', str(root), 'rev-parse', 'HEAD'], text=True).strip()
        self.original = root / '.adp-deploy-checkpoints/original.json'
        self.context = self.path / 'preserved'
        self.context.mkdir()
        self.binding = dict(account='123456789012', region='us-east-1', environment='dev', source=source,
                            options='true:false:false:false:false:full', inputs='a' * 64, overrides='b' * 64)
        self.old_door = self.path / 'old-door.json'
        self.states = {name: (json.dumps(dict(version=4, serial=7, lineage=name, resources=[])) + '\n').encode()
                       for name in (*recovery.MODULES, 'worker-door')}
        save(self.old_door, dict(self.binding, selected=True, lineage='worker-door',
                                state_sha256=hashlib.sha256(self.states['worker-door']).hexdigest()))
        save(self.original, dict(version=1, binding=self.binding, status='running',
                                 phases=dict.fromkeys(checkpoints.PHASES, 'pending'),
                                 notes={'worker-door-selection': str(self.old_door)}))
        Path(str(self.original) + '.lock').touch()
        Path(str(self.original) + '.upgrade-path').write_text(str(self.context) + '\n')
        for name in recovery.MODULES:
            (self.context / (name + '-before.tfstate')).write_bytes(self.states[name])
            save(self.context / (name + '.tfvars.json'), dict(environment='dev', aws_region='us-east-1'))
        save(self.context / 'gateway.tfvars.json', dict(environment='dev', aws_region='us-east-1',
             orchestration_tick_schedule_enabled=True, orchestration_product_story_dispatch_enabled=True))
        save(self.context / 'webhook-ingress.tfvars.json', dict(environment='dev', aws_region='us-east-1',
             persona_model_probe_enabled=False, persona_model_probe_deadline_seconds=180))
        save(self.context / 'integration-before.json', dict(account='123456789012', environment='dev',
                                                           modules=list(recovery.MODULES), preserved_image_builders=[]))
        save(self.context / 'engine-before.json', dict(missing=False, desired_schedule_enabled=True,
                                                      product_story_dispatch_enabled=True))
        save(self.context / 'eks-access.json', {'publicAccessCidrs': ['192.0.2.1/32']})
        (self.context / 'context.env').write_text('export UPGRADE_MODULES=' + ','.join(recovery.MODULES)
            + '\nexport UPGRADE_BROKER_ENABLED=true\nexport UPGRADE_NEEDS_EKS_ACCESS=false\n')
        # These successful-looking artifacts must never qualify the new run.
        save(self.context / 'worker-installation.json', {'phase': 'prepared'})
        save(self.context / 'worker-installation-gateway.tfvars.json', {'readiness': True})
        self.current = self.path / 'new/checkpoint.json'
        self.destination = self.path / 'new/context'
        self.rebind()

    def rebind(self):
        files = recovery.bundle(self.original)[2]
        current_binding = dict(self.binding, source='c' * 40, preapply_recovery=dict(
            checkpoint=str(self.original), sha256=recovery.fingerprint(files)))
        save(self.current, dict(version=1, binding=current_binding, status='running', provisioning_started=False,
                               phases=dict.fromkeys(checkpoints.PHASES, 'pending'),
                               notes={'worker-door-selection': str(self.old_door)}))

    def prepare(self, **kwargs):
        return recovery.prepare(self.original, self.current, self.destination,
                                identity=lambda: {'Account': '123456789012'},
                                state_reader=lambda name: self.states[name], **kwargs)

    def test_transfer_preserves_authentic_engine_intent_and_probe_inputs_but_no_readiness(self):
        before = {path: path.read_bytes() for path in self.context.iterdir()}
        receipt = self.prepare()
        self.assertTrue(receipt['legacy_phase_history'])
        self.assertEqual(set(receipt['original_states']), {*recovery.MODULES, 'worker-door'})
        for name in ('gateway.tfvars.json', 'webhook-ingress.tfvars.json', 'engine-before.json'):
            self.assertEqual((self.destination / name).read_bytes(), before[self.context / name])
        self.assertFalse((self.destination / 'worker-installation.json').exists())
        self.assertFalse((self.destination / 'worker-installation-gateway.tfvars.json').exists())
        self.assertEqual(before, {path: path.read_bytes() for path in self.context.iterdir()})
        self.assertTrue(all(path.stat().st_mode & 0o777 == 0o600 for path in self.destination.iterdir()))

    def test_each_original_backend_must_match_including_door_and_state_serial(self):
        for name in self.states:
            original = self.states[name]
            changed = json.loads(original)
            changed['serial'] += 1
            self.states[name] = json.dumps(changed).encode()
            with self.subTest(name=name), self.assertRaisesRegex(ValueError, 'backend changed'):
                self.prepare()
            self.assertFalse(self.destination.exists())
            self.states[name] = original

    def test_changed_context_target_options_and_nonempty_destination_stop_before_copy(self):
        current = json.loads(self.current.read_text())
        for field in ('account', 'region', 'environment', 'options'):
            changed = copy.deepcopy(current)
            changed['binding'][field] = 'different'
            save(self.current, changed)
            with self.subTest(field=field), self.assertRaisesRegex(ValueError, 'target or selections'):
                self.prepare()
            self.assertFalse(self.destination.exists())
        save(self.current, current)
        (self.context / 'webhook-ingress.tfvars.json').write_text(
            (self.context / 'webhook-ingress.tfvars.json').read_text() + ' ')
        with self.assertRaisesRegex(ValueError, 'evidence changed'):
            self.prepare()
        self.rebind()
        self.destination.mkdir(parents=True)
        (self.destination / 'operator-file').touch()
        with self.assertRaisesRegex(ValueError, 'empty directory'):
            self.prepare()

    def test_phase_history_selection_evidence_and_saved_plans_refuse_recovery(self):
        original = json.loads(self.original.read_text())
        for kind in ('phase', 'history', 'integer-history', 'string-history', 'note', 'receipt', 'plan'):
            state = copy.deepcopy(original)
            extra = None
            if kind == 'phase':
                state['phases']['platform'] = 'failed'
            elif kind == 'history':
                state['provisioning_started'] = True
            elif kind == 'integer-history':
                state['provisioning_started'] = 0
            elif kind == 'string-history':
                state['provisioning_started'] = 'false'
            elif kind == 'note':
                state['notes']['product-profile-selection'] = 'true'
            elif kind == 'receipt':
                extra = Path(str(self.original) + '.product-onboarding.json')
                extra.write_text('{}')
            else:
                extra = self.context / 'preview.tfplan'
                extra.touch()
            save(self.original, state)
            with self.subTest(kind=kind), self.assertRaises(ValueError):
                self.prepare()
            self.assertFalse(self.destination.exists())
            if extra:
                extra.unlink()
        save(self.original, original)

    def test_active_old_operation_cannot_be_transferred(self):
        with Path(str(self.original) + '.lock').open('r') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            result = subprocess.run(['python3', str(SCRIPTS / 'upgrade-preapply-recovery.py'), 'fingerprint',
                                     '--checkpoint', str(self.original)], capture_output=True, text=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('still running', result.stderr)

    def test_real_checkpoint_binds_context_and_rejects_changes_on_resume(self):
        root = self.current.parent
        (root / 'source').write_text('corrected installer\n')
        subprocess.run(['git', 'init', '-q', str(root)], check=True)
        subprocess.run(['git', '-C', str(root), 'add', 'source'], check=True)
        subprocess.run(['git', '-C', str(root), '-c', 'user.name=Test', '-c', 'user.email=test@example.com',
                        'commit', '-qm', 'corrected source'], check=True)
        revision = subprocess.check_output(['git', '-C', str(root), 'rev-parse', 'HEAD'], text=True).strip()
        command = ['python3', str(SCRIPTS / 'deploy-checkpoints.py'), str(self.current), 'init',
                   '--root', str(root), '--account', self.binding['account'], '--region', self.binding['region'],
                   '--environment', self.binding['environment'], '--source', revision,
                   '--options', self.binding['options'], '--recover-preapply-from', str(self.original)]
        initial = subprocess.run(command, text=True, capture_output=True)
        self.assertEqual(initial.returncode, 0, initial.stderr)
        bound = json.loads(self.current.read_text())['binding']
        self.assertEqual(bound['preapply_recovery']['sha256'], recovery.fingerprint(recovery.bundle(self.original)[2]))
        self.assertEqual(bound['source'], revision)
        resumed = subprocess.run([*command, '--resume'], text=True, capture_output=True)
        self.assertEqual(resumed.returncode, 0, resumed.stderr)
        path = self.context / 'webhook-ingress.tfvars.json'
        path.write_text(path.read_text() + ' ')
        changed = subprocess.run([*command, '--resume'], text=True, capture_output=True)
        self.assertNotEqual(changed.returncode, 0)
        self.assertIn('configuration or options changed', changed.stderr)
        self.assertEqual(json.loads(self.current.read_text())['binding'], bound)

    def test_invalid_context_shell_and_conflicting_engine_intent_never_execute(self):
        path = self.context / 'context.env'
        original = path.read_text()
        path.write_text(original + 'touch ' + str(self.path / 'executed') + '\n')
        with self.assertRaises(ValueError):
            self.prepare()
        self.assertFalse((self.path / 'executed').exists())
        path.write_text(original)
        engine = json.loads((self.context / 'engine-before.json').read_text())
        engine['desired_schedule_enabled'] = False
        save(self.context / 'engine-before.json', engine)
        with self.assertRaisesRegex(ValueError, 'engine intent'):
            self.prepare()

    def test_public_wrapper_forwards_option_and_rejects_unrelated_scopes(self):
        for args in ([], ['--update', '--skip-agents'], ['--update', '--release', 'v1.2.3'],
                     ['--update', '--gitlab-only']):
            result = subprocess.run(['bash', str(ROOT / 'deploy.sh'), *args,
                                     '--recover-preapply-from', str(self.original), '--dry-run'],
                                    capture_output=True, text=True)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn('requires a full --update', result.stderr)
        result = subprocess.run(['bash', str(ROOT / 'deploy.sh'), '--update', '--recover-preapply-from',
                                 str(self.original), '--dry-run'], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('--recover-preapply-from', result.stdout)
        self.assertIn(str(self.original), result.stdout)


if __name__ == '__main__':
    unittest.main()
