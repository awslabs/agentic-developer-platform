"""Publish scoped Product knowledge without changing unrelated native assets."""

from hashlib import sha256
from io import BytesIO
import json
from zipfile import BadZipFile, ZipFile

from l5_services.devops.knowledge import KnowledgeAccessDenied


class NativeKnowledgeAssets:
    def __init__(self, client):
        self.client = client

    def _list_assets(self, space_id):
        items = []
        token = None
        visited = set()
        while True:
            response = self.client.list_assets(agentSpaceId=space_id,
                                               **({"nextToken": token} if token else {}))
            if not isinstance(response.get("items"), list):
                raise KnowledgeAccessDenied("native asset listing incomplete")
            items.extend(response["items"])
            token = response.get("nextToken")
            if not token:
                return items
            if token in visited:
                raise KnowledgeAccessDenied("native asset listing incomplete")
            visited.add(token)

    def _verify(self, space_id, asset_id, asset, metadata, path, version=None):
        observed = (self.client.get_asset(agentSpaceId=space_id, assetId=asset_id)
                    .get("asset") or {})
        if (observed.get("assetId") != asset_id
                or observed.get("assetType") != asset.kind
                or observed.get("metadata") != metadata
                or not isinstance(observed.get("version"), int)
                or (version is not None and observed["version"] != version)):
            raise KnowledgeAccessDenied("native asset readback mismatch")
        readback = self.client.get_asset_content(agentSpaceId=space_id, assetId=asset_id,
                                                 assetVersion=observed["version"])
        try:
            with ZipFile(BytesIO(readback["content"]["zipFile"])) as archive:
                if (readback.get("version") != observed["version"]
                        or archive.namelist() != [path]
                        or archive.read(path) != asset.content.encode("utf-8")):
                    raise KnowledgeAccessDenied("native asset content readback mismatch")
        except (KeyError, TypeError, BadZipFile) as error:
            raise KnowledgeAccessDenied("native asset content readback incomplete") from error
        return observed

    def publish(self, space_id: str, assets: list, *, operation_id: str,
                expected_asset_id: str | None = None, reconcile_only: bool = False) -> list[dict]:
        if not space_id or not operation_id:
            raise KnowledgeAccessDenied("native space and durable operation required")
        listing = self._list_assets(space_id)
        results = []
        for asset in assets:
            reference = asset.source_ref
            identity = {key: value for key, value in reference.items() if key != "record_revision"}
            source_key = sha256(json.dumps(identity, sort_keys=True).encode()).hexdigest()
            metadata = {"adp_source_ref": reference, "adp_source_hash": asset.source_hash,
                        "adp_mapping_version": asset.mapping_version, "adp_scope": asset.scope,
                        "adp_visibility": asset.visibility, "adp_active": asset.active,
                        "adp_source_key": source_key}
            path = "AGENTS.md" if asset.kind == "instruction" else "SKILL.md" if asset.kind == "skill" else "SOURCE.md"
            matches = [item for item in listing if (item.get("metadata") or {}).get("adp_source_key") == source_key]
            if len(matches) > 1:
                raise KnowledgeAccessDenied("duplicate owned native assets")
            existing = matches[0] if matches else None
            if (expected_asset_id is not None and (not existing or existing.get("assetId") != expected_asset_id)
                    or reconcile_only and not existing):
                raise KnowledgeAccessDenied("uncertain native asset not reconciled")
            content = {"file": {"path": path, "body": {"text": asset.content}}}
            token = sha256(json.dumps([operation_id, source_key, metadata], sort_keys=True).encode()).hexdigest()
            if existing:
                asset_id = existing.get("assetId")
                old_metadata = existing.get("metadata") or {}
                old_reference = old_metadata.get("adp_source_ref") or {}
                if (not asset_id or existing.get("assetType") != asset.kind
                        or {key: value for key, value in old_reference.items() if key != "record_revision"} != identity):
                    raise KnowledgeAccessDenied("native asset ownership mismatch")
                if old_metadata == metadata:
                    observed = self._verify(space_id, asset_id, asset, metadata, path)
                else:
                    written = self.client.update_asset(agentSpaceId=space_id, assetId=asset_id,
                                                       metadata=metadata, content=content,
                                                       clientToken=token).get("asset") or {}
                    if written.get("assetId") != asset_id or not isinstance(written.get("version"), int):
                        raise KnowledgeAccessDenied("native asset update did not return identity")
                    observed = self._verify(space_id, asset_id, asset, metadata, path,
                                            version=written["version"])
            else:
                written = self.client.create_asset(agentSpaceId=space_id, assetType=asset.kind,
                                                   metadata=metadata, content=content,
                                                   clientToken=token).get("asset") or {}
                asset_id = written.get("assetId")
                if not asset_id or not isinstance(written.get("version"), int):
                    raise KnowledgeAccessDenied("native asset write did not return identity")
                observed = self._verify(space_id, asset_id, asset, metadata, path,
                                        version=written["version"])
            results.append({"asset_id": observed["assetId"], "version": observed["version"],
                            "source_ref": reference, "source_hash": asset.source_hash,
                            "mapping_version": asset.mapping_version, "scope": asset.scope,
                            "visibility": asset.visibility, "active": asset.active})
        return results

    def revoke(self, space_id: str, source_key: str, asset_id: str | None, intent: dict) -> None:
        matches = [item for item in self._list_assets(space_id)
                   if (item.get("metadata") or {}).get("adp_source_key") == source_key]
        if len(matches) > 1 or (matches and asset_id is not None
                                 and matches[0].get("assetId") != asset_id):
            raise KnowledgeAccessDenied("native asset ownership mismatch on revocation")
        if matches:
            observed = matches[0]
            metadata = observed.get("metadata") or {}
            if (not observed.get("assetId") or observed.get("assetType") != intent["kind"]
                    or metadata.get("adp_source_ref") != intent["source_ref"]
                    or metadata.get("adp_source_hash") != intent["source_hash"]
                    or metadata.get("adp_scope") != intent["scope"]):
                raise KnowledgeAccessDenied("native asset ownership mismatch on revocation")
            self.client.delete_asset(agentSpaceId=space_id, assetId=observed["assetId"])
        if any(item.get("assetId") == (asset_id or (matches[0]["assetId"] if matches else None))
               for item in self._list_assets(space_id)):
            raise KnowledgeAccessDenied("native asset cleanup unverified")
