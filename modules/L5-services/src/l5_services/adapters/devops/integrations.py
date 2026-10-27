"""Resolve project-selected integrations against scoped Product and provider readbacks."""

import asyncio


class IntegrationAccessDenied(ValueError):
    """Selected source identity or independent content access was not verified."""


class IntegrationAdapter:
    def __init__(self, product_client, github_reader, cloudwatch_reader):
        self.product = product_client
        self.github = github_reader
        self.cloudwatch = cloudwatch_reader

    async def read(self, tenant_id: str, product_id: str, project_id: str,
                   integrations: list[dict]) -> list[dict]:
        sources = await self.product.list_sources(product_id, project_id)
        bindings = await self.product.list_bindings(product_id, project_id)
        if (sources.get("coverage") != "complete" or sources.get("next_cursor") is not None
                or bindings.get("next_cursor") is not None
                or not isinstance(sources.get("items"), list)
                or not isinstance(bindings.get("items"), list)):
            raise IntegrationAccessDenied("product_source_discovery_incomplete")

        def selected_ref(reference, connection_id, kind):
            if (not isinstance(reference, dict)
                    or reference.get("tenant_id") != tenant_id
                    or reference.get("project_id") != project_id
                    or reference.get("source_connection_id") != connection_id
                    or reference.get("record_type") != kind
                    or not reference.get("record_id") or not reference.get("record_revision")):
                raise IntegrationAccessDenied("source_outside_selected_project")

        def binding_for(reference, kind, connection_id):
            matches = [binding for binding in bindings["items"]
                       if binding.get("status") == "healthy"
                       and binding.get("project_id") == project_id
                       and (binding.get("selection") or {}).get("kind") == kind
                       and (binding.get("selection") or {}).get("native_id") == reference["record_id"]
                       and (binding.get("selection") or {}).get("connection_ref", {}).get("id") == connection_id
                       and binding.get("source_revision") == reference["record_revision"]]
            if len(matches) != 1:
                raise IntegrationAccessDenied("selected_binding_not_verified")
            return matches[0]["selection"]

        result = []
        for integration in integrations:
            kind = integration.get("kind")
            connection = integration.get("connection_ref") or {}
            connection_id = connection.get("record_id")
            selected_ref(connection, connection_id, "connection")
            matches = [source for source in sources["items"]
                       if source.get("provider") == ("github" if kind == "github" else "aws")
                       and (source.get("connection_ref") or {}).get("id") == connection_id]
            if len(matches) != 1:
                raise IntegrationAccessDenied("selected_connection_unavailable")
            source = matches[0]
            if source.get("coverage") in {"denied", "unavailable"}:
                raise IntegrationAccessDenied("selected_connection_unavailable")
            allowed = source.get("resources") or []
            if kind == "github":
                if not integration.get("repository_refs"):
                    raise IntegrationAccessDenied("selected_repositories_missing")
                repositories = {}
                for reference in integration["repository_refs"]:
                    selected_ref(reference, connection_id, "repository")
                    if reference not in allowed:
                        raise IntegrationAccessDenied("repository_not_authorized")
                    selection = binding_for(reference, "repository", connection_id)
                    observed = await self.github.read_repository(connection, selection["native_id"],
                                                                  reference["record_revision"])
                    if (observed.get("repository_id") != reference["record_id"]
                            or observed.get("revision") != reference["record_revision"]
                            or observed.get("content_readable") is not True):
                        raise IntegrationAccessDenied("repository_readback_mismatch")
                    repositories[reference["record_id"]] = {
                        "source_ref": reference, "content_revision": observed["revision"],
                        "content_readable": True,
                    }
                workflows = []
                for reference in integration.get("workflow_refs", []):
                    selected_ref(reference, connection_id, "pipeline")
                    if reference not in allowed:
                        raise IntegrationAccessDenied("workflow_not_authorized")
                    selection = binding_for(reference, "pipeline", connection_id)
                    repository_id = selection.get("repository_id")
                    if repository_id not in repositories:
                        raise IntegrationAccessDenied("workflow_repository_not_selected")
                    observed = await self.github.read_workflow(connection, repository_id,
                                                                reference["record_id"], reference["record_revision"])
                    if (observed.get("repository_id") != repository_id
                            or observed.get("workflow_id") != reference["record_id"]
                            or observed.get("source_revision") != reference["record_revision"]
                            or not observed.get("deployment_revision")
                            or observed.get("deployment_readable") is not True):
                        raise IntegrationAccessDenied("workflow_readback_mismatch")
                    workflows.append({"source_ref": reference, "repository_id": repository_id,
                                      "deployment_revision": observed["deployment_revision"],
                                      "deployment_readable": True})
                result.append({"version": 1, "kind": kind, "connection_ref": connection,
                               "repositories": list(repositories.values()), "workflows": workflows})
            elif kind == "cloudwatch":
                if not integration.get("resource_refs") or not allowed:
                    raise IntegrationAccessDenied("selected_telemetry_missing")
                resources = []
                for reference in integration["resource_refs"]:
                    selected_ref(reference, connection_id, "telemetry")
                    observed = await self.cloudwatch.read_resource(connection, reference["record_id"],
                                                                    reference["record_revision"])
                    if (observed.get("resource_id") != reference["record_id"]
                            or observed.get("revision") != reference["record_revision"]
                            or observed.get("events_readable") is not True):
                        raise IntegrationAccessDenied("telemetry_readback_mismatch")
                    resources.append({"source_ref": reference, "telemetry_revision": observed["revision"],
                                      "events_readable": True})
                result.append({"version": 1, "kind": kind, "connection_ref": connection,
                               "resources": resources})
            else:
                raise IntegrationAccessDenied("unsupported_integration_kind")
        return result

    async def reconcile(self, tenant_id, product_id, project_id, integrations, space_id,
                        operation_id, native, *, reconcile_only=False, allow_registration_create=False):
        await self.read(tenant_id, product_id, project_id, integrations)
        association_adapter = NativeIntegrationAssociation(native)
        return [await asyncio.to_thread(association_adapter.reconcile, space_id, integration,
                                        operation_id, reconcile_only=reconcile_only,
                                        allow_registration_create=allow_registration_create)
                for integration in integrations]


