"""Small real Git source archives for the guest-image and shell-boundary tests."""

import importlib.util
from pathlib import Path
import shutil
import subprocess

ROOT = Path(__file__).resolve().parents[4]
SCRIPTS = ROOT / "modules/user-services/dev-box/scripts"
SPEC = importlib.util.spec_from_file_location("dev_box_image_source", SCRIPTS / "image_source.py")
SOURCE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(SOURCE)


def source_tree(root):
    for name in SOURCE.INPUTS:
        original = ROOT / name
        target = root / name
        if original.is_dir():
            target.mkdir(parents=True, exist_ok=True)
            (target / "fixture.txt").write_text("source fixture\n")
        else:
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy(original, target)
    pins = f"{SOURCE.MODULE}/image/crew-bundle.pins"
    shutil.copy(ROOT / pins, root / pins)
    wrapper = f"{SOURCE.MODULE}/image/run_packer.py"
    shutil.copy(ROOT / wrapper, root / wrapper)
    # Concrete runtime inputs, including additions inside inventoried roots.
    for name in (
        f"{SOURCE.MODULE}/image/restore_crew_host.py",
        f"{SOURCE.AGENT}/src/complex-task-chat/crew-dashboard-custody.ts",
        f"{SOURCE.AGENT}/kirocrew-clients/package-lock.json",
        "modules/gateway/cli/adp",
    ):
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("guest runtime fixture\n")
    return root


def git(root, *args):
    return subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True).stdout.decode().strip()


def commit(root):
    git(root, "add", ".")
    git(root, "-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "-qm", "fixture")
    return git(root, "rev-parse", "HEAD")


def source_repo(root):
    source_tree(root)
    git(root, "init", "-q")
    commit(root)
    return root
