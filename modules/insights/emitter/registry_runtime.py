"""Authenticated native registry routes backed by source APIs and durable evidence."""

import json
import hashlib
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import quote, urlencode, urlsplit
from urllib.request import Request, build_opener

from fastapi import APIRouter, Depends, Header, HTTPException
from jsonschema import Draft202012Validator, FormatChecker
from pydantic import BaseModel, ConfigDict

from registry_adapter import (AdmissionError, AuthorizationDenied, CatalogAPI, CatalogRevisionUnavailable,
                              NoCatalogRedirect, ProfileAPI, ProfileCursorUnavailable, RegistryAdapter)


SCHEMA_PATH = Path(__file__).with_name("registry-admission.schema.json")
if not SCHEMA_PATH.exists():
    SCHEMA_PATH = Path(__file__).resolve().parents[1] / "schemas/registry/v1/admission.schema.json"
SCHEMA = json.loads(SCHEMA_PATH.read_text())
VALIDATOR = Draft202012Validator(SCHEMA, format_checker=FormatChecker())


class ValidatingSink:
    def __init__(self, sink):
        self.sink = sink
        self.quarantined = False
        self.pending = {}

    def admit(self, revision, fact):
        if list(VALIDATOR.iter_errors(fact)):
            raise AdmissionError("invalid registry fact")
        existing = self.sink.existing_fact(fact)
        if existing is None:
            self.pending[revision] = fact
        return existing

    def flush(self, facts):
        for revision, fact in self.pending.items():
            existing = self.sink.admit(revision, fact)
            if existing is not None and self.immutable(existing) != self.immutable(fact):
                self.quarantine({"tenant_id": fact["tenant_id"], "project_id": fact["project_id"],
                                 "source_event_id": fact["source_event_id"],
                                 "reason": "conflicting_immutable_revision"})
                raise AdmissionError("conflicting immutable revision")
        return [self.sink.existing_fact(fact) for fact in facts]

    @staticmethod
    def immutable(fact):
        return {key: value for key, value in fact.items() if key not in ("ingested_at", "publisher_id")}

    def quarantine(self, reason):
        self.sink.quarantine(reason)
        self.quarantined = True


class ProfileWork(BaseModel):
    model_config = ConfigDict(extra="forbid")
    cursor: str | None = None


class CatalogWork(BaseModel):
    model_config = ConfigDict(extra="forbid")
    reference: dict
    change_id: str


