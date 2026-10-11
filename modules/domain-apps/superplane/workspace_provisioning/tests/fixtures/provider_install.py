"""Real provider-install probe; run with /tmp limited to 64 MiB and a writable /work.

Uses only public provider downloads and fixture credentials, with backend disabled.
The baseline worker fails downloading AWS; the candidate preserves its lock file
and removes private scratch after installing both pinned providers.
"""

import hashlib
import shutil
import tempfile
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

from workspace_provisioning.process import WorkerProcesses
from workspace_provisioning.terraform import workspace_source


def main():
    credentials = SimpleNamespace(
        _expiry_time=datetime.now(UTC) + timedelta(hours=1),
        get_frozen_credentials=lambda: SimpleNamespace(
            access_key="fixture-access",
            secret_key="fixture-secret",
            token="fixture-token",
        ),
    )
    with tempfile.TemporaryDirectory(dir="/work") as directory:
        root = Path(directory)
        module = root / "module"
        module.mkdir()
        for name in ("versions.tf", ".terraform.lock.hcl"):
            shutil.copyfile(workspace_source() / name, module / name)
        lock = module / ".terraform.lock.hcl"
        before = hashlib.sha256(lock.read_bytes()).hexdigest()
        process = WorkerProcesses(
            binaries={"terraform": "/usr/local/bin/terraform"},
            directory=root,
            session=SimpleNamespace(get_credentials=lambda: credentials),
            region="us-east-1",
            verify=lambda: None,
        )
        result = process.run(
            [
                "terraform",
                "init",
                "-backend=false",
                "-input=false",
                "-lockfile=readonly",
                "-no-color",
            ],
            cwd=module,
            timeout=300,
        )
        print(result.stdout)
        print(result.stderr)
        assert result.returncode == 0, "provider installation failed"
        assert hashlib.sha256(lock.read_bytes()).hexdigest() == before
        assert {p.name for p in root.iterdir()} <= {
            "module",
            ".terraform.d",
        }, "command scratch was retained"
        print("Pinned providers installed; lock preserved; private scratch removed.")


if __name__ == "__main__":
    main()
