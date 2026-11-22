"""Retrieve hash-pinned upstream hybrid inputs and authenticate the SSM signature."""

import argparse
import hashlib
import json
import re
import subprocess
import tarfile
import tempfile
from pathlib import Path
from urllib.request import urlopen

PIN = Path(__file__).with_name("hybrid-public-inputs.json")
LIMITS = {"source": 60 * 1024**2, "manifest": 8 * 1024**2, "ssm": 30 * 1024**2}


def retrieve(url, expected, output, maximum):
    if not re.fullmatch(r"[a-f0-9]{64}", expected) or not url.startswith("https://"):
        raise ValueError("pinned HTTPS input required")
    if output.exists() or output.is_symlink():
        raise ValueError("output must be a fresh path")
    digest = hashlib.sha256()
    try:
        with urlopen(url, timeout=25) as source, output.open("xb") as sink:
            received = 0
            while chunk := source.read(1024 * 1024):
                received += len(chunk)
                if received > maximum:
                    raise ValueError("upstream input exceeds size limit")
                digest.update(chunk)
                sink.write(chunk)
        if digest.hexdigest() != expected:
            raise ValueError("upstream input differs from pinned bytes")
    except BaseException:
        output.unlink(missing_ok=True)
        raise


def signing_key(source, commit):
    if not re.fullmatch(r"[0-9a-f]{40}", commit):
        raise ValueError("pinned upstream commit required")
    member = f"aws-eks-hybrid-{commit[:7]}/internal/ssm/source.go"
    with tarfile.open(source, "r:gz") as archive:
        try:
            entry = archive.getmember(member)
        except KeyError:
            raise ValueError("pinned SSM signing key unavailable") from None
        if not entry.isfile() or entry.size > 256 * 1024:
            raise ValueError("pinned SSM signing key unavailable")
        file = archive.extractfile(entry)
        if file is None:
            raise ValueError("pinned SSM signing key unavailable")
        content = file.read(256 * 1024)
    match = re.search(
        rb"-----BEGIN PGP PUBLIC KEY BLOCK-----.*?-----END PGP PUBLIC KEY BLOCK-----",
        content,
        re.DOTALL,
    )
    if match is None:
        raise ValueError("pinned SSM signing key unavailable")
    return match.group() + b"\n"


def check_signature(installer, signature, key, fingerprint):
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        (root / "key.asc").write_bytes(key)
        import_result = subprocess.run(
            [
                "gpg",
                "--homedir",
                directory,
                "--batch",
                "--import",
                str(root / "key.asc"),
            ],
            capture_output=True,
            check=False,
            timeout=15,
        )
        if import_result.returncode:
            raise ValueError("pinned signing key cannot be imported")
        verify = subprocess.run(
            [
                "gpg",
                "--homedir",
                directory,
                "--batch",
                "--status-fd",
                "1",
                "--verify",
                str(signature),
                str(installer),
            ],
            capture_output=True,
            check=False,
            timeout=15,
        )
    if verify.returncode or not any(
        line.startswith("[GNUPG:] VALIDSIG " + fingerprint + " ")
        for line in verify.stdout.decode("ascii", errors="replace").splitlines()
    ):
        raise ValueError("pinned SSM installer signature invalid")


def fetch(output):
    pin = json.loads(PIN.read_text())
    if not output.is_dir() or any(output.iterdir()):
        raise ValueError("empty existing output directory required")
    source = output / "eks-hybrid.tar.gz"
    manifest = output / "manifest.yaml"
    installer = output / "ssm-setup-cli"
    signature = output / "ssm-setup-cli.sig"
    retrieve(pin["source_url"], pin["source_sha256"], source, LIMITS["source"])
    retrieve(pin["manifest_url"], pin["manifest_sha256"], manifest, LIMITS["manifest"])
    retrieve(
        pin["ssm_installer_url"], pin["ssm_installer_sha256"], installer, LIMITS["ssm"]
    )
    retrieve(
        pin["ssm_installer_url"] + ".sig", pin["ssm_signature_sha256"], signature, 4096
    )
    check_signature(
        installer,
        signature,
        signing_key(source, pin["source_commit"]),
        pin["ssm_signing_fingerprint"],
    )
    return {
        "source": source,
        "manifest": manifest,
        "ssm": installer,
        "signature": signature,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    result = fetch(parser.parse_args().output)
    print(
        "Verified pinned hybrid source, manifest and signed SSM installer:",
        ", ".join(result),
    )


if __name__ == "__main__":
    main()
