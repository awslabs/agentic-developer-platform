"""Narrow ownership checks for the two catalog acceptance Products."""

import hashlib
import json

from sqlalchemy import select

from src.catalog.models import ContributionHead, ContributionVersion, MembershipHead, MembershipVersion
from src.shared.models.base import utcnow
from src.shared.models.organization import Team, TeamMembership


def validate_team_edit(operation, create, product, project, case, require):
    body = operation.request
    original_team = product.team_id
    patch = body.get("patch")
    selected_team = patch.get("team_id") if isinstance(patch, dict) else None
    require(
        case == "catalog_secondary"
        and body.get("product_id") == product.id
        and body.get("project_id") == project.id
        and isinstance(patch, dict)
        and set(patch) == {"team_id"}
        and isinstance(selected_team, str)
        and (selected_team == original_team or selected_team.startswith("eval-regression-catalog-"))
        and type(body.get("expected_revision")) is int
        and operation.request_hash == hashlib.sha256(json.dumps(body, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
        and operation.session_id is None
        and operation.binding_id is None,
        "Catalog fixture has an unrelated Product edit",
    )


async def validate_catalog_configuration(db, manifest, product, project, configuration, operations, sources, require):
    require(
        len(sources) <= 1 and all(source.kind == "repository" and source.provider == "github" for source in sources),
        "Catalog fixture has unrelated provider resources",
    )
    for operation in operations:
        if operation.operation == "updateProduct":
            team_id = operation.request["patch"]["team_id"]
            if team_id != product.team_id:
                team = await db.get(Team, team_id)
                member = await db.scalar(
                    select(TeamMembership).where(
                        TeamMembership.org_id == manifest["tenant_id"],
                        TeamMembership.team_id == team_id,
                        TeamMembership.user_id == manifest["actor_id"],
                        TeamMembership.is_primary.is_(False),
                    )
                )
                require(
                    team is not None
                    and team.org_id == manifest["tenant_id"]
                    and team.name.startswith("eval-regression-catalog-")
                    and member is not None
                    and member.role == "member",
                    "Catalog private team differs from its dedicated owned membership",
                )
    edits = [operation for operation in operations if operation.operation == "updateProject"]
    require(len(edits) <= 1, "Catalog fixture has more than its selected tracker configuration")
    allowed = {}
    if edits:
        require(len(sources) == 1, "Catalog tracker has no owned source")
        expected_ref = {
            "tenant_id": manifest["tenant_id"],
            "project_id": project.id,
            "source_connection_id": "adp.profile",
            "record_type": "tracker",
            "record_id": sources[0].installation_id,
            "record_revision": "1",
        }
        allowed = {"basic": {"trackers": [expected_ref]}}
        operation = edits[0]
        body = operation.request
        require(
            body.get("product_id") == product.id
            and body.get("project_id") == project.id
            and body.get("patch") == {"configuration": allowed}
            and type(body.get("expected_revision")) is int
            and operation.request_hash == hashlib.sha256(json.dumps(body, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
            and operation.session_id is None
            and operation.binding_id is None,
            "Catalog configuration differs from its exact owned tracker request",
        )
    require(configuration == allowed, "Catalog fixture contains unrelated configuration")
    # Reject retirement while any current relationship still points at this scope.
    # Version records and their immutable audit remain in place after retirement.
    now = utcnow()
    for head_model, version_model, id_column, revision_column, version_id, version_revision in (
        (ContributionHead, ContributionVersion, "id", "revision", "id", "revision"),
        (MembershipHead, MembershipVersion, "relationship_id", "relationship_revision", "relationship_id", "relationship_revision"),
    ):
        heads = (
            await db.scalars(
                select(head_model)
                .where(
                    head_model.tenant_id == manifest["tenant_id"],
                    head_model.product_id == product.id,
                )
                .with_for_update()
            )
        ).all()
        for head in heads:
            row = await db.scalar(
                select(version_model).where(
                    version_model.tenant_id == manifest["tenant_id"],
                    getattr(version_model, version_id) == getattr(head, id_column),
                    getattr(version_model, version_revision) == getattr(head, revision_column),
                )
            )
            require(
                row is not None and row.project_id == project.id and row.valid_to is not None and row.valid_to.replace(tzinfo=now.tzinfo) <= now,
                "Catalog links must close before Product retirement",
            )
