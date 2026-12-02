FROM 879318057152.dkr.ecr.us-east-1.amazonaws.com/adp-superplane-skypilot@sha256:f794f5fbf71042bc6c659bd040b014991d216e30f3145224c5f885890f7c7649 AS high-maintenance
FROM 879318057152.dkr.ecr.us-east-1.amazonaws.com/adp-superplane-skypilot@sha256:46c383b2c236e48d58734e26a44da734a0ef6b7baf6cdb867430bfdbf4d92a86 AS rsync-security
FROM 879318057152.dkr.ecr.us-east-1.amazonaws.com/adp-dev-agent-context-deepwiki@sha256:782f7587ec1a803231eb0fa38518975842d1748df09a6b20f179af1caedf823b AS curl-security
FROM 879318057152.dkr.ecr.us-east-1.amazonaws.com/adp-superplane-skypilot@sha256:2ea72b3f76d6e2f8b584c9ec780811a14bc94dc983d94382bc751363bb59a020 AS openssh-security
# Official CPython patch release on the same Debian Trixie ABI. Keep SkyPilot's
# provider packages; do not copy the official image's pip/site-packages tree.
FROM public.ecr.aws/docker/library/python:3.10.22-slim@sha256:6ff506466f8b1e981719b468cc0023b8ef000b983cdec0eafe119d01f379e31d AS python-security
RUN rm -rf /usr/local/lib/python3.10/site-packages

# Preserve the reviewed S03 SkyPilot 0.12.3 + setuptools artifact and its
# maintained distro and Python dependency fixes. Do not restart from :latest.
FROM 879318057152.dkr.ecr.us-east-1.amazonaws.com/adp-superplane-skypilot@sha256:f8d893cfabadff1946f7ccb8e2c0ba002322d1bfb0ee416cf6ce039f45de55ec