class NativeIntegrationAssociation:
    def __init__(self, native):
        self.native = native

    @staticmethod
    def _pages(method, field, **arguments):
        results = []
        token = None
        visited = set()
        while True:
            response = method(**arguments, **({"nextToken": token} if token else {}))
            if not isinstance(response.get(field), list):
                raise IntegrationAccessDenied("native_discovery_incomplete")
            results.extend(response[field])
            token = response.get("nextToken")
            if not token:
                return results
            if token in visited:
                raise IntegrationAccessDenied("native_discovery_incomplete")
            visited.add(token)

    def reconcile(self, space_id, selection, operation_id, *, reconcile_only=False,
                  allow_registration_create=False):
        kind = selection.get("kind")
        connection = selection.get("connection_ref")
        if kind != "github":
            raise IntegrationAccessDenied("unsupported_native_registration_kind")
        refs = (selection.get("repository_refs") or []) + (selection.get("workflow_refs") or [])
        if (not isinstance(connection, dict)
                or not connection.get("record_id") or not space_id or not operation_id or not refs):
            raise IntegrationAccessDenied("native_selection_incomplete")
        connection_id = connection["record_id"]
        registrations = self._pages(self.native.list_registrations, "registrations",
                                    kind=kind, connectionId=connection_id)
        matches = [item for item in registrations if item.get("kind") == kind
                   and item.get("connectionId") == connection_id]
        if len(matches) > 1:
            raise IntegrationAccessDenied("duplicate_native_registrations")
        if not matches:
            raise IntegrationAccessDenied("native_registration_requires_consent")
        registration_id = matches[0].get("registrationId")
        if not registration_id or registration_id == connection_id:
            raise IntegrationAccessDenied("native_registration_identity_unverified")
        observed_registration = self.native.get_registration(registrationId=registration_id).get("registration") or {}
        if (observed_registration.get("registrationId") != registration_id
                or observed_registration.get("kind") != kind
                or observed_registration.get("connectionId") != connection_id
                or observed_registration.get("status") != "valid"):
            raise IntegrationAccessDenied("native_registration_readback_mismatch")

        configuration = {"connection_ref": connection, "source_refs": refs}
        associations = self._pages(self.native.list_associations, "associations", agentSpaceId=space_id)
        matches = [item for item in associations if item.get("serviceId") == registration_id]
        if len(matches) > 1:
            raise IntegrationAccessDenied("duplicate_native_associations")
        association_ownership = "shared"
        if matches:
            if matches[0].get("agentSpaceId") != space_id or matches[0].get("configuration") != configuration:
                raise IntegrationAccessDenied("native_association_scope_conflict")
            association_id = matches[0].get("associationId")
        else:
            if reconcile_only:
                raise IntegrationAccessDenied("association_outcome_unknown")
            try:
                created = self.native.associate_service(agentSpaceId=space_id, serviceId=registration_id,
                                                        configuration=configuration)
            except (ConnectionError, TimeoutError) as exc:
                raise IntegrationAccessDenied("association_outcome_unknown") from exc
            association_id = (created.get("association") or {}).get("associationId")
            association_ownership = "adp_created"
        if not association_id:
            raise IntegrationAccessDenied("association_outcome_unknown")
        observed = self.native.get_association(agentSpaceId=space_id, associationId=association_id)
        association = observed.get("association") or {}
        if (association.get("associationId") != association_id
                or association.get("agentSpaceId") != space_id
                or association.get("serviceId") != registration_id
                or association.get("configuration") != configuration
                or association.get("status") != "valid"):
            raise IntegrationAccessDenied("native_association_readback_mismatch")
        return {"status": "ready", "kind": kind, "space_id": space_id,
                "registration_id": registration_id, "registration_ownership": "shared",
                "association_id": association_id, "association_ownership": association_ownership,
                "configuration": configuration}

    def cleanup(self, receipt):
        if receipt.get("association_ownership") != "adp_created":
            return "preserved"
        observed = self.native.get_association(agentSpaceId=receipt["space_id"],
                                               associationId=receipt["association_id"]).get("association") or {}
        if (observed.get("associationId") != receipt["association_id"]
                or observed.get("agentSpaceId") != receipt["space_id"]
                or observed.get("serviceId") != receipt["registration_id"]
                or observed.get("configuration") != receipt["configuration"]):
            raise IntegrationAccessDenied("native_association_scope_conflict")
        self.native.disassociate_service(agentSpaceId=receipt["space_id"],
                                         associationId=receipt["association_id"])
        return "association_removed_registration_preserved"
