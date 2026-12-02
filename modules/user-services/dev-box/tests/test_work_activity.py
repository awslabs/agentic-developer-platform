"""Offline guest work scopes: real client processes, lifecycle hooks and process progress."""
import importlib.machinery
import importlib.util
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import stat
import subprocess
import signal
import textwrap
import threading
import time
import tomllib

import pytest

ROOT = Path(__file__).resolve().parents[4]
SOURCE = ROOT / 'modules/agent-factory/agent/host/adp-work-activity'
LOADER = importlib.machinery.SourceFileLoader('work_activity', str(SOURCE))
SPEC = importlib.util.spec_from_loader(LOADER.name, LOADER)
WORK = importlib.util.module_from_spec(SPEC)
LOADER.exec_module(WORK)


def state_path(tmp_path):
    directory = tmp_path / 'activity'
    directory.mkdir(mode=0o700)
    path = directory / 'state.json'
    WORK.atomic_json(path, {'supervisor': WORK.process_identity(os.getpid()), 'sessions': {}, 'sequence': 0})
    return path


def hook(path, event, session='main'):
    WORK.record_hook(path, {'hook_event_name': event, 'session_id': session, 'prompt': 'must not be retained'})


def test_idle_observer_does_not_refresh_credentials_or_report_activity():
    calls, now = [], [0]
    reporter = WORK.Reporter(send=calls.append, clock=lambda: now[0])
    for second in (0, 30, 1800, 72 * 3600):
        now[0] = second
        reporter.tick(False)
    assert calls == []
    reporter.tick(True)
    now[0] += 29
    reporter.tick(True)
    assert calls == [True]
    now[0] += 1
    reporter.tick(True)
    reporter.tick(False)
    now[0] += 72 * 3600
    reporter.tick(False)
    assert calls == [True, True, False]


def test_parallel_turns_tool_gaps_and_permission_waits(tmp_path):
    path = state_path(tmp_path)
    hook(path, 'SessionStart')
    assert not json.loads(path.read_text())['sessions']
    hook(path, 'UserPromptSubmit')
    hook(path, 'PreToolUse', 'child')
    hook(path, 'Stop')
    assert len(json.loads(path.read_text())['sessions']) == 1
    hook(path, 'PermissionRequest', 'child')
    assert not json.loads(path.read_text())['sessions']
    hook(path, 'PostToolUse', 'child')
    assert len(json.loads(path.read_text())['sessions']) == 1
    hook(path, 'Interrupt', 'child')
    assert not json.loads(path.read_text())['sessions']
    hook(path, 'PreModelRequest', 'another')
    hook(path, 'SessionEnd', 'another')
    assert not json.loads(path.read_text())['sessions']
    assert 'must not be retained' not in path.read_text()


def test_hooks_refuse_exited_or_reused_supervisor_identity(tmp_path):
    path = state_path(tmp_path)
    with WORK.state_file(path) as value:
        value['supervisor'][1] = 'wrong-start-time'
    hook(path, 'UserPromptSubmit')
    assert not json.loads(path.read_text())['sessions']


def test_background_subagent_scope_survives_parent_stop_then_retires(tmp_path):
    path = state_path(tmp_path)
    hook(path, 'UserPromptSubmit')
    WORK.record_hook(path, {'hook_event_name': 'SubagentStart', 'session_id': 'main', 'agent_id': 'child'})
    hook(path, 'Stop')
    assert len(json.loads(path.read_text())['sessions']) == 1
    WORK.record_hook(path, {'hook_event_name': 'SubagentStop', 'session_id': 'main', 'agent_id': 'child'})
    assert not json.loads(path.read_text())['sessions']
    WORK.record_hook(path, {'hook_event_name': 'SubagentStart', 'session_id': 'main', 'agent_id': 'child'})
    hook(path, 'SessionEnd')
    assert not json.loads(path.read_text())['sessions']


def test_idle_notifications_retire_a_turn_without_becoming_periodic_activity(tmp_path):
    path = state_path(tmp_path)
    event = {'hook_event_name': 'Notification', 'notification_type': 'idle_prompt', 'session_id': 'main'}
    WORK.record_hook(path, event)
    assert json.loads(path.read_text())['sequence'] == 0
    hook(path, 'UserPromptSubmit')
    WORK.record_hook(path, event)
    previous = path.read_bytes()
    assert not json.loads(previous)['sessions']
    WORK.record_hook(path, event)
    assert path.read_bytes() == previous


