#!/usr/bin/env python3
"""Install and verify the rootless builder on a disposable AL2023 job host.

The installer runs only while baking a reviewed AMI. At boot, the same checked
source verifies the installed files before starting the unprivileged service.
No baked credentials, TCP listener, host Docker socket or insecure entitlements.
"""

import argparse
import hashlib
import io
import json
import os
from pathlib import Path
import pwd
import shutil
import stat
import subprocess
import tarfile
import tempfile
import time
import urllib.request

USER = "adp-buildkit"
UID = 10002
SUBID = 1000000
SUBIDS = 65536
SLIRP_URL = "https://github.com/rootless-containers/slirp4netns/releases/download/v1.3.7/slirp4netns-x86_64"
SLIRP_SHA256 = "1c177694fe6bf299debfd8ff601a2ee3c4f7554d9983acdf1f854a6b34d53e70"
BIN = Path("/usr/local/libexec/adp-buildkit-bin")
HOME = Path("/var/lib/adp-buildkit")
SOCKET = Path("/run/adp-buildkit/buildkitd.sock")
SOURCE = Path("/usr/local/libexec/adp-buildkit-host")
MANIFEST = Path("/etc/adp/buildkit-files.json")
PINS = (
    (
        "https://github.com/moby/buildkit/releases/download/v0.35.0/buildkit-v0.35.0.linux-amd64.tar.gz",
        "37b3befbed28fb72a44d72bf42362c268610386c42feafa27cb45ee0b531369c",
        {"bin/buildkitd": "buildkitd", "bin/buildkit-runc": "buildkit-runc", "bin/buildctl": "buildctl"},
    ),
    (
        "https://github.com/rootless-containers/rootlesskit/releases/download/v3.3.0/rootlesskit-x86_64.tar.gz",
        "0e757c8f80510d764df8c9a5f169805580b48d02329f0a200900e261ecec27ed",
        {"rootlesskit": "rootlesskit"},
    ),
)

CONFIG = """# One builder per disposable job VM. No insecure entitlements.
insecure-entitlements = []
[grpc]
  address = ["unix:///run/adp-buildkit/buildkitd.sock"]
[worker.oci]
  enabled = true
  rootless = true
  noProcessSandbox = false
  snapshotter = "native"
  binary = "/usr/local/libexec/adp-buildkit-bin/buildkit-runc"
  max-parallelism = 1
  gc = true
  reservedSpace = "2GB"
  maxUsedSpace = "12GB"
  minFreeSpace = "5GB"
[worker.containerd]
  enabled = false
"""

RUNTIME_PATH = "/usr/local/libexec/adp-buildkit-bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"

UNIT = f"""[Unit]
Description=Rootless BuildKit for this disposable GitLab job VM
Requires=adp-job-firewall.service
After=adp-job-firewall.service network-online.target

[Service]
Type=simple
User=adp-buildkit
Group=adp-buildkit
Environment=HOME=/var/lib/adp-buildkit
Environment=XDG_RUNTIME_DIR=/var/lib/adp-buildkit/runtime
Environment=PATH={RUNTIME_PATH}
RuntimeDirectory=adp-buildkit
RuntimeDirectoryMode=0755
UMask=0077
ExecStart=/usr/local/libexec/adp-buildkit-bin/rootlesskit --net=slirp4netns --copy-up=/etc --disable-host-loopback --slirp4netns-sandbox=true --slirp4netns-seccomp=true --pidns /usr/local/libexec/adp-buildkit-bin/buildkitd --config=/etc/adp-buildkit/buildkitd.toml --root=/var/lib/adp-buildkit/state
ExecStartPost=/usr/bin/python3 /usr/local/libexec/adp-buildkit-host ready
KillMode=control-group
TimeoutStartSec=90
TimeoutStopSec=30
Restart=no
Delegate=yes
MemoryMax=3G
MemorySwapMax=0
CPUQuota=100%
TasksMax=512

# newuidmap/newgidmap need their normal setuid transition to create the
# subordinate user namespace. The daemon and every build remain non-root in
# the host namespace; ordinary CI containers retain no-new-privileges.
"""

SSHD = """[Unit]
Requires=adp-buildkit.service
After=adp-buildkit.service
BindsTo=adp-buildkit.service
"""


def require(value, message):
    if not value:
        raise ValueError(message)


def sha(data):
    return hashlib.sha256(data).hexdigest()