class GatewayAuthority:
    """Authenticate the forwarded token with Gateway; never decode or trust caller claims locally."""

    def __init__(self, base_url, opener=None, *, concurrent_reads=True):
        parsed = urlsplit(base_url)
        if (parsed.scheme != "https" or not parsed.netloc or parsed.username or parsed.password
                or parsed.query or parsed.fragment):
            raise ValueError("Gateway authority requires an HTTPS origin")
        self.base_url = base_url.rstrip("/")
        self.opener = opener or build_opener(NoCatalogRedirect()).open
        self.concurrent_reads = concurrent_reads

    def get(self, path, token):
        request = Request(self.base_url + path, headers={"Authorization": "Bearer " + token})
        with self.opener(request, timeout=30) as response:
            return json.load(response)

    def authenticate(self, authorization):
        if not authorization or not authorization.startswith("Bearer ") or not authorization[7:].strip():
            raise HTTPException(401, detail="unauthorized")
        token = authorization[7:]
        try:
            actor = self.get("/auth/me", token)
        except HTTPError:
            raise HTTPException(401, detail="unauthorized") from None
        if (not isinstance(actor, dict) or not actor.get("org_id") or not actor.get("user_id")):
            raise HTTPException(403, detail="access_denied")
        return token, actor

    def grants(self, token, actor, tenant_id, project_id, product_id, sources):
        """One fresh profile/binding read per authorization pass, for repository sources."""
        from concurrent.futures import ThreadPoolExecutor

        if (tenant_id != actor["org_id"] or not sources or len(sources) > 100
                or any(not isinstance(source, str) or not source for source in sources)):
            return False
        if any(source.startswith("adp.") for source in sources):
            native = [source for source in sources if source.startswith("adp.")]
            repositories = [source for source in sources if not source.startswith("adp.")]
            with ThreadPoolExecutor(max_workers=4) as executor:
                checks = [executor.submit(self.grant, token, actor, tenant_id, project_id, product_id, source)
                          for source in native]
                if repositories:
                    checks.append(executor.submit(self.grants, token, actor, tenant_id, project_id, product_id, repositories))
                return all(check.result() for check in checks)
        path = "/v1/products/{}/projects/{}".format(quote(product_id, safe=""), quote(project_id, safe=""))
        try:
            # Both endpoints independently enforce project access. Their results
            # are used only after the profile scope has also been checked.
            with ThreadPoolExecutor(max_workers=2) as executor:
                profile_read = executor.submit(self.get, path, token)
                bindings_read = executor.submit(self.get, path + "/bindings", token)
                profile, page = profile_read.result(), bindings_read.result()
            if (profile.get("tenant_id") != tenant_id or profile.get("project_id") != project_id):
                return False
            remaining, seen = set(sources), set()
            while True:
                for item in page["items"]:
                    selection = item.get("selection") or {}
                    if item.get("status") in ("healthy", "degraded", "unverified"):
                        remaining.discard(selection.get("connection_ref", {}).get("id"))
                if not remaining:
                    return True
                cursor = page.get("next_cursor")
                if not cursor or cursor in seen:
                    return False
                seen.add(cursor)
                page = self.get(path + "/bindings?" + urlencode({"cursor": cursor}), token)
        except (HTTPError, ValueError, KeyError, TypeError):
            return False

    def grant(self, token, actor, tenant_id, project_id, product_id, source, reference=None):
        from concurrent.futures import ThreadPoolExecutor

        if (tenant_id != actor["org_id"] or not isinstance(source, str) or not source):
            return False
        path = "/v1/products/{}/projects/{}".format(quote(product_id, safe=""), quote(project_id, safe=""))
        try:
            native = source in ("adp.delivery", "adp.usage")
            permission_path = (
                "/engineering-insights/v2/projects/{}/native-lineage-authority?{}".format(
                    quote(project_id, safe=""), urlencode({"product_id": product_id, "source": source}))
                if native else path + "/bindings")
            if source in ("adp.profile", "adp.catalog") or not self.concurrent_reads:
                profile = self.get(path, token)
            else:
                # Both reads enforce current access independently. Retain the
                # profile and exact repository checks before accepting either.
                with ThreadPoolExecutor(max_workers=2) as executor:
                    profile_read = executor.submit(self.get, path, token)
                    permission_read = executor.submit(self.get, permission_path, token)
                    profile, page = profile_read.result(), permission_read.result()
            if (profile.get("tenant_id") != tenant_id or profile.get("project_id") != project_id):
                return False
            if source == "adp.profile":
                if reference is not None and (
                        reference["record_type"] == "product" and reference["record_id"] != product_id
                        or reference["record_type"] == "project" and reference["record_id"] != project_id):
                    return False
                return True
            if source == "adp.catalog":
                return True
            if not self.concurrent_reads:
                page = self.get(permission_path, token)
            if native:
                return page == {"authorized": True}
            seen = set()
            while True:
                for item in page["items"]:
                    selection = item.get("selection") or {}
                    if (item.get("status") in ("healthy", "degraded", "unverified")
                            and selection.get("connection_ref", {}).get("id") == source
                            and (reference is None or selection.get("native_id") == reference["record_id"])):
                        return True
                next_cursor = page.get("next_cursor")
                if not next_cursor or next_cursor in seen:
                    return False
                seen.add(next_cursor)
                page = self.get(path + "/bindings?" + urlencode({"cursor": next_cursor}), token)
        except (HTTPError, ValueError, KeyError, TypeError):
            return False

    def source_instance(self, token, actor, tenant_id, project_id, product_id, source, scope):
        if actor.get("org_id") != tenant_id:
            return None
        try:
            result = self.get("/engineering-insights/v2/projects/{}/repository-instance-authority?{}".format(
                quote(project_id, safe=""), urlencode({"product_id": product_id,
                    "source_connection_id": source, "source_scope": scope})), token)
            return result.get("instance") if isinstance(result, dict) else None
        except (HTTPError, ValueError, KeyError, TypeError):
            return None