def test_configs_preserve_existing_hooks_auth_settings_and_notify(tmp_path):
    (tmp_path / '.claude').mkdir(mode=0o700)
    settings = tmp_path / '.claude/settings.json'
    settings.write_text(json.dumps({'permissions': {'allow': ['existing']}, 'hooks': {
        'Stop': [{'hooks': [{'type': 'command', 'command': 'existing-check'}]}]}}))
    settings.chmod(0o600)
    (tmp_path / '.codex').mkdir(mode=0o700)
    config = tmp_path / '.codex/config.toml'
    config.write_text('model_provider = "adp-shell"\nnotify = ["existing-notify"]\n'
                      '[[hooks.Stop]]\nhooks = [{type="command", command="existing-check"}]\n')
    config.chmod(0o600)
    WORK.configure(tmp_path)
    first = settings.read_bytes(), config.read_bytes()
    WORK.configure(tmp_path)
    assert first == (settings.read_bytes(), config.read_bytes())
    configured = json.loads(settings.read_text())
    assert configured['permissions'] == {'allow': ['existing']}
    assert len(configured['hooks']['Stop']) == 2
    codex = tomllib.loads(config.read_text())
    assert codex['model_provider'] == 'adp-shell'
    assert codex['notify'] == ['existing-notify']
    assert len(codex['hooks']['Stop']) == 2
    assert set(codex['hooks']) == set(WORK.CODEX_EVENTS)
    assert not any('SessionStart' in hooks for hooks in (configured['hooks'], codex['hooks']))
    assert stat.S_IMODE(settings.stat().st_mode) == stat.S_IMODE(config.stat().st_mode) == 0o600


def test_configuration_symlink_refused_without_following_it(tmp_path):
    (tmp_path / '.claude').mkdir(mode=0o700)
    target = tmp_path / 'private.txt'
    target.write_text('unchanged')
    (tmp_path / '.claude/settings.json').symlink_to(target)
    with pytest.raises(ValueError, match='unsafe'):
        WORK.configure(tmp_path)
    assert target.read_text() == 'unchanged'


def fake_process(proc, pid, *, start='100', cpu=0, reads=0, writes=0, children=(), command='python3', state='S'):
    directory = proc / str(pid)
    (directory / 'task' / str(pid)).mkdir(parents=True, exist_ok=True)
    values = [state] + ['0'] * 49
    values[11], values[19] = str(cpu), start
    (directory / 'stat').write_text(f'{pid} (test command) ' + ' '.join(values))
    (directory / 'io').write_text(f'rchar: {reads}\nwchar: {writes}\n')
    (directory / 'cmdline').write_bytes(command.encode() + b'\0')
    (directory / 'environ').write_bytes(b'')
    (directory / 'task' / str(pid) / 'children').write_text(' '.join(map(str, children)))
    return [pid, start]


def test_only_progress_in_owned_command_tree_counts_after_start(tmp_path):
    parent = fake_process(tmp_path, 100, children=(101,))
    fake_process(tmp_path, 101, command='sleep')
    before = WORK.process_progress([parent], tmp_path)
    # A sleeping command and idle background server remain identical observations.
    assert WORK.process_progress([parent], tmp_path) == before
    fake_process(tmp_path, 101, cpu=15)
    after_cpu = WORK.process_progress([parent], tmp_path)
    assert after_cpu != before
    fake_process(tmp_path, 101, cpu=15, writes=1024)
    assert WORK.process_progress([parent], tmp_path) != after_cpu
    # Managed agent sessions use their own hooks, including an idle interactive prompt.
    fake_process(tmp_path, 101, cpu=100, command='claude')
    assert list(WORK.process_progress([parent], tmp_path)) == [(100, '100')]
    fake_process(tmp_path, 100, start='200')
    assert WORK.process_progress([parent], tmp_path) == {}


