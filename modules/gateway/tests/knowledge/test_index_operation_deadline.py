from datetime import UTC, datetime, timedelta

import pytest
from adp_platform_common.understanding import IndexRequest

from src.knowledge import index_request_routes as routes


@pytest.mark.parametrize("compute_seconds,deadline_seconds", [(300, 5100), (3600, 5400), (7200, 9000)])
def test_operation_recovery_does_not_fence_admitted_worker_before_its_budget(monkeypatch, compute_seconds, deadline_seconds):
    now = datetime(2026, 1, 1, tzinfo=UTC)
    monkeypatch.setattr(routes, "utcnow", lambda: now)
    request = IndexRequest(
        project_id="project",
        profile_revision="1",
        configuration_revision=1,
        sources=[{"source_id": "source", "binding_generation": 1, "native_revision": "revision"}],
        idempotency_key="test-budget-deadline",
    )
    operation = routes.new_index_operation("tenant", "product", "actor", request, {"source": "asset"}, compute_seconds=compute_seconds)
    assert operation.retry_at == now + timedelta(seconds=deadline_seconds)
    assert operation.retry_at > now + timedelta(seconds=compute_seconds + 1200)
    assert operation.expires_at == now + timedelta(days=1)
    assert operation.request == request.model_dump(mode="json")
