"""Offline AMI and login-shell tests; a live cross-user socket test still needs a box."""

import os
from pathlib import Path
import pty
import re
import subprocess

import pytest

IMAGE = Path(__file__).resolve().parents[1] / 'image'


def embedded_script(source, name):
    match = re.search(rf"cat > /etc/profile.d/{re.escape(name)} <<'EOF'\n(.*?)\nEOF", source, re.S)
    if not match:
        match = re.search(rf"cat > /etc/profile.d/{re.escape(name)} <<'PROFILE'\n(.*?)\nPROFILE", source, re.S)
    assert match
    return match.group(1)


def test_base_ami_installs_tmux_with_owner_config_and_login_notice():
    packer = (IMAGE / 'base.pkr.hcl').read_text()
    shell = (IMAGE / 'prepare_shell.sh').read_text()
    ssh = (IMAGE / 'prepare_ssh.sh').read_text()
    assert 'source      = "${path.root}/prepare_shell.sh"' in packer
    assert 'sudo bash /tmp/adp-prepare-shell.sh' in packer
    assert 'dnf install -y tmux' in shell and 'rpm -q tmux' in shell
    assert 'install -m 0600 -o ec2-user -g ec2-user' in shell
    assert 'default-command "env -u TMOUT /bin/bash -l"' in shell
    assert 'not instance stop/start or Replace' in shell
    assert 'TMOUT=900' in ssh and 'unset TMOUT' in ssh
    assert 'tmux new-session -A -s main' in shell and 'umask 077' in shell
    assert 'd /run/adp-dev-box-tmux 0700 ec2-user ec2-user -' in shell
    assert 'systemd-tmpfiles --create /etc/tmpfiles.d/adp-dev-box-tmux.conf' in shell
    assert 'export TMUX_TMPDIR=/run/adp-dev-box-tmux' in shell
    assert '[ ! -O /run/adp-dev-box-tmux ]' in shell and '[ -L /run/adp-dev-box-tmux ]' in shell
    assert 'tmux -S' not in shell
    for script in (IMAGE / 'prepare_shell.sh', IMAGE / 'prepare_ssh.sh'):
        subprocess.run(['bash', '-n', str(script)], check=True)


def test_tmux_pane_unsets_inherited_idle_timeout_while_external_shell_keeps_it():
    idle = embedded_script((IMAGE / 'prepare_ssh.sh').read_text(), 'adp-dev-box-idle.sh')
    for inside, expected in (('in-session', 'unset'), ('', '900')):
        result = subprocess.run(['bash', '--noprofile', '--norc', '-c',
                                 f'{idle}\nprintf "%s" "${{TMOUT-unset}}"'],
                                env={**os.environ, 'TMUX': inside}, capture_output=True, text=True, check=True)
        assert result.stdout == expected


@pytest.mark.parametrize('interactive,owner,nested,should_attach', [
    (True, 'ec2-user', False, True),
    (False, 'ec2-user', False, False),
    (True, 'agent', False, False),
    (True, 'ec2-user', True, False),
])
def test_only_owner_interactive_outer_shell_attaches(tmp_path, interactive, owner, nested, should_attach):
    profile = tmp_path / 'profile.sh'
    runtime = tmp_path / 'volatile' / 'tmux-owner'
    runtime.parent.mkdir()
    runtime.mkdir(mode=0o700)
    profile.write_text(embedded_script((IMAGE / 'prepare_shell.sh').read_text(), 'adp-dev-box-tmux.sh')
                       .replace('/run/adp-dev-box-tmux', str(runtime)))
    tools = tmp_path / 'bin'
    tools.mkdir()
    identity = tools / 'id'
    identity.write_text(f'#!/bin/sh\necho {owner}\n')
    identity.chmod(0o755)
    tmux = tools / 'tmux'
    tmux.write_text('#!/bin/sh\nprintf "%s|%s" "$*" "$TMUX_TMPDIR" > "$TRACE_FILE"\n')
    tmux.chmod(0o755)
    trace = tmp_path / 'tmux-args'
    env = {**os.environ, 'PATH': f'{tools}:{os.environ["PATH"]}', 'TRACE_FILE': str(trace), 'TMUX_TMPDIR': '/tmp/inherited-shared'}
    if nested:
        env['TMUX'] = '/tmp/tmux-private'
    else:
        env.pop('TMUX', None)
    command = ['bash', '--noprofile', '--norc', '-ic' if interactive else '-c', f'source "{profile}"; echo ready']
    if interactive:
        master, slave = pty.openpty()
        try:
            result = subprocess.run(command, stdin=slave, stdout=slave, stderr=slave, env=env, timeout=5, check=False)
        finally:
            os.close(slave)
            os.close(master)
    else:
        result = subprocess.run(command, input='', capture_output=True, text=True, env=env, timeout=5, check=False)
    assert result.returncode == 0
    assert trace.exists() is should_attach
    if should_attach:
        assert trace.read_text() == f'new-session -A -s main|{runtime}'


@pytest.mark.parametrize('runtime_state', ['missing', 'public', 'symlink'])
def test_owner_refuses_missing_or_unsafe_tmux_runtime(tmp_path, runtime_state):
    runtime = tmp_path / 'runtime'
    if runtime_state == 'public':
        runtime.mkdir(mode=0o755)
    elif runtime_state == 'symlink':
        target = tmp_path / 'target'
        target.mkdir(mode=0o700)
        runtime.symlink_to(target, target_is_directory=True)
    profile = tmp_path / 'profile.sh'
    profile.write_text(embedded_script((IMAGE / 'prepare_shell.sh').read_text(), 'adp-dev-box-tmux.sh')
                       .replace('/run/adp-dev-box-tmux', str(runtime)))
    tools = tmp_path / 'bin'
    tools.mkdir()
    identity = tools / 'id'
    identity.write_text('#!/bin/sh\necho ec2-user\n')
    identity.chmod(0o755)
    tmux = tools / 'tmux'
    tmux.write_text('#!/bin/sh\necho attach > "$TRACE_FILE"\n')
    tmux.chmod(0o755)
    trace = tmp_path / 'tmux-trace'
    master, slave = pty.openpty()
    try:
        result = subprocess.run(['bash', '--noprofile', '--norc', '-ic', f'source "{profile}"'],
                                stdin=slave, stdout=slave, stderr=slave,
                                env={**os.environ, 'PATH': f'{tools}:{os.environ["PATH"]}', 'TRACE_FILE': str(trace)},
                                timeout=5, check=False)
    finally:
        os.close(slave)
        os.close(master)
    assert result.returncode == 1
    assert not trace.exists()
