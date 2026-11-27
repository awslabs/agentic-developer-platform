"""The Crew action stays hidden until its complete deployment is enabled."""

import pytest

from src.features.routes import get_features


@pytest.mark.asyncio
async def test_crew_dashboard_requires_its_proxy_and_origin_with_chat_retired(monkeypatch):
    monkeypatch.setenv("FEATURE_CHAT_ENABLED", "false")
    monkeypatch.setenv("FEATURE_ASSISTANT_UI_ENABLED", "false")
    for name in ("FEATURE_CREW_DASHBOARD", "CREW_PROXY_ENABLED", "CREW_DASHBOARD_ORIGIN"):
        monkeypatch.delenv(name, raising=False)
    assert (await get_features())["features"]["crew_dashboard"] is False

    monkeypatch.setenv("FEATURE_CREW_DASHBOARD", "true")
    monkeypatch.setenv("CREW_PROXY_ENABLED", "true")
    monkeypatch.setenv("CREW_DASHBOARD_ORIGIN", "https://crew.example.test")
    assert (await get_features())["features"]["crew_dashboard"] is True
    assert (await get_features())["features"]["chat"] is False
    assert (await get_features())["features"]["assistant_ui"] is False

    for name in ("FEATURE_CREW_DASHBOARD", "CREW_PROXY_ENABLED", "CREW_DASHBOARD_ORIGIN"):
        monkeypatch.delenv(name)
        assert (await get_features())["features"]["crew_dashboard"] is False
        monkeypatch.setenv(name, "https://crew.example.test" if name == "CREW_DASHBOARD_ORIGIN" else "true")