def executable(data, path):
    require(64 <= len(data) <= 200 * 1024 * 1024, "invalid builder executable size")
    require(data[:7] == b"\x7fELF\x02\x01\x01" and int.from_bytes(data[18:20], "little") == 62,
            "builder executable must be Linux amd64")
    require(not path.exists() and not path.is_symlink(), "builder destination already exists")
    with path.open("xb") as output:
        output.write(data)
    path.chmod(0o555)


def unpack(raw, expected, members, destination):
    """Verify bytes before extracting only regular, named amd64 executables."""
    require(sha(raw) == expected, "builder archive checksum mismatch")
    with tarfile.open(fileobj=io.BytesIO(raw), mode="r:gz") as bundle:
        for source, target in members.items():
            matches = [item for item in bundle.getmembers() if item.name.removeprefix("./") == source]
            require(len(matches) == 1 and matches[0].isfile(), "invalid builder archive member")
            entry = matches[0]
            require(64 <= entry.size <= 200 * 1024 * 1024, "invalid builder executable size")
            data = bundle.extractfile(entry).read()
            executable(data, destination / target)


def fetch(url):
    with urllib.request.urlopen(url, timeout=120) as response:
        require(response.geturl().startswith("https://"), "builder download must use HTTPS")
        raw = response.read(250 * 1024 * 1024 + 1)
    require(len(raw) <= 250 * 1024 * 1024, "builder archive too large")
    return raw


def stage(destination):
    """Fetch pinned archives on the operator, before the private builder exists."""
    destination.mkdir(mode=0o700, parents=True, exist_ok=False)
    for url, digest in [(url, digest) for url, digest, _ in PINS] + [(SLIRP_URL, SLIRP_SHA256)]:
        raw = fetch(url)
        require(sha(raw) == digest, "builder archive checksum mismatch")
        path = destination / digest
        path.write_bytes(raw)
        path.chmod(0o400)


def download(destination, archives=None):
    destination.mkdir(mode=0o755, parents=True, exist_ok=True)
    destination.chmod(0o755)
    def read(url, digest):
        # Never fall back to the network when staged inputs are missing/changed.
        return fetch(url) if archives is None else (archives / digest).read_bytes()
    for url, digest, members in PINS:
        unpack(read(url, digest), digest, members, destination)
    raw = read(SLIRP_URL, SLIRP_SHA256)
    require(sha(raw) == SLIRP_SHA256, "network helper checksum mismatch")
    executable(raw, destination / "slirp4netns")


def subid_available(text):
    for line in text.splitlines():
        if not line.strip():
            continue
        name, start, count = line.split(":")
        start, count = int(start), int(count)
        require(name != USER and (start + count <= SUBID or start >= SUBID + SUBIDS),
                "builder subordinate IDs overlap an existing account")


def install(archives):
    require(os.geteuid() == 0, "only the trusted AMI builder may install")
    require(archives.is_dir(), "staged builder archives required")
    require('ID="amzn"' in Path("/etc/os-release").read_text()
            and 'VERSION_ID="2023"' in Path("/etc/os-release").read_text(), "requires AL2023")
    require(not SOURCE.exists() and not MANIFEST.exists() and not BIN.exists(), "builder already installed")
    require(not any(item.pw_uid == UID or item.pw_name == USER for item in pwd.getpwall()), "builder UID is already used")
    for name in ("newuidmap", "newgidmap", "nsenter", "ip"):
        require(shutil.which(name, path=RUNTIME_PATH), "missing builder prerequisite: " + name)
    for name in ("subuid", "subgid"):
        path = Path("/etc") / name
        subid_available(path.read_text() if path.exists() else "")
    subprocess.run(["useradd", "--system", "--uid", str(UID), "--user-group", "--create-home",
                    "--home-dir", str(HOME), "--shell", "/sbin/nologin", USER], check=True)
    subprocess.run(["usermod", "--add-subuids", f"{SUBID}-{SUBID + SUBIDS - 1}",
                    "--add-subgids", f"{SUBID}-{SUBID + SUBIDS - 1}", USER], check=True)
    with tempfile.TemporaryDirectory(prefix="adp-buildkit-install-") as temporary:
        staging = Path(temporary) / "bin"
        download(staging, archives)
        shutil.copytree(staging, BIN)
    HOME.chmod(0o700)
    (HOME / "runtime").mkdir(mode=0o700)
    os.chown(HOME / "runtime", UID, pwd.getpwnam(USER).pw_gid)
    Path("/opt/adp-ci").mkdir(mode=0o755, exist_ok=True)
    shutil.copyfile(BIN / "buildctl", "/opt/adp-ci/buildctl")
    Path("/opt/adp-ci/buildctl").chmod(0o555)
    files = {
        Path("/etc/adp-buildkit/buildkitd.toml"): (CONFIG.encode(), 0o644),
        Path("/etc/systemd/system/adp-buildkit.service"): (UNIT.encode(), 0o644),
        Path("/etc/systemd/system/sshd.service.d/30-adp-buildkit.conf"): (SSHD.encode(), 0o644),
        Path("/etc/sysctl.d/90-adp-buildkit.conf"): (b"user.max_user_namespaces=16384\n", 0o644),
        SOURCE: (Path(__file__).read_bytes(), 0o555),
    }
    for path, (data, mode) in files.items():
        path.parent.mkdir(mode=0o755, parents=True, exist_ok=True)
        path.parent.chmod(0o755)
        path.write_bytes(data)
        path.chmod(mode)
    paths = [*files, *BIN.iterdir(), Path("/opt/adp-ci/buildctl")]
    MANIFEST.parent.mkdir(mode=0o700, exist_ok=True)
    MANIFEST.write_text(json.dumps({str(path): sha(path.read_bytes()) for path in paths}, sort_keys=True) + "\n")
    MANIFEST.chmod(0o600)
    subprocess.run(["systemctl", "daemon-reload"], check=True)
    # Do not start a builder with the AMI provisioning identity still present.
    verify()


