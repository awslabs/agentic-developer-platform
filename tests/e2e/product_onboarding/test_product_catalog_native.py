"""The independent native reader refuses stale, foreign and oversized evidence."""

import json
from types import SimpleNamespace

import pytest

from tests.e2e.product_onboarding.product_catalog_native import NativeWorkReader


@pytest.mark.parametrize("fault", [None, "revision", "node", "number", "pr", "redirect", "oversized", "foreign_project", "foreign_actor"])
def test_native_reads_use_exact_repository_node_and_revision(fault):
    works = [{"repository_id": "123", "number": n, "node_id": f"node-{n}",
              "project_id": f"project-{n}", "updated_at": "2026-11-14T00:00:00Z"} for n in (1, 2)]
    record = {"node_id": "node-1", "number": 1, "updated_at": works[0]["updated_at"]}
    if fault in ("revision", "node", "number"):
        record[{"revision": "updated_at", "node": "node_id", "number": "number"}[fault]] = "changed"
    if fault == "pr":
        record["pull_request"] = {}
    if fault == "oversized":
        record["body"] = "x" * 65536

    class Response:
        status_code = 302 if fault == "redirect" else 200

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def iter_content(self, **kwargs):
            yield json.dumps(record).encode()

    def get(url, **options):
        assert url == "https://api.github.com/repositories/123/issues/1"
        assert options["headers"]["Authorization"] == "Bearer fictional-token"
        assert options["allow_redirects"] is False and options["stream"] is True
        return Response()

    reader = NativeWorkReader({"GITHUB_REPOSITORY_ID": "123", "GH_TOKEN": "fictional-token"},
                             {"actor_id": "owner", "tenant_id": "tenant"}, works,
                             http=SimpleNamespace(get=get))
    product = {"project_id": "foreign" if fault == "foreign_project" else "project-1", "work_id": "node-1"}
    session = {"actor_id": "foreign" if fault == "foreign_actor" else "owner", "tenant_id": "tenant"}
    if fault:
        with pytest.raises(ValueError):
            reader(product, session)
    else:
        assert reader(product, session) == [{"id": "node-1", "project_id": "project-1", "revision": works[0]["updated_at"]}]
    assert "fictional-token" not in repr(reader)