@pytest.fixture
def adapter(tmp_path):
    calls = []
    phase = tmp_path / 'phase'
    phase.write_text('before')

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            assert self.path == '/activity'
            assert self.headers['x-api-key'] == 'a' * 64
            calls.append((phase.read_text(), json.loads(self.rfile.read(int(self.headers['Content-Length'])))['busy']))
            self.send_response(204)
            self.end_headers()

        def log_message(self, *_args):
            pass

    server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield {'ADP_CREW_TOOLS_URL': f'http://127.0.0.1:{server.server_port}', 'ADP_CREW_TOOLS_TOKEN': 'a' * 64,
               'WORK_PHASE': str(phase)}, calls
    finally:
        server.shutdown()
        thread.join()
        server.server_close()


def launch_client(tmp_path, client, code, environment):
    clients = tmp_path / 'clients'
    clients.mkdir()
    executable = clients / client
    executable.write_text('#!/usr/bin/python3\n' + textwrap.dedent(code))
    executable.chmod(0o755)
    launcher = ('import os,runpy; module=runpy.run_path(os.environ["WORK_HELPER"]); '
                'module["supervise"].__globals__["CLIENTS"]=os.environ["WORK_CLIENTS"]; '
                f'module["supervise"]({client!r},[])')
    return subprocess.Popen(['/usr/bin/python3', '-c', launcher], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, text=True, start_new_session=True,
                            env={**os.environ, **environment, 'HOME': str(tmp_path), 'WORK_HELPER': str(SOURCE),
                                 'WORK_CLIENTS': str(clients), 'STATE_REFERENCE': str(tmp_path / 'state-path')})


def wait_for_cleanup(tmp_path):
    state = Path((tmp_path / 'state-path').read_text())
    deadline = time.monotonic() + 6
    while state.exists() and time.monotonic() < deadline:
        time.sleep(0.05)
    assert not state.exists(), 'observer must retire state when its original PID exits'


@pytest.mark.parametrize('client', ['claude', 'codex'])
def test_real_client_process_tracks_turns_not_process_lifetime(tmp_path, client, adapter):
    environment, calls = adapter
    child = launch_client(tmp_path, client, '''
        import json, os, subprocess, sys, time
        from pathlib import Path
        Path(os.environ['STATE_REFERENCE']).write_text(os.environ['ADP_DEV_BOX_WORK_STATE'])
        print('native-pid=' + str(os.getpid()), flush=True)
        print(sys.stdin.readline().strip(), flush=True)
        def event(name, phase):
            Path(os.environ['WORK_PHASE']).write_text(phase)
            subprocess.run([sys.executable, '-I', os.environ['WORK_HELPER'], 'hook'],
                           input=json.dumps({'hook_event_name': name, 'session_id': 'real-client'}).encode(), check=True)
        event('SessionStart', 'idle')
        time.sleep(1.1)
        event('UserPromptSubmit', 'tool-gap')
        time.sleep(1.1)  # no model request is in flight, but the turn is still working
        event('PermissionRequest', 'permission-wait')
        time.sleep(1.1)
        event('PreToolUse', 'working')
        time.sleep(1.1)
        event(os.environ['END_EVENT'], 'idle-again')
        time.sleep(1.1)  # the interactive process remains alive at its prompt
        sys.exit(7)
    ''', {**environment, 'END_EVENT': 'StopFailure' if client == 'claude' else 'Interrupt'})
    stdout, stderr = child.communicate('user-input\n', timeout=15)
    assert child.returncode == 7, stderr
    assert stdout == f'native-pid={child.pid}\nuser-input\n'
    wait_for_cleanup(tmp_path)
    assert not any(active for phase, active in calls if phase in ('idle', 'permission-wait', 'idle-again'))
    assert ('tool-gap', True) in calls and ('working', True) in calls
    assert ('permission-wait', False) in calls and ('idle-again', False) in calls


def test_sigint_reaches_native_client_once_and_leaves_no_orphan(tmp_path, adapter):
    environment, calls = adapter
    child = launch_client(tmp_path, 'claude', '''
        import json, os, signal, subprocess, sys, time
        from pathlib import Path
        Path(os.environ['STATE_REFERENCE']).write_text(os.environ['ADP_DEV_BOX_WORK_STATE'])
        def interrupted(_signum, _frame):
            print('interrupt-once', flush=True)
            sys.exit(130)
        signal.signal(signal.SIGINT, interrupted)
        subprocess.run([sys.executable, '-I', os.environ['WORK_HELPER'], 'hook'],
                       input=json.dumps({'hook_event_name':'UserPromptSubmit','session_id':'interrupt'}).encode(), check=True)
        print('ready', flush=True)
        while True:
            time.sleep(.1)
    ''', environment)
    try:
        assert child.stdout.readline().strip() == 'ready'
        deadline = time.monotonic() + 4
        while not calls and time.monotonic() < deadline:
            time.sleep(0.05)
        assert calls and calls[-1][1] is True
        os.killpg(child.pid, signal.SIGINT)
        stdout, stderr = child.communicate(timeout=6)
        assert child.returncode == 130, stderr
        assert stdout == 'interrupt-once\n'
        assert WORK.process_identity(child.pid) is None
        wait_for_cleanup(tmp_path)
        assert calls[-1][1] is False
    finally:
        if child.poll() is None:
            os.killpg(child.pid, signal.SIGKILL)
            child.wait()