def registry_router(authority, sink, *, profile_url, catalog_url, mapping_version="profile-registry-1"):
    router = APIRouter(prefix="/engineering-insights/v1/projects/{project_id}/registry", tags=["registry"])

    def caller(authorization: str | None = Header(default=None)):
        return authority.authenticate(authorization)

    def adapter(project_id, product_id, token, actor, admission, *, catalog_reference=None, change_id=None):
        headers = lambda: {"Authorization": "Bearer " + token}
        catalog = CatalogAPI(catalog_url, headers, opener=authority.opener, product_id=product_id)
        grant = lambda tenant, project, publisher, source: (
            publisher == actor["user_id"] and authority.grant(token, actor, tenant, project, product_id, source))

        def grant_ref(reference):
            source = reference["source_connection_id"]
            if source not in ("adp.profile", "adp.catalog") and reference["record_type"] in ("epic", "story", "release"):
                if catalog_reference is None or not authority.grant(
                        token, actor, reference["tenant_id"], reference["project_id"], product_id, source):
                    return False
                try:
                    readback = catalog.readback(catalog_reference, change_id=change_id)
                except CatalogRevisionUnavailable:
                    raise
                except (AdmissionError, HTTPError):
                    return False
                references = list(readback["source_revisions"])
                if readback["subject_ref"]["record_type"] == "contribution":
                    references.extend(link["work_ref"] for link in
                                      readback["source_snapshot"]["data"].get("work_links", []))
                return reference in references
            return authority.grant(token, actor, reference["tenant_id"], reference["project_id"],
                                   product_id, source, reference)

        return RegistryAdapter(ProfileAPI(profile_url, headers, opener=authority.opener),
                               catalog, grant, admission, mapping_version, authorize_ref=grant_ref)

    def require(token, actor, project_id, product_id, source="adp.profile"):
        if not authority.grant(token, actor, actor["org_id"], project_id, product_id, source):
            raise HTTPException(403, detail="access_denied")

    @router.post("/products/{product_id}/ingest")
    def ingest_profile(project_id: str, product_id: str, work: ProfileWork, identity=Depends(caller)):
        token, actor = identity
        require(token, actor, project_id, product_id)
        checkpoint, etag = sink.checkpoint(actor["org_id"], project_id, "adp.profile", product_id)
        if work.cursor is not None and work.cursor != (checkpoint or {}).get("cursor"):
            raise HTTPException(409, detail="cursor_conflict")
        admission = ValidatingSink(sink)
        try:
            checker = adapter(project_id, product_id, token, actor, admission)
            facts, next_cursor = checker.ingest_profile(
                actor["org_id"], project_id, product_id, actor["user_id"],
                cursor=(checkpoint or {}).get("cursor") if work.cursor is None else work.cursor)
            require(token, actor, project_id, product_id)
            if admission.quarantined:
                raise HTTPException(409, detail="source_quarantined")
            for fact in facts:
                checker._authorize_refs(fact, actor["org_id"], project_id, actor["user_id"])
            facts = admission.flush(facts)
            current_cursor = (checkpoint or {}).get("cursor")
            revisions = sorted(fact["normalized_revision"] for fact in facts)
            batch_id = hashlib.sha256(json.dumps(
                [product_id, current_cursor, revisions], separators=(",", ":")).encode()).hexdigest()
            sink.commit_batch(actor["org_id"], project_id, "adp.profile", batch_id, facts)
            if not sink.advance(
                    actor["org_id"], project_id, "adp.profile", product_id, next_cursor, etag):
                current, _ = sink.checkpoint(actor["org_id"], project_id, "adp.profile", product_id)
                if current != {"cursor": next_cursor}:
                    raise HTTPException(409, detail="cursor_conflict")
        except ProfileCursorUnavailable as error:
            require(token, actor, project_id, product_id)
            cursor_id = hashlib.sha256(checkpoint["cursor"].encode()).hexdigest()
            admission.quarantine({"tenant_id": actor["org_id"], "project_id": project_id,
                                  "source_event_id": "profile-page:" + cursor_id, "reason": error.reason})
            if not sink.advance(actor["org_id"], project_id, "adp.profile", product_id, None, etag):
                raise HTTPException(409, detail="cursor_conflict") from None
            raise HTTPException(409, detail="source_quarantined") from None
        except AuthorizationDenied:
            raise HTTPException(403, detail="access_denied") from None
        except AdmissionError:
            raise HTTPException(422, detail="invalid_registry_source") from None
        except ValueError:
            raise HTTPException(409, detail="batch_conflict") from None
        except HTTPError as error:
            if error.code in (401, 403, 404):
                raise HTTPException(403, detail="access_denied") from None
            raise
        return {"facts": [fact["normalized_revision"] for fact in facts] if not admission.quarantined else [],
                "next_cursor": next_cursor, "quarantined": admission.quarantined}

    @router.post("/products/{product_id}/catalog")
    def ingest_catalog(project_id: str, product_id: str, work: CatalogWork, identity=Depends(caller)):
        token, actor = identity
        require(token, actor, project_id, product_id, "adp.catalog")
        if (not RegistryAdapter._qualified_ref(work.reference) or work.reference["tenant_id"] != actor["org_id"]
                or work.reference["project_id"] != project_id or work.reference["source_connection_id"] != "adp.catalog"):
            raise HTTPException(403, detail="access_denied")
        try:
            admission = ValidatingSink(sink)
            checker = adapter(project_id, product_id, token, actor, admission,
                              catalog_reference=work.reference, change_id=work.change_id)
            fact = checker.ingest_catalog(
                work.reference, actor["user_id"], change_id=work.change_id)
            if admission.quarantined:
                raise HTTPException(409, detail="source_quarantined")
            current = checker.catalog.readback(work.reference, change_id=work.change_id)
            if any(current.get(field) != fact[field] for field in (
                    "subject_ref", "source_ref", "source_revisions", "source_snapshot")):
                raise AuthorizationDenied("catalog provenance changed")
            require(token, actor, project_id, product_id, "adp.catalog")
            checker._authorize_refs(fact, actor["org_id"], project_id, actor["user_id"])
            fact = admission.flush([fact])[0]
            sink.commit_batch(actor["org_id"], project_id, "adp.catalog",
                              work.change_id + ":" + fact["normalized_revision"], [fact])
        except CatalogRevisionUnavailable as error:
            admission.quarantine({"tenant_id": actor["org_id"], "project_id": project_id,
                                  "source_event_id": work.change_id, "reason": error.reason})
            raise HTTPException(409, detail="source_quarantined") from None
        except AuthorizationDenied:
            raise HTTPException(403, detail="access_denied") from None
        except AdmissionError:
            raise HTTPException(422, detail="invalid_registry_source") from None
        except ValueError:
            raise HTTPException(409, detail="batch_conflict") from None
        except HTTPError as error:
            if error.code in (401, 403, 404):
                raise HTTPException(403, detail="access_denied") from None
            raise
        return {"fact": fact["normalized_revision"]}

    @router.get("/products/{product_id}/facts/{source}/{mapping}/{revision}")
    def read_fact(project_id: str, product_id: str, source: str, mapping: str, revision: str, identity=Depends(caller)):
        token, actor = identity
        require(token, actor, project_id, product_id, source)
        fact = sink.read_fact(actor["org_id"], project_id, source, mapping, revision)
        if fact is None:
            raise HTTPException(404, detail="not_found")
        checker = adapter(project_id, product_id, token, actor, ValidatingSink(sink),
                          catalog_reference=fact["subject_ref"] if source == "adp.catalog" else None,
                          change_id=fact["source_event_id"] if source == "adp.catalog" else None)
        try:
            checker._scope(fact, actor["org_id"], project_id)
            checker._authorize_refs(fact, actor["org_id"], project_id, actor["user_id"])
            if source == "adp.catalog":
                current = checker.catalog.readback(fact["subject_ref"], change_id=fact["source_event_id"])
                if any(current.get(field) != fact[field] for field in (
                        "subject_ref", "source_ref", "source_revisions", "source_snapshot")):
                    raise AdmissionError("catalog provenance changed")
        except AdmissionError:
            raise HTTPException(403, detail="access_denied") from None
        except HTTPError:
            raise HTTPException(403, detail="access_denied") from None
        require(token, actor, project_id, product_id, source)
        return fact

    @router.get("/products/{product_id}/quarantine")
    def quarantine(project_id: str, product_id: str, identity=Depends(caller)):
        token, actor = identity
        if not actor.get("is_admin"):
            raise HTTPException(403, detail="access_denied")
        require(token, actor, project_id, product_id)
        items = sink.list_quarantine(actor["org_id"], project_id)
        require(token, actor, project_id, product_id)
        return {"items": items}

    return router
