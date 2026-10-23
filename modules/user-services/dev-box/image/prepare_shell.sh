#!/usr/bin/env bash
set -euo pipefail

dnf install -y tmux
rpm -q tmux >/dev/null

tmux_config=/home/ec2-user/.tmux.conf
install -m 0600 -o ec2-user -g ec2-user /dev/null "$tmux_config"
cat > "$tmux_config" <<'CONFIG'
set -g mouse on
set -g history-limit 10000
set -g default-terminal "screen-256color"
set -g status-right "Dev Box · #{session_name} · %H:%M"
set -g default-command "env -u TMOUT /bin/bash -l"
CONFIG
chown ec2-user:ec2-user "$tmux_config"
chmod 0600 "$tmux_config"

printf '%s\n' 'd /run/adp-dev-box-tmux 0700 ec2-user ec2-user -' > /etc/tmpfiles.d/adp-dev-box-tmux.conf
chmod 0644 /etc/tmpfiles.d/adp-dev-box-tmux.conf
systemd-tmpfiles --create /etc/tmpfiles.d/adp-dev-box-tmux.conf

cat > /etc/profile.d/adp-dev-box-tmux.sh <<'PROFILE'
if [[ $- == *i* ]] && [ -t 0 ] && [ -t 1 ] && [ "$(id -un)" = ec2-user ] && [ -z "${TMUX:-}" ]; then
  if [ ! -d /run/adp-dev-box-tmux ] || [ -L /run/adp-dev-box-tmux ] || [ ! -O /run/adp-dev-box-tmux ] ||
    [ "$(stat -c '%a' /run/adp-dev-box-tmux)" != 700 ]; then
    printf '%s\n' 'Dev Box terminal unavailable: private runtime directory missing' >&2
    exit 1
  fi
  export TMUX_TMPDIR=/run/adp-dev-box-tmux
  umask 077
  exec tmux new-session -A -s main
fi
PROFILE
chmod 0644 /etc/profile.d/adp-dev-box-tmux.sh

if ! grep -Fq 'Dev Box terminal sessions' /etc/motd; then
  printf '%s\n' 'Dev Box terminal sessions survive disconnects, not instance stop/start or Replace.' >> /etc/motd
fi