def test_helpers_are_in_the_pinned_bundle_and_crew_uses_the_managed_wrapper():
    build = (ROOT / 'modules/user-services/dev-box/scripts/build-crew-bundle.sh').read_text()
    assert 'for helper in adp-github-token gh git-credential-adp adp-work-activity claude codex;' in build
    entrypoint = (ROOT / 'modules/agent-factory/agent/src/complex-task-chat/crew-host-model-entrypoint.ts').read_text()
    assert "CLAUDE_CODE_EXECUTABLE: '/opt/adp/crew/current/host/claude'" in entrypoint


def shell_profile(tmp_path):
    source = (ROOT / 'modules/user-services/dev-box/image/prepare_shell.sh').read_text()
    text = source.split("cat > /etc/profile.d/adp-dev-box-tools.sh <<'PROFILE'\n", 1)[1].split('\nPROFILE', 1)[0]
    binaries = tmp_path / 'bin'
    binaries.mkdir()
    (binaries / 'id').write_text('#!/bin/sh\necho ec2-user\n')
    helper = binaries / 'work'
    helper.write_text('#!/bin/sh\nif [ "$1" = shell-init ]; then echo "$2" > "$WORK_PARENT"; echo /private/activity-state; '
                      'else printf "%s\\n" "$*" >> "$WORK_TRACE"; fi\n')
    for path in (binaries / 'id', helper):
        path.chmod(0o755)
    profile = tmp_path / 'profile.sh'
    profile.write_text(text.replace(HELPER_PATH, str(helper)))
    return profile, {**os.environ, 'PATH': f'{binaries}:/usr/bin:/bin', 'WORK_TRACE': str(tmp_path / 'trace'),
                     'WORK_PARENT': str(tmp_path / 'parent-pid')}


HELPER_PATH = '/opt/adp/crew/current/host/adp-work-activity'


def test_shell_prompt_is_idle_and_preserves_existing_prompt_and_exit_status(tmp_path):
    profile, environment = shell_profile(tmp_path)
    command = '. "$1"; _adp_work_install; _adp_work_before_prompt; _adp_work_arm; false; _adp_work_before_prompt; result=$?; '
    command += 'printf "status=%s\\n" "$result"; printf "pid=%s\\n" "$BASHPID"; printf "prompt=%s\\n" "${PROMPT_COMMAND[@]}"'
    result = subprocess.run(['bash', '--noprofile', '--norc', '-i', '-c', 'PROMPT_COMMAND="existing_prompt"; ' + command,
                             '_', str(profile)], env=environment, text=True, capture_output=True)
    assert result.returncode == 0, result.stderr
    assert 'status=1' in result.stdout
    assert 'prompt=existing_prompt' in result.stdout
    assert 'pid=' + (tmp_path / 'parent-pid').read_text().strip() in result.stdout
    calls = (tmp_path / 'trace').read_text().splitlines()
    assert sum(line.endswith(' start') for line in calls) == 1
    assert calls[0].endswith(' stop')  # the first idle prompt is never a start


def test_existing_debug_trap_is_not_replaced(tmp_path):
    profile, environment = shell_profile(tmp_path)
    result = subprocess.run(['bash', '--noprofile', '--norc', '-i', '-c',
                             'trap ":" DEBUG; before=$(trap -p DEBUG); . "$1"; eval "${PROMPT_COMMAND[0]}"; after=$(trap -p DEBUG); '
                             '[ "$before" = "$after" ]', '_', str(profile)],
                            env=environment, text=True, capture_output=True)
    assert result.returncode == 0, result.stderr
    assert not (tmp_path / 'trace').exists()
