"""Product CI consent stored in the existing, revisioned Product profile.

The UI selects named environments, never AWS role ARNs. A connection owner can
delegate its existing role to protected CI jobs in this Product. Each grant pins
the environment, source relationship and verified connection; moving or changing
any of those requires new consent. Repository configuration stays native GitLab.
"""

from __future__ import annotations

import hashlib
import json

from fastapi import HTTPException

from src.auth.aws_connection_authority import verified_connection_evidence
from src.gitlab.ci_schema import CiSettings
from src.gitlab.homes import login_identity
from src.knowledge.product_access import require_product_access
from src.products.shared_profile import environments, product_bindings, resource_id
from src.products.source_routes import connection_access


def fingerprint(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":"), default=str).encode()).hexdigest()


def authority_snapshot(binding, relationship, credential, environment):
    return fingerprint(
        {
            "binding": [binding.id, binding.generation, binding.credential_id, binding.namespace, binding.native_id],
            "relationship": [relationship.id, relationship.relationship_revision, relationship.product_id],
            "connection": verified_connection_evidence(credential),
            "environment": environment,
        }
    )


def can_delegate(credential, principal_id, product):
    """Personal connections belong to their owner; shared ones to this Product."""
    if getattr(credential, "product_id", None) is None:
        return credential.user_id == principal_id
    return credential.product_id == product.id and product.owner_user_id == principal_id


async def candidates(db, actor, product, resources, settings):
    """Only current, visible, verified AWS environment connections are selectable."""
    named = environments(settings, resources)
    rows = await product_bindings(db, product)
    result = {}
    for eid, environment in named.items():
        choices = []
        for binding, relationship in rows:
            if (binding.provider, binding.kind, resource_id(binding)) != ("aws", "environment", environment.get("resource_id")):
                continue
            if binding.status != "healthy":
                continue
            credential = await connection_access(db, actor, binding, refresh=True)
            if credential is None or credential.credential_type != "aws_role":
                continue
            if (credential.scopes or {}).get("account_id") != binding.namespace:
                continue
            choices.append((binding, relationship, credential))
        if choices:
            result[eid] = (environment, choices)
    return result


async def configure(db, actor, product, requested, resources, settings):
    access = await require_product_access(db, actor, product.id, write=True)
    if actor.account_type != "human" or actor.auth_source != "jwt":
        raise HTTPException(403, detail={"code": "gitlab_ci_human_required"})
    from src.shared.models.organization import User

    member = await db.get(User, access.member_id, populate_existing=True)
    identity = await login_identity(db, member)
    if identity is None:
        raise HTTPException(403, detail={"code": "gitlab_ci_human_required"})
    available = await candidates(db, actor, product, resources, settings)
    old = (settings.get("gitlab_ci") or {}).get("grants", {})
    visible = environments(settings, resources)
    # A member editing the visible profile must not erase another owner's hidden
    # environment grants. Runtime still rechecks those grants before each use.
    grants = {eid: grant for eid, grant in old.items() if eid not in visible and eid not in available}
    for eid in CiSettings.model_validate(requested).environments:
        if eid not in available:
            raise HTTPException(409, detail={"code": "gitlab_ci_environment_unavailable"})
        environment, choices = available[eid]
        previous = old.get(eid)
        if previous and any(
            previous.get("authority") == authority_snapshot(binding, relationship, credential, environment)
            and can_delegate(credential, previous.get("authorized_by"), product)
            for binding, relationship, credential in choices
        ):
            grants[eid] = previous
            continue
        owned = [(binding, relationship, credential) for binding, relationship, credential in choices if can_delegate(credential, member.id, product)]
        if len({credential.id for _, _, credential in owned}) != 1:
            raise HTTPException(403, detail={"code": "gitlab_ci_connection_owner_required"})
        binding, relationship, credential = owned[0]
        grants[eid] = {
            "binding_id": binding.id,
            "credential_id": credential.id,
            "authorized_by": member.id,
            "subject": identity["subject"],
            "authority": authority_snapshot(binding, relationship, credential, environment),
        }
    return {"grants": grants}


async def view(db, actor, product, resources, settings):
    available = await candidates(db, actor, product, resources, settings) if actor.account_type == "human" else {}
    from src.product_onboarding.source_discovery import connection_actor

    principal = await connection_actor(db, actor)
    grants = (settings.get("gitlab_ci") or {}).get("grants", {})
    return {
        "environments": [
            {
                "id": eid,
                "name": environment["name"],
                "authorized": eid in grants
                and any(
                    grants[eid].get("authority") == authority_snapshot(binding, relation, credential, environment)
                    and can_delegate(credential, grants[eid].get("authorized_by"), product)
                    for binding, relation, credential in choices
                ),
                "can_authorize": principal is not None
                and len({credential.id for _, _, credential in choices if can_delegate(credential, principal.user_id, product)}) == 1,
            }
            for eid, (environment, choices) in available.items()
        ],
    }
