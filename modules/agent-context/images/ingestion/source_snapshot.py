"""Private per-attempt Git workspace; never reuse persistent source metadata."""

from contextlib import contextmanager
from pathlib import Path
import shutil
import tempfile


@contextmanager
def source_snapshot(scratch_base: str, persistent_roots: tuple[str, ...]):
    root = Path(scratch_base).resolve(strict=True)
    if not root.is_dir() or not root.is_relative_to(Path("/tmp").resolve()):
        raise ValueError("SCRATCH_BASE must resolve beneath bounded /tmp")
    if any(root.is_relative_to(Path(p).resolve()) for p in persistent_roots):
        raise ValueError("Scratch cannot overlap persistent state/source")
    owned = Path(tempfile.mkdtemp(prefix="ingest-source-", dir=root))
    try:
        yield str(owned / "source")
    finally:
        # Delete only the exact private directory allocated by this invocation.
        shutil.rmtree(owned)


@contextmanager
def regular_source_snapshot(snapshot: str):
    """Prepare source-only parsing without following repository symlinks.

    The caller must disclose omitted aliases in its publication coverage. The
    ordinary parser gate still rejects any symlink that survives this copy.
    """
    root = Path(snapshot).resolve(strict=True)
    omitted = []

    def ignore(directory, names):
        skipped = []
        for name in names:
            path = Path(directory, name)
            if name == ".git":
                skipped.append(name)
            elif path.is_symlink():
                skipped.append(name)
                omitted.append(path.relative_to(root).as_posix())
        return skipped

    with tempfile.TemporaryDirectory(prefix="product-regular-source-") as work:
        destination = Path(work, "source")
        # Never dereference a link introduced between inspection and copying.
        shutil.copytree(root, destination, symlinks=True, ignore=ignore)
        yield str(destination), sorted(omitted)
