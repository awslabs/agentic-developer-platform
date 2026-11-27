"""Exercise the pinned hybrid CLI and parser offline, without starting init."""

import argparse
import hashlib
import os
import shutil
import subprocess
import tempfile
from pathlib import Path

from upstream import unpack_regular

SOURCE_SHA256 = "f14359f10fd9149a533aa5f87770f542bdc46910087c79cd6c35ff43f1ddc7b3"
SOURCE_PREFIX = "aws-eks-hybrid-ab5348b"


def check(source, go):
    if hashlib.sha256(source.read_bytes()).hexdigest() != SOURCE_SHA256:
        raise ValueError("hybrid source archive differs from pinned upstream")
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory) / "source"
        unpack_regular(source, SOURCE_PREFIX, root)
        environment = {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "HOME": os.environ.get("HOME", "/tmp"),
            "GOTOOLCHAIN": "local",
            "GOPROXY": "off",
            "GOSUMDB": "off",
            "GOFLAGS": "-mod=readonly",
            "CGO_ENABLED": "0",
            "GOOS": "linux",
            "GOARCH": "amd64",
        }
        binary = Path(directory) / "nodeadm"
        subprocess.run(
            [
                str(go),
                "-C",
                str(root),
                "build",
                "-trimpath",
                "-ldflags=-X github.com/aws/eks-hybrid/cmd/nodeadm/version.GitVersion="
                "ab5348b9ea98bb07f93097f07b9db48688486713 "
                "-X github.com/aws/eks-hybrid/internal/aws.manifestUrl=https://hybrid-assets.eks.amazonaws.com/manifest.yaml "
                "-s -w -buildid=",
                "-o",
                str(binary),
                "cmd/nodeadm/main.go",
            ],
            check=True,
            capture_output=True,
            text=True,
            timeout=900,
            env=environment,
        )
        print(
            "hybrid_nodeadm_sha256=" + hashlib.sha256(binary.read_bytes()).hexdigest()
        )
        help_result = subprocess.run(
            [str(binary), "init", "--help"],
            check=True,
            capture_output=True,
            text=True,
            timeout=15,
        )
        if "--config-source" not in help_result.stdout + help_result.stderr:
            raise ValueError("pinned hybrid init lacks fixed config-source transport")
        shutil.copyfile(
            Path(__file__).parent / "hybrid_config_fixture_test.go",
            root / "internal/configprovider/superplane_fixture_test.go",
        )
        subprocess.run(
            [
                str(go),
                "-C",
                str(root),
                "test",
                "./internal/configprovider",
                "-run",
                "TestSuperplaneHybridConfig",
                "-count=1",
            ],
            check=True,
            capture_output=True,
            text=True,
            timeout=120,
            env=environment,
        )
        shutil.copyfile(
            Path(__file__).parent / "hybrid_ssm_fixture_test.go",
            root / "internal/ssm/superplane_fixture_test.go",
        )
        subprocess.run(
            [
                str(go),
                "-C",
                str(root),
                "test",
                "./internal/ssm",
                "-run",
                "TestSuperplaneSSMRestart",
                "-count=1",
            ],
            check=True,
            capture_output=True,
            text=True,
            timeout=360,
            env=environment,
        )
        shutil.copyfile(
            Path(__file__).parent / "hybrid_tracker_fixture_test.go",
            root / "internal/tracker/superplane_fixture_test.go",
        )
        subprocess.run(
            [
                str(go),
                "-C",
                str(root),
                "test",
                "./internal/tracker",
                "-run",
                "TestSuperplaneTrackerSerialization",
                "-count=1",
            ],
            check=True,
            capture_output=True,
            text=True,
            timeout=120,
            env=environment,
        )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, required=True)
    parser.add_argument("--go", type=Path, required=True)
    args = parser.parse_args()
    check(args.source, args.go.resolve())


if __name__ == "__main__":
    main()
