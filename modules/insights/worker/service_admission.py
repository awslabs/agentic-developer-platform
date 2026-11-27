"""Reuse bounded upload admission under current IAM-selected native delegations."""

from urllib.parse import unquote, urlsplit

import httpx
from fastapi import HTTPException

from upload_sessions import SessionDeclaration, UploadSessions


class ScopedAuthority:
    def __init__(self, gateway, scope):
        self.gateway = gateway
        self.scope = scope

    def grant(self, token, actor, tenant_id, project_id, product_id, source):
        delegation = self.scope.get("native_delegations", {}).get(source)
        return (token is None and actor == {"org_id": tenant_id, "user_id": "continuous:" + self.scope["cell_id"]}
                and (tenant_id, project_id, product_id) == tuple(self.scope[key] for key in
                    ("tenant_id", "project_id", "product_id"))
                and isinstance(delegation, str) and bool(delegation)
                and self.gateway.allowed_native(self.scope, source, delegation))


class ServiceAdmissionClient:
    def __init__(self, gateway, scope, sink, *, clock):
        self.scope = scope
        self.actor = {"org_id": scope["tenant_id"], "user_id": "continuous:" + scope["cell_id"]}
        self.admission = UploadSessions(ScopedAuthority(gateway, scope), sink, enabled=lambda: True, clock=clock)

    def request(self, method, path, *, json=None, content=None):
        parts = urlsplit(path)
        segments = parts.path.split("/")
        request = httpx.Request(method, "https://insights.invalid" + path)
        try:
            if (parts.query or parts.fragment or len(segments) < 6 or segments[:4] !=
                    ["", "engineering-insights", "v2", "projects"] or
                    unquote(segments[4]) != self.scope["project_id"]):
                raise HTTPException(403, detail="access_denied")
            project = self.scope["project_id"]
            if segments[5:] == ["upload-sessions"] and method == "POST":
                result = self.admission.create(None, self.actor, project, SessionDeclaration.model_validate(json))
                return httpx.Response(201, json=result, request=request)
            if len(segments) == 8 and segments[5] == "upload-sessions" and segments[7] == "finalize" and method == "POST":
                result, _ = self.admission.finalize(None, self.actor, project, segments[6])
                return httpx.Response(200, json=result, request=request)
            if (len(segments) == 9 and segments[5] == "upload-sessions" and segments[7] == "objects"
                    and segments[8].isdecimal() and method == "PUT"):
                self.admission.upload(None, self.actor, project, segments[6], int(segments[8]), content)
                return httpx.Response(204, request=request)
            if len(segments) == 7 and segments[5] == "admissions" and method == "GET":
                result = self.admission.admission(None, self.actor, project, segments[6])
                return httpx.Response(200, json=result, request=request)
            raise HTTPException(403, detail="access_denied")
        except HTTPException as error:
            return httpx.Response(error.status_code, json={"detail": error.detail}, request=request)

    def post(self, path, *, json=None):
        return self.request("POST", path, json=json)

    def put(self, path, *, content):
        return self.request("PUT", path, content=content)

    def get(self, path):
        return self.request("GET", path)
