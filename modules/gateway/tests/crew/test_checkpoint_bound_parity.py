"""The host and the gateway must agree on the checkpoint bounds (#10181).

The size limits exist twice on purpose: the host helper refuses before it uploads, and the
gateway refuses before it grants. They are separate deployables -- the helper is stdlib-only
and runs on the guest's Python 3.9 -- so they cannot share an import, and nothing stopped
them drifting.

They drifted. Raising only the host's bounds (#9869, #9949, #9983) moved the owner's refusal
from the box to the gateway, which then refused with a 422 that named neither the limit nor
the size. The box went another four days with no backup and the symptom looked like broken
sync rather than a bound. These assertions fail the moment one side is changed alone.
"""

import re
from pathlib import Path

from src.crew import checkpoint_objects

HOST_HELPER = Path(__file__).parents[3] / "user-services/dev-box/image/checkpoint_crew_host.py"


def _bucket():
    """A bucket double that versions and presigns, so a size refusal is reached on its merits.

    The grant loop presigns the archive before it inspects the manifest, so a stub without
    `generate_presigned_url` would fail for the wrong reason and hide a regression.
    """

    class Bucket:
        def get_bucket_versioning(self, **_):
            return {"Status": "Enabled"}

        def generate_presigned_url(self, *_args, **_kwargs):
            return "https://example.test/object?X-Amz-Algorithm=AWS4-HMAC-SHA256&X-Amz-Signature=abc"

    return Bucket()


def host_bound(name):
    """Read a constant from the host helper as source, without importing it.

    The helper imports guest-only modules, so it is parsed rather than executed; that also
    keeps this test honest about reading the file the image actually installs.
    """
    source = HOST_HELPER.read_text()
    match = re.search(rf"^{name} = (.+)$", source, re.MULTILINE)
    assert match, f"{name} not found in {HOST_HELPER.name}"
    return eval(match.group(1), {"__builtins__": {}})  # noqa: S307 - a literal arithmetic expression in our own file


def test_the_host_helper_exists_where_this_test_expects_it():
    # A moved helper must fail loudly here rather than silently skip the parity check.
    assert HOST_HELPER.is_file(), HOST_HELPER


def test_archive_and_manifest_bounds_match_the_host_helper():
    assert checkpoint_objects.MAX_ARCHIVE_BYTES == host_bound("MAX_ARCHIVE_BYTES")
    assert checkpoint_objects.MAX_MANIFEST_BYTES == host_bound("MAX_MANIFEST_BYTES")


def test_the_bounds_still_fit_a_measured_developer_home():
    """Measured on the owner box 2026-11-14: 17,091 files, 479 MiB archive, 2,956,582-byte manifest.

    The manifest grows with the file count (~173 bytes per path), not the byte size, which is
    why a 1 MiB manifest bound refused every capture while the archive sat well inside its own.
    Guard the floor rather than the exact value, so growth does not need a code change.
    """
    assert checkpoint_objects.MAX_ARCHIVE_BYTES >= 1024 * 1024 * 1024
    assert checkpoint_objects.MAX_MANIFEST_BYTES >= 8 * 1024 * 1024


def test_an_oversize_object_is_refused_with_the_limit_and_the_size():
    """A refusal that cannot name its cause is why this took four days to find."""
    from src.crew.checkpoint_objects import InvalidCheckpointObjectsError, VersionedCheckpointObjects

    store = VersionedCheckpointObjects(_bucket(), "adp-dev-crew-checkpoints-000000000000")
    checkpoint = type("Checkpoint", (), {"owner_key": "a" * 52, "id": "c" * 36})()
    oversize = checkpoint_objects.MAX_MANIFEST_BYTES + 1
    objects = {
        "archive": {"sha256": "a" * 64, "size": 1024},
        "manifest": {"sha256": "b" * 64, "size": oversize},
    }
    try:
        store.grant(checkpoint, objects)
    except InvalidCheckpointObjectsError as error:
        assert "manifest" in error.reason
        assert str(oversize) in error.reason and str(checkpoint_objects.MAX_MANIFEST_BYTES) in error.reason
    else:
        raise AssertionError("an oversize manifest must be refused")


def test_a_corrupt_digest_is_still_refused_without_a_misleading_size_reason():
    from src.crew.checkpoint_objects import InvalidCheckpointObjectsError, VersionedCheckpointObjects

    store = VersionedCheckpointObjects(_bucket(), "adp-dev-crew-checkpoints-000000000000")
    checkpoint = type("Checkpoint", (), {"owner_key": "a" * 52, "id": "c" * 36})()
    objects = {"archive": {"sha256": "not-a-digest", "size": 1024}, "manifest": {"sha256": "b" * 64, "size": 1024}}
    try:
        store.grant(checkpoint, objects)
    except InvalidCheckpointObjectsError as error:
        # No `reason`, so the 422 carries only the stable code: a bad digest is not a bound.
        assert getattr(error, "reason", None) is None
    else:
        raise AssertionError("a corrupt digest must be refused")
