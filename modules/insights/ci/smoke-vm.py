#!/usr/bin/env python3
"""Build in an unprivileged software VM, with no host daemon or cloud executor."""

import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import urllib.request


IMAGE_URL = "https://dl-cdn.alpinelinux.org/alpine/v3.22/releases/cloud/alpine-3.22.6-x86_64-bios-cloudinit-r0.qcow2"
IMAGE_SHA512 = "864ad8b9e3d14272d592f380c814c647bb6666fcd5b73c86dc21528da71306a93f2ce29b89ea8e6099b76786bb7835f0e27ca1824ec7f4b0b243160a13ba262d"
GUEST_SCRIPT = """#!/bin/sh
set -eu
exec >/dev/ttyS0 2>&1
trap 'poweroff -f' EXIT
apk add --no-cache bash docker=28.3.3-r5
mkdir -p /sys/fs/cgroup
mountpoint -q /sys/fs/cgroup || mount -t cgroup2 none /sys/fs/cgroup
dockerd > /var/log/insights-docker.log 2>&1 &
for attempt in $(seq 1 60); do
    if docker info >/dev/null 2>&1; then break; fi
    sleep 1
done
if ! docker info; then
    cat /var/log/insights-docker.log
    exit 1
fi
mkdir -p /mnt/source /tmp/insights
mount -o ro /dev/sr0 /mnt/source
cd /tmp/insights
unzip /mnt/source/source.zip
export BUILDKIT_PROGRESS=plain
bash modules/insights/ci/smoke-images.sh
python3 -c 'import os; descriptor = os.open("/dev/port", os.O_WRONLY); os.pwrite(descriptor, bytes([42]), 0x501)'
"""


def smoke(source, image=None):
    with tempfile.TemporaryDirectory(prefix="insights-smoke-") as directory:
        workspace = Path(directory)
        environment = {"PATH": os.environ["PATH"], "HOME": directory, "LANG": "C.UTF-8"}
        if image is None:
            image = workspace / "base.qcow2"
            with urllib.request.urlopen(IMAGE_URL, timeout=60) as response, image.open("wb") as output:
                shutil.copyfileobj(response, output)
        with image.open("rb") as source_image:
            if hashlib.file_digest(source_image, "sha512").hexdigest() != IMAGE_SHA512:
                raise ValueError("VM image checksum mismatch")
        seed = workspace / "seed"
        seed.mkdir()
        shutil.copyfile(source, seed / "source.zip")
        config = {
            "datasource_list": ["NoCloud"],
            "users": [],
            "ssh_pwauth": False,
            "ssh_genkeytypes": [],
            "disable_root": True,
            "output": {"all": ">> /dev/ttyS0"},
            "growpart": {"mode": "auto", "devices": ["/"]},
            "resize_rootfs": True,
            "write_files": [{"path": "/run/insights-smoke.sh", "permissions": "0700", "content": GUEST_SCRIPT}],
            "runcmd": [["sh", "/run/insights-smoke.sh"]],
        }
        (seed / "user-data").write_text("#cloud-config\n" + json.dumps(config))
        (seed / "meta-data").write_text(json.dumps({"instance-id": "insights-smoke", "local-hostname": "insights-smoke"}))
        disk = workspace / "build.qcow2"
        subprocess.run([
            "qemu-img", "create", "-f", "qcow2", "-F", "qcow2", "-b", str(image.resolve()), str(disk), "12G",
        ], env=environment, check=True)
        iso = workspace / "seed.iso"
        subprocess.run([
            "genisoimage", "-quiet", "-output", str(iso), "-volid", "cidata", "-joliet", "-rock", str(seed),
        ], env=environment, check=True)
        completed = subprocess.run([
            "qemu-system-x86_64", "-accel", "tcg", "-cpu", "max", "-m", "4096", "-smp", "2",
            "-display", "none", "-serial", "stdio", "-monitor", "none", "-no-reboot",
            "-sandbox", "on,obsolete=deny,elevateprivileges=deny,spawn=deny,resourcecontrol=deny",
            "-drive", f"file={disk},format=qcow2,if=virtio",
            "-drive", f"file={iso},format=raw,media=cdrom,readonly=on",
            "-nic", "user,model=virtio-net-pci",
            "-device", "virtio-rng-pci", "-device", "isa-debug-exit,iobase=0x501,iosize=0x01",
        ], env=environment, stdin=subprocess.DEVNULL, timeout=1500, check=False)
        if completed.returncode != 85:
            raise RuntimeError(f"Image build/cold-start VM did not report success (exit {completed.returncode})")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument("--image", type=Path, help="Use a local copy of the checksum-pinned VM image")
    arguments = parser.parse_args()
    smoke(arguments.source, arguments.image)
