"""Read site labels through an existing, verified owner grant."""

from datetime import UTC, datetime
from urllib.parse import urlsplit

from fastapi import HTTPException
from sqlalchemy import select

from src.shared.identity.atlassian_readiness import verified_connection_attempt
from src.shared.models.vault import OAuthConnectionBinding, UserCredential


async def current_metadata_binding(db, *, user_id, tenant_id, revision, config_revision, connection_id=None):
    credential = await db.scalar(
        select(UserCredential)
        .where(
            UserCredential.org_id == tenant_id,
            UserCredential.user_id == user_id,
            UserCredential.service == "atlassian-mcp",
            UserCredential.provider == "agentcore-identity",
        )
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    binding = await db.get(OAuthConnectionBinding, credential.id, populate_existing=True) if credential else None
    proof = await verified_connection_attempt(db, credential=credential, binding=binding, config_revision=config_revision)
    if (
        proof is None
        or binding.revision != revision
        or connection_id is not None
        and connection_id != credential.id
        or not isinstance(credential.scopes, dict)
        or not isinstance(credential.scopes.get("oauth_scopes"), list)
        or not credential.scopes["oauth_scopes"]
    ):
        raise HTTPException(409, detail={"error": "connection_changed"})
    return credential, binding, proof


async def refresh_scopes(db, *, claims, attempt, config_revision):
    refresh = claims["metadata_refresh"]
    if (
        type(refresh) is not dict
        or set(refresh) != {"connection_id", "binding_revision"}
        or any(not isinstance(value, str) or not value for value in refresh.values())
        or claims["config_revision"] != config_revision
        or attempt is None
        or attempt.consumed_at is None
        or attempt.superseded_at is not None
    ):
        raise HTTPException(403, detail={"error": "invalid_consent"})
    credential, _, proof = await current_metadata_binding(
        db,
        user_id=claims["user_id"],
        tenant_id=claims["tenant_id"],
        revision=refresh["binding_revision"],
        connection_id=refresh["connection_id"],
        config_revision=config_revision,
    )
    if proof != attempt.state_digest or credential.scopes["oauth_scopes"] != attempt.requested_scopes:
        raise HTTPException(403, detail={"error": "invalid_consent"})
    return credential.scopes["oauth_scopes"]


def display_details(binding):
    cached = binding.display_metadata or {}
    sites = cached.get("sites", {}) if cached.get("revision") == binding.revision else {}
    return [
        {
            "id": site["site_id"],
            "name": sites.get(site["site_id"], {}).get("name", site.get("display_name")),
            "url": sites.get(site["site_id"], {}).get("url", site.get("display_url")),
        }
        for site in binding.observed_resources or []
    ]


def site_labels(observation, binding):
    """Only enrich already observed sites; labels never become routing authority."""
    if observation.provider_user_id != binding.provider_account_id:
        raise HTTPException(403, detail={"error": "observation_mismatch"})
    observed = {site.site_id: site for site in observation.sites}
    if len(observed) != len(observation.sites):
        raise HTTPException(403, detail={"error": "observation_mismatch"})
    labels = {}
    for saved in binding.observed_resources or []:
        site = observed.get(saved["site_id"])
        if site is None:
            continue
        name, url = site.display_name, site.display_url
        if not isinstance(name, str) or not 0 < len(name.strip()) <= 200 or not name.isprintable():
            name = None
        else:
            name = name.strip()
        try:
            parsed = urlsplit(url or "")
            if (
                parsed.scheme != "https"
                or not parsed.hostname
                or parsed.username
                or parsed.password
                or parsed.port not in (None, 443)
                or parsed.path not in ("", "/")
                or parsed.query
                or parsed.fragment
            ):
                url = None
            else:
                url = "https://" + parsed.hostname
        except ValueError:
            url = None
        if name or url:
            labels[site.site_id] = {"name": name, "url": url}
    return {"revision": binding.revision, "observed_at": datetime.now(UTC).isoformat(), "sites": labels}
