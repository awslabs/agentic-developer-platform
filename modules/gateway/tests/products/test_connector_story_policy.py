"""Policy identities must match the pinned Go story decoder exactly."""

import hashlib

import pytest

from src.internal.connector_story_policy import story_revision


@pytest.mark.parametrize(
    "timestamp,expected",
    [
        ("2026-11-23T14:20:00-05:00", "2026-11-23T19:20:00Z"),
        ("2026-11-23T19:20:00.123456789Z", "2026-11-23T19:20:00.123456789Z"),
        ("2026-11-23T19:20:00.120000000+0000", "2026-11-23T19:20:00.12Z"),
    ],
)
def test_provider_revision_matches_go_utc_nanoseconds(timestamp, expected):
    assert story_revision({"updated_at": timestamp}, b"unused") == expected


def test_observation_identity_hashes_original_bytes():
    for raw in (b'{"id":7}', b'{ "id":7 }'):
        assert story_revision({}, raw) == hashlib.sha256(raw).hexdigest()
    with pytest.raises(ValueError):
        story_revision({"updated_at": "not-a-date"}, b"unused")