def verify():
    require(os.geteuid() == 0, "host verification requires root")
    account = pwd.getpwnam(USER)
    require(account.pw_uid == UID and account.pw_dir == str(HOME), "builder account differs")
    for name in ("subuid", "subgid"):
        rows = [line for line in (Path("/etc") / name).read_text().splitlines() if line.startswith(USER + ":")]
        require(rows == [f"{USER}:{SUBID}:{SUBIDS}"], "builder subordinate IDs differ")
    manifest = MANIFEST.stat()
    require(manifest.st_uid == 0 and stat.S_IMODE(manifest.st_mode) == 0o600, "builder manifest permissions differ")
    for name, expected in json.loads(MANIFEST.read_text()).items():
        path = Path(name)
        info = path.lstat()
        require(stat.S_ISREG(info.st_mode) and info.st_uid == 0 and not info.st_mode & 0o022
                and sha(path.read_bytes()) == expected, "installed builder source differs")


def ready():
    require(os.geteuid() == UID, "builder readiness must run unprivileged")
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline:
        try:
            result = subprocess.run([str(BIN / "buildctl"), "--addr", "unix://" + str(SOCKET),
                                     "debug", "workers", "--format", "{{json .}}"], capture_output=True, timeout=3)
        except subprocess.TimeoutExpired:
            continue
        if result.returncode == 0:
            workers = json.loads(result.stdout)
            require(len(workers) == 1, "expected one rootless build worker")
            labels = workers[0]["labels"]
            require(labels.get("org.mobyproject.buildkit.worker.executor") == "oci"
                    and labels.get("org.mobyproject.buildkit.worker.snapshotter") == "native"
                    and labels.get("org.mobyproject.buildkit.worker.oci.process-mode") == "sandbox",
                    "builder worker isolation differs")
            info = SOCKET.lstat()
            require(stat.S_ISSOCK(info.st_mode) and info.st_uid == UID, "builder socket owner differs")
            # This sole-job VM can run images with different UIDs. Only this
            # socket directory is mounted into them, read-only; never HOME.
            SOCKET.chmod(0o666)
            return
        time.sleep(1)
    raise ValueError("rootless builder did not become ready")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("operation", choices=("install", "verify", "start", "ready", "download", "stage"))
    parser.add_argument("--destination", type=Path)
    parser.add_argument("--archives", type=Path)
    args = parser.parse_args()
    if args.operation == "download":
        require(args.destination is not None, "download destination required")
        download(args.destination)
    elif args.operation == "stage":
        require(args.destination is not None, "archive destination required")
        stage(args.destination)
    elif args.operation == "install":
        require(args.archives is not None, "staged builder archives required")
        install(args.archives)
    elif args.operation == "ready":
        ready()
    else:
        verify()
        if args.operation == "start":
            subprocess.run(["/usr/local/libexec/adp-job-host", "--network-verify"], check=True)
            subprocess.run(["sysctl", "-p", "/etc/sysctl.d/90-adp-buildkit.conf"], check=True, stdout=subprocess.DEVNULL)
            subprocess.run(["systemctl", "restart", "adp-buildkit.service"], check=True)
            subprocess.run(["systemctl", "is-active", "--quiet", "adp-buildkit.service"], check=True)


if __name__ == "__main__":
    main()