USER root
# The final maintenance layer supplies the patched kubectl 1.35.9 build.
ENV DEBIAN_FRONTEND=noninteractive
RUN apt-get update && apt-get -y upgrade \
    && apt-get clean && rm -rf /var/lib/apt/lists/*

COPY requirements-security.txt /opt/adp-security/requirements-security.txt
RUN python -m pip install --no-cache-dir --index-url https://pypi.org/simple \
    -r /opt/adp-security/requirements-security.txt \
    && python -m pip check

# Replace the complete old stdlib, including obsolete files and bytecode, while
# retaining ABI-compatible cp310 third-party wheels from the provider environment.
RUN find /usr/local/lib/python3.10 -mindepth 1 -maxdepth 1 ! -name site-packages -exec rm -rf {} +
COPY --from=python-security /usr/local/bin/python3.10 /usr/local/bin/python3.10
COPY --from=python-security /usr/local/lib/libpython3.10.so.1.0 /usr/local/lib/libpython3.10.so.1.0
COPY --from=python-security /usr/local/lib/libpython3.so /usr/local/lib/libpython3.so
COPY --from=python-security /usr/local/lib/python3.10/ /usr/local/lib/python3.10/
COPY --from=python-security /usr/local/include/python3.10/ /usr/local/include/python3.10/
ENV PYTHON_VERSION=3.10.22 \
    PYTHON_SHA256=c61fe9b1a1a7ec2a0b0388e664187c378a5325a89e3606d220abf5bdfccb2543
RUN python -m pip check && python -c "import sys, ssl, sqlite3, bz2, lzma, ctypes; assert sys.version_info[:3] == (3, 10, 22)"

# Preserve all three SSH packages with the reviewed critical/high backports.
COPY --from=openssh-security /out/ /tmp/adp-openssh-packages/
RUN python - <<'PYTHON'
import grp, os, pwd, subprocess, shutil
from pathlib import Path
root = Path('/tmp/adp-openssh-packages')
packages = sorted(root.glob('openssh-*.deb'))
assert len(packages) == 3
existing = set(Path('/etc/ssh').glob('ssh_host_*'))
subprocess.run(['dpkg', '--force-confold', '-i', *map(str, packages)], check=True, env={**os.environ, 'DEBIAN_FRONTEND': 'noninteractive'})
for path in set(Path('/etc/ssh').glob('ssh_host_*')) - existing:
    path.unlink()
for name in ['openssh-client', 'openssh-server', 'openssh-sftp-server']:
    assert subprocess.check_output(['dpkg-query', '-W', '-f=${Version}', name], text=True) == '1:10.0p1-7+deb13u4+adp.security.2'
out = Path('/opt/adp-openssh-security')
out.mkdir(exist_ok=True, parents=True)
for name in ['source-lock.json', 'NOTICE', 'patched-source-sha256.txt']:
    shutil.copyfile(root / name, out / name)
shutil.copytree(root / 'source-authentication', out / 'source-authentication', dirs_exist_ok=True)
shutil.rmtree(root)
# Native SSH requires a passwd entry for the deployment's existing UID/GID1000.
try:
    pwd.getpwuid(1000)
except KeyError:
    try:
        grp.getgrgid(1000)
    except KeyError:
        subprocess.run(['groupadd', '--gid', '1000', 'sky'], check=True)
    subprocess.run(['useradd', '--uid', '1000', '--gid', '1000', '--create-home', '--home-dir', '/home/sky', '--shell', '/bin/sh', 'sky'], check=True)
PYTHON

# Apply after apt upgrades so distribution packages cannot replace the fix.
COPY --from=curl-security /out/ /tmp/adp-curl/
RUN dpkg -i /tmp/adp-curl/*.deb && ldconfig && rm -rf /tmp/adp-curl
COPY --from=curl-security /licenses/ /opt/adp-curl-security/

# Keep the reviewed rsync fix in the normal recipe as well as its derivative.
COPY --from=rsync-security /out/rsync.deb /tmp/adp-rsync.deb
RUN echo 'a216c57ce614e07105150235a9eee2612e7799856486e2917fc92c65f73d46d1  /tmp/adp-rsync.deb' | sha256sum -c - \
    && dpkg -i /tmp/adp-rsync.deb && rm /tmp/adp-rsync.deb
COPY --from=rsync-security /provenance/ /opt/adp-rsync-security/

# Apply the same offline, checksum-locked maintenance to every SkyPilot variant.
# The installer rejects unreviewed inputs and checks the full provider environment.
RUN --network=none --mount=type=bind,from=high-maintenance,source=/,target=/maintenance-input \
    python3 /maintenance-input/maintenance/install.py /maintenance-input

ADD --checksum=sha256:8ff60b16ff13c80a9a2a6fbe133fb23955834bbe493739f8e8ff3d9f6294de1b \
    https://files.pythonhosted.org/packages/a5/2c/11807bcb20e18c376d9e182323afb3906013068043377a570c8c78401c89/skypilot-0.14.3-py3-none-any.whl /tmp/skypilot-0.14.3-py3-none-any.whl
RUN --network=none python -m pip install --no-index --no-deps /tmp/skypilot-0.14.3-py3-none-any.whl \
    && rm /tmp/skypilot-0.14.3-py3-none-any.whl \
    && python -m pip check \
    && python -c "import sky, ssl, OpenSSL, cryptography, anyio; assert sky.__version__ == '0.14.3'"

# The pinned upstream adapter uses the SDK's explicit Spot pricing model.
ADD --checksum=sha256:954c86cc7420781280053e6885261f7de5ef65a2782e43116f76ecfb22919cac \
    https://files.pythonhosted.org/packages/f5/72/3ffe22c5eaffa277c4d6f832608c51400d0394f70267226cd24301d168b9/nebius-0.6.12-py3-none-any.whl /tmp/nebius-0.6.12-py3-none-any.whl
RUN --network=none python3 -m pip install --no-index --no-deps /tmp/nebius-0.6.12-py3-none-any.whl \
    && rm /tmp/nebius-0.6.12-py3-none-any.whl && python3 -m pip check

COPY protect_request_state.py /opt/adp-skypilot/protect_request_state.py
RUN --network=none python /opt/adp-skypilot/protect_request_state.py

COPY high-maintenance/distrust_system_root.py /opt/adp-system-ca-security/distrust_system_root.py
RUN --network=none python /opt/adp-system-ca-security/distrust_system_root.py

# Bounded native SkyPilot plugin: provider metadata and reviewed hybrid steps.
COPY nebius_backend.py /opt/adp-skypilot/nebius_backend.py
COPY aws_hybrid_backend.py /opt/adp-skypilot/aws_hybrid_backend.py
COPY aws_native_placement.py /opt/adp-skypilot/aws_native_placement.py
COPY hybrid/ /opt/adp-skypilot/hybrid/
COPY plugins.yaml /opt/adp-skypilot/plugins.yaml
RUN --network=none python - <<'PYTHON'
import hashlib, json, pathlib, site
root = pathlib.Path('/opt/adp-skypilot')
for name, expected in json.loads((root/'hybrid/manifest.json').read_text()).items():
    assert hashlib.sha256((root/'hybrid'/(name+'.py')).read_bytes()).hexdigest() == expected
pathlib.Path(site.getsitepackages()[0], 'adp-skypilot-plugin.pth').write_text(str(root)+'\n')
PYTHON
ENV SKYPILOT_SERVER_PLUGINS_CONFIG=/opt/adp-skypilot/plugins.yaml
