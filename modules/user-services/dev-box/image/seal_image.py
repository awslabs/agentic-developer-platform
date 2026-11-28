#!/usr/bin/env python3
"""Seal a completed builder so clones initialize their own identity and SSH keys."""

import os
from pathlib import Path
import subprocess


def seal(root=Path("/"), run=subprocess.run):
    # Packer runs outside cloud-init. Wait before removing its cache so a late
    # final-stage writer cannot put the builder's instance metadata back.
    run(["cloud-init", "status", "--wait"], check=True)
    # AL2023's cloud-init 22.2 does not support clean --machine-id.
    run(["cloud-init", "clean", "--logs", "--seed"], check=True)
    cache = root / "var/lib/cloud"
    if cache.exists() and any(cache.iterdir()):
        raise RuntimeError("cloud-init cache was not completely cleaned")

    # Use systemd's first-boot marker, including on versions which do not
    # consider an empty machine-id to be a first boot. Remove the old inode
    # first so no hard-linked copy of the builder identity can be rewritten.
    machine_id = root / "etc/machine-id"
    machine_id.unlink(missing_ok=True)
    machine_id.write_text("uninitialized\n")
    machine_id.chmod(0o444)
    dbus_id = root / "var/lib/dbus/machine-id"
    if dbus_id.parent.is_dir():
        dbus_id.unlink(missing_ok=True)
        dbus_id.symlink_to("/etc/machine-id")

    # Neither the builder's host private keys nor its temporary EC2 launch key
    # belong in a reusable image. cloud-init recreates these on the next boot.
    for path in (root / "etc/ssh").glob("ssh_host_*"):
        path.unlink()
    for user_home in ("home/ec2-user", "root"):
        (root / user_home / ".ssh/authorized_keys").unlink(missing_ok=True)


if __name__ == "__main__":
    if os.geteuid() != 0:
        raise SystemExit("Image sealing must run as root on the builder")
    seal()
    print("Image sealed: next boot initializes its own identity and SSH keys")
