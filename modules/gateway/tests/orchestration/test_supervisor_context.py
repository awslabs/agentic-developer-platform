import base64
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from src.orchestration.supervisor_context import read_context


@pytest.mark.parametrize("provider", ["github", "gitlab"])
async def test_context_uses_verified_issue_branch_head(monkeypatch, provider):
    content = b"One check remains"
    record = {"encoding": "base64", "content": base64.b64encode(content).decode(), "size": len(content)}
    binding = SimpleNamespace(
        provider=provider,
        flow_id="flow",
        node_id="node",
        repo="org/repo",
        provider_repository_id=42,
        pr_number=3,
        provider_instance="https://gitlab.example.test",
    )
    if provider == "github":
        change = {"base": {"repo": {"id": 42}}, "head": {"repo": {"id": 42}, "ref": "issue/3", "sha": "head-sha"}}
        request = AsyncMock(side_effect=[SimpleNamespace(json=lambda: change), SimpleNamespace(json=lambda: record)])
        monkeypatch.setattr("src.orchestration.repository_evaluation_provider.RepositoryEvidenceProvider", lambda: SimpleNamespace(request=request))
    else:
        request = AsyncMock(return_value=record)
        api = SimpleNamespace(merge_request=AsyncMock(return_value={"source_branch": "issue/3", "sha": "head-sha"}), get=request)
        monkeypatch.setattr("src.orchestration.gitlab_provider.GitlabFlowClient.for_binding", AsyncMock(return_value=api))
    result = await read_context(binding)
    assert result["content"] == content.decode()
    assert result["branch"] == "issue/3"
    assert request.call_args.kwargs["params"] == {"ref": "head-sha"}
    assert ".adp/supervisor/flow/node.md" in result["url"]


async def test_github_context_cannot_follow_fork(monkeypatch):
    binding = SimpleNamespace(provider="github", flow_id="flow", node_id="node", repo="org/repo", provider_repository_id=42, pr_number=3)
    request = AsyncMock(return_value=SimpleNamespace(json=lambda: {"base": {"repo": {"id": 42}}, "head": {"repo": {"id": 99}}}))
    monkeypatch.setattr("src.orchestration.repository_evaluation_provider.RepositoryEvidenceProvider", lambda: SimpleNamespace(request=request))
    with pytest.raises(ValueError, match="identity changed"):
        await read_context(binding)
    request.assert_awaited_once()


async def test_missing_context_is_not_provider_failure(monkeypatch):
    binding = SimpleNamespace(provider="github", flow_id="flow", node_id="node", repo="org/repo", provider_repository_id=42, pr_number=3)
    change = {"base": {"repo": {"id": 42}}, "head": {"repo": {"id": 42}, "ref": "issue/3", "sha": "head-sha"}}
    req = httpx.Request("GET", "https://api.github.com/repos/org/repo/contents/checkpoint")
    request = AsyncMock(
        side_effect=[SimpleNamespace(json=lambda: change), httpx.HTTPStatusError("missing", request=req, response=httpx.Response(404, request=req))]
    )
    monkeypatch.setattr("src.orchestration.repository_evaluation_provider.RepositoryEvidenceProvider", lambda: SimpleNamespace(request=request))
    assert (await read_context(binding))["status"] == "not_checkpointed"
