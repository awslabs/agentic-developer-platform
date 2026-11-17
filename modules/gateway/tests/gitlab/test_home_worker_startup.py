"""The dedicated worker must boot without the gateway's authentication secrets."""

import os
import subprocess
import sys
from pathlib import Path
from unittest.mock import AsyncMock

import pytest


def test_worker_import_does_not_initialize_gateway_authentication():
    environment = dict(os.environ)
    environment.pop("BG_TOKEN_SECRET_KEY", None)
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            "import sys; import src.gitlab.home_worker; "
            "from src.agentauth.root_bindings import root_bindings; "
            "root_bindings('[]'); assert 'src.auth.middleware' not in sys.modules",
        ],
        cwd=Path(__file__).resolve().parents[2],
        env=environment,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stderr


@pytest.mark.asyncio
@pytest.mark.parametrize("duration, expected_pause", [(2, 28), (151, 1)])
async def test_worker_cadence_does_not_add_thirty_seconds_to_long_sweeps(monkeypatch, duration, expected_pause):
    from src.gitlab import home_worker

    class StopLoopError(Exception):
        pass

    times = iter([100, 100 + duration])
    reconcile = AsyncMock()
    pause = AsyncMock(side_effect=StopLoopError)
    monkeypatch.setattr(home_worker, "monotonic", lambda: next(times))
    monkeypatch.setattr(home_worker, "reconcile_once", reconcile)
    monkeypatch.setattr(home_worker.asyncio, "sleep", pause)
    with pytest.raises(StopLoopError):
        await home_worker.main()
    reconcile.assert_awaited_once()
    pause.assert_awaited_once_with(expected_pause)
