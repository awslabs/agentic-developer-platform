"""Read supervisor checkpoints from the issue's provider-verified work branch.

Only the working agent writes the file through its own checkout. The supervisor
does not push concurrent commits, create branches, or modify reviewed heads.
"""

import base64
from urllib.parse import quote

from .supervisor_contract import context_path


async def read_context(binding):
    path = context_path(binding.flow_id, binding.node_id)
    if binding.provider == "gitlab":
        from .gitlab_provider import GitlabFlowClient

        api = await GitlabFlowClient.for_binding(binding)
        change = await api.merge_request(binding.pr_number)
        branch, head = change["source_branch"], change["sha"]
        record = await api.get(f"/repository/files/{quote(path, safe='')}", params={"ref": head}, absent=True)
        url = f"{binding.provider_instance}/{binding.repo}/-/blob/{quote(branch, safe='')}/{path}"
    else:
        from .repository_evaluation_provider import RepositoryEvidenceProvider

        api = RepositoryEvidenceProvider()
        change = (await api.request(binding, "GET", f"/repos/{binding.repo}/pulls/{binding.pr_number}")).json()
        if any(change[side]["repo"]["id"] != binding.provider_repository_id for side in ("base", "head")):
            raise ValueError("Supervisor checkpoint repository identity changed")
        branch, head = change["head"]["ref"], change["head"]["sha"]
        url = f"https://github.com/{binding.repo}/blob/{quote(branch, safe='')}/{path}"
        import httpx

        try:
            response = await api.request(binding, "GET", f"/repos/{binding.repo}/contents/{path}", params={"ref": head}, max_bytes=16384)
            record = response.json()
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code != 404:
                raise
            record = None
    if record is None:
        return {"status": "not_checkpointed", "branch": branch, "head": head, "url": url}
    if record.get("encoding") != "base64" or not 0 <= record.get("size", -1) <= 8192 or len(record.get("content", "")) > 12000:
        raise ValueError("Supervisor checkpoint exceeds the bounded context contract")
    content = base64.b64decode(record["content"])
    if len(content) != record["size"]:
        raise ValueError("Supervisor checkpoint size mismatch")
    return {"status": "read", "branch": branch, "head": head, "url": url, "content": content.decode("utf-8")}
