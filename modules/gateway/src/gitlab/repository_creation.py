"""Create one private repository in a server-resolved Product GitLab namespace."""

from urllib.parse import quote

from fastapi import HTTPException

from src.gitlab.managed_source import native_oauth, response_json, validate_repository
from src.product_onboarding.repository_creation import repository_marker


async def create_or_reconcile(connection, name, operation_id):
    # The persisted operation marker distinguishes our interrupted create from
    # an unrelated repository with the same name. Never adopt by name alone.
    marker = f"<!-- {repository_marker(operation_id)} -->"
    path = connection.full_path + "/" + name
    endpoint = connection.instance_url + "/api/v4/projects"
    async with native_oauth(connection) as (client, authorization):
        row, _ = await response_json(client, "GET", endpoint + "/" + quote(path, safe=""), headers=authorization, missing_ok=True)
        if row is None:
            await response_json(
                client,
                "POST",
                endpoint,
                expected=201,
                headers=authorization,
                json={
                    "name": name,
                    "path": name,
                    "namespace_id": connection.group_id,
                    "visibility": "private",
                    "initialize_with_readme": True,
                    "description": marker,
                    # Hosting does not select automatic CI or instance runners.
                    # Explicit .gitlab-ci.yml jobs can use a separately set up
                    # group runner without changing these project defaults.
                    "auto_devops_enabled": False,
                    "shared_runners_enabled": False,
                    "group_runners_enabled": True,
                },
            )
            row, _ = await response_json(client, "GET", endpoint + "/" + quote(path, safe=""), headers=authorization)
        validate_repository(connection, row)
        if (
            row.get("path_with_namespace") != path
            or row.get("description") != marker
            or row.get("creator_id") != connection.native_user_id
            or row.get("visibility") != "private"
            or row.get("archived") is not False
        ):
            raise HTTPException(409, detail={"code": "gitlab_repository_name_taken"})
        # Verify the independent GET, including an interrupted owned creation.
        # Missing/hidden settings are unknown, never a confirmed false value.
        # This check does not govern existing bindings or completed replays.
        if (
            row.get("auto_devops_enabled") is not False
            or row.get("shared_runners_enabled") is not False
            or row.get("group_runners_enabled") is not True
        ):
            raise HTTPException(409, detail={"code": "gitlab_repository_ci_defaults_unverified"})
        return row
