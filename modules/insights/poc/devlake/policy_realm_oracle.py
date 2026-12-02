"""Independent S12 oracles for controlled, mounted authority routes.

This accepts the pre-deployment boundary in S12. It does not qualify deployed
storage, provider access or the S07 tenant-isolation campaign.
"""

import hashlib
import json
from datetime import datetime, timedelta

SCOPE = "controlled-authority-route-measurement"
IDENTITY_FIELDS = {"tenant_id", "project_id", "source_connection_id", "record_type", "record_id", "record_revision"}
REFERENCE = "tests/e2e/product_onboarding/test_connector_scope.py::test_policy_realms"
REFERENCES = {
    "S12-AC-01": ("SCN-01", "tests/e2e/product_onboarding/test_connector_scope.py::test_context_authority"),
    "S12-AC-02": ("SCN-02", REFERENCE),
    "S12-AC-03": ("SCN-03", "tests/e2e/product_onboarding/test_connector_scope.py::test_revocation_replay"),
}
REPLAY_TRANSITIONS = ("membership", "source", "cell", "module")


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def verify_replay(observed):
    """Require all current-authority transitions, not a successful pytest exit."""
    if (not isinstance(observed, dict) or set(observed) != {"schema_version", "transitions"} or
            observed["schema_version"] != "controlled-revocation-replay/1" or
            not isinstance(observed["transitions"], dict) or set(observed["transitions"]) != set(REPLAY_TRANSITIONS)):
        raise ValueError("revocation-replay transition inventory differs")
    for transition, proof in observed["transitions"].items():
        if not isinstance(proof, dict) or set(proof) != {
                "transition", "started_at", "expired_at", "identities", "responses", "before", "after", "disabled", "migration"} or proof["transition"] != transition:
            raise ValueError("revocation-replay observations are incomplete")
        before, after, responses = (proof[key] for key in ("before", "after", "responses"))
        identities = proof["identities"]
        if not isinstance(identities, dict) or set(identities) != {"owned", "foreign"}:
            raise ValueError("revocation-replay source identities are missing")
        expected_status = {
            "owned_create": 201, "foreign_create": 201, "owned_replay": 200, "foreign_replay": 200,
            "owned_read": 200, "foreign_read": 200, "cross_cell_handle": 404, "same_tenant_reused_key": 409,
            "revoked_read": 404 if transition in ("membership", "source", "module") else 409,
            "revoked_replay": 404 if transition in ("membership", "source") else 409,
            "foreign_after_replay": 200, "foreign_after_read": 200, "expired_read": 404, "expired_replay": 409,
        }
        if transition == "source":
            expected_status["unlink_source"] = 200
        if transition == "module":
            expected_status.update(worker_disable=403, foreign_disable=403, disable=200, disabled_resolve=503, disabled_read=404, enable=200)
        if not isinstance(responses, dict) or set(responses) != set(expected_status):
            raise ValueError("revocation-replay route inventory differs")
        for name, status in expected_status.items():
            response = responses[name]
            if (not isinstance(response, dict) or set(response) != {"status", "body"} or
                    type(response["status"]) is not int or response["status"] != status or not isinstance(response["body"], dict) or
                    status >= 400 and ("detail" not in response["body"] or
                    {"handle", "destination", "destinations", "source_selections"} & set(response["body"]))):
                raise ValueError("revocation-replay denial or authorized replay differs")
        for state in (before, after):
            if (not isinstance(state, dict) or set(state) != {"context_count", "binding_ids", "owned", "foreign"} or
                    state["context_count"] != 2 or not isinstance(state["binding_ids"], list) or len(set(state["binding_ids"])) != 3):
                raise ValueError("revocation-replay registry inventory differs")
        if before["binding_ids"] != after["binding_ids"] or before["foreign"] != after["foreign"]:
            raise ValueError("revocation-replay changed unrelated authority or removed source history")
        for name, suffix in (("owned", "same"), ("foreign", "other")):
            state, identity = before[name], identities[name]
            if (not isinstance(identity, dict) or set(identity) != IDENTITY_FIELDS or
                    any(not isinstance(value, str) or not value for value in identity.values()) or
                    (identity["record_type"], identity["record_id"], identity["record_revision"]) != ("document", "document-" + suffix, "revision-one") or
                    not isinstance(state, dict) or set(state) != {"context", "binding", "cell", "grant", "work", "admission", "membership"}):
                raise ValueError("revocation-replay canonical scope differs")
            created, replay, read = (responses[name + key]["body"] for key in ("_create", "_replay", "_read"))
            context = state["context"]
            if (set(created) != {"context_version", "handle", "expires_at"} or created["context_version"] != 1 or
                    replay != created or not isinstance(context, dict) or set(context) != {
                    "id", "tenant_id", "project_id", "cell_id", "consumer", "operation_id", "attempt_id", "lease_fence",
                    "source_generation", "routing_revision", "module_generation", "created_at", "expires_at", "revoked_at"} or
                    any(context.get(key) != value for key, value in {
                        "id": created["handle"], "tenant_id": identity["tenant_id"], "project_id": identity["project_id"], "cell_id": "cell-" + suffix,
                        "consumer": "registered-worker-" + suffix, "operation_id": "run-same", "attempt_id": "attempt-same",
                        "lease_fence": 2, "source_generation": 1, "routing_revision": 1, "module_generation": 1,
                        "expires_at": created["expires_at"], "revoked_at": None}.items()) or
                    read.get("source_selections") != [identity] or read.get("destination") != {
                        "database_ref": "db-" + suffix, "role_ref": "role-" + suffix, "object_prefix": "private-" + suffix + "/"} or
                    any(read.get(key) != context[key] for key in ("tenant_id", "project_id", "cell_id", "consumer", "operation_id", "attempt_id", "expires_at"))):
                raise ValueError("revocation-replay changed context identity, audit or destination")
            if (state["admission"] is not None or state["membership"] is not True or
                    state["binding"] != {"id": read.get("binding_id"), "generation": 1, "status": "healthy", "unlinked_at": None} or
                    state["cell"] != {"id": "cell-" + suffix, "state": "active", "routing_revision": 1} or
                    state["grant"] != {"id": read.get("grant_id"), "state": "active", "revoked_at": None} or
                    state["work"] != {"id": "run-same", "state": "running", "lease_owner": "attempt-same", "attempt_count": 2}):
                raise ValueError("revocation-replay initial current authority differs")
            if not datetime.fromisoformat(context["created_at"]) < datetime.fromisoformat(context["expires_at"]):
                raise ValueError("revocation-replay context lifetime is invalid")
        if (identities["owned"]["tenant_id"] == identities["foreign"]["tenant_id"] or
                before["owned"]["context"]["id"] == before["foreign"]["context"]["id"] or
                responses["foreign_after_replay"]["body"] != responses["foreign_create"]["body"] or
                responses["foreign_after_read"]["body"] != responses["foreign_read"]["body"] or
                proof["expired_at"] != before["foreign"]["context"]["expires_at"]):
            raise ValueError("revocation-replay cross-cell key isolation or expiry differs")
        expected = json.loads(json.dumps(before["owned"]))
        if transition == "membership":
            expected["membership"] = False
        elif transition == "source":
            stamp = after["owned"]["binding"].get("unlinked_at")
            if not isinstance(stamp, str) or datetime.fromisoformat(stamp) < datetime.fromisoformat(proof["started_at"]):
                raise ValueError("revocation-replay source unlink is not observed")
            expected["binding"].update(generation=2, status="unlinked", unlinked_at=stamp)
            expected["work"].update(state="cancelled", lease_owner=None)
        elif transition == "cell":
            expected["cell"]["state"] = "retired"
        else:
            if responses["disable"]["body"] != {"enabled": False, "generation": 2} or responses["enable"]["body"] != {"enabled": True, "generation": 3}:
                raise ValueError("revocation-replay module generation did not advance")
            expected["context"]["revoked_at"] = proof["started_at"]
            expected["grant"].update(state="revoked", revoked_at=proof["started_at"])
            expected["work"]["state"] = "cancelled"
            expected["cell"]["routing_revision"] = 2
            expected["admission"] = {"tenant_id": identities["owned"]["tenant_id"], "enabled": False, "generation": 2, "changed_at": proof["started_at"]}
            disabled = {**before, "owned": expected}
            if proof["disabled"] != disabled:
                raise ValueError("revocation-replay disabled leases or generations remain active")
            expected["admission"] = {**expected["admission"], "enabled": True, "generation": 3,
                                     "changed_at": (datetime.fromisoformat(proof["started_at"]) + timedelta(seconds=1)).isoformat()}
            migration = proof["migration"]
            if not isinstance(migration, dict) or set(migration) != {"before", "after"}:
                raise ValueError("revocation-replay migration observations are missing")
            prior, current = migration["before"], migration["after"]
            if (prior.get("revision") != "158_connector_policy_deps" or current.get("revision") != "160_connector_cell_replay" or
                    prior.get("admission_columns") is not None or current.get("admission_columns") != ["changed_at", "enabled", "generation", "tenant_id"] or
                    not isinstance(prior.get("context_columns"), list) or "module_generation" in prior["context_columns"] or
                    current.get("context_columns") != sorted(prior["context_columns"] + ["module_generation"]) or
                    prior.get("unique_keys") != [["tenant_id", "consumer", "operation_id", "attempt_id"]] or
                    current.get("unique_keys") != [["tenant_id", "consumer", "cell_id", "operation_id", "attempt_id"]]):
                raise ValueError("revocation-replay native migration schema or replay constraint differs")
        if after["owned"] != expected or transition != "module" and (proof["disabled"] is not None or proof["migration"] is not None):
            raise ValueError("revocation-replay authority transition or preserved audit differs")


def verify_context(observed):
    """Check actual auth/scope responses against separately read registry state."""
    if (not isinstance(observed, dict) or set(observed) !=
            {"schema_version", "scopes", "responses", "registry", "registry_lookups"} or
            observed["schema_version"] != "controlled-context-authority/1"):
        raise ValueError("context-authority observation inventory differs")
    scopes, responses, registry = (observed[key] for key in ("scopes", "responses", "registry"))
    if not isinstance(scopes, dict) or set(scopes) != {"one", "same", "other"}:
        raise ValueError("context-authority scopes are missing")
    if not isinstance(registry, dict) or set(registry) != {
            "cells", "grants", "delegations", "work", "workloads", "contexts", "remaining_work"}:
        raise ValueError("context-authority independent registry is missing")
    indexes = {}
    for table in ("cells", "grants", "delegations", "work", "workloads", "contexts"):
        rows = registry[table]
        key = "agent_id" if table == "workloads" else "id"
        if not isinstance(rows, list) or len(rows) != 3 or any(not isinstance(row, dict) or not row.get(key) for row in rows):
            raise ValueError("context-authority registry inventory differs")
        indexes[table] = {row[key]: row for row in rows}
        if len(indexes[table]) != 3:
            raise ValueError("context-authority registry identity is duplicated")
    denied = {
        **dict.fromkeys(("foreign_project", "foreign_tenant", "forged_project", "foreign_grant", "wrong_workload", "foreign_handle"), 404),
        **dict.fromkeys(("forged_tenant", "forged_cell", "forged_database", "forged_role", "forged_prefix", "forged_audience"), 422),
        **dict.fromkeys(("missing_identity", "forged_provenance", "unregistered_workload", "wrong_registry_scope"), 403),
        **dict.fromkeys(("stale_delegation", "stale_attempt", "missing_work"), 409),
    }
    expected_names = set(denied) | {name + suffix for name in scopes for suffix in ("_resolve", "_read")}
    if not isinstance(responses, dict) or set(responses) != expected_names:
        raise ValueError("context-authority route observations are incomplete")

    def discloses(value):
        if isinstance(value, dict):
            return bool({"handle", "destination", "destinations", "policy_envelope", "source_selections", "credentials"} & set(value)) or any(
                discloses(item) for item in value.values())
        return isinstance(value, list) and any(discloses(item) for item in value)

    for name, response in responses.items():
        if (not isinstance(response, dict) or set(response) != {"status", "body"} or
                type(response["status"]) is not int or not isinstance(response["body"], dict)):
            raise ValueError("context-authority response is malformed")
        expected_status = denied.get(name, 201 if name.endswith("_resolve") else 200)
        if response["status"] != expected_status or (name in denied and ("detail" not in response["body"] or discloses(response["body"]))):
            raise ValueError("context-authority denied route widened access or authorized route failed")
    handles = []
    for name, scope in scopes.items():
        if not isinstance(scope, dict) or set(scope) != {"identity", "request"}:
            raise ValueError("context-authority source selection is missing")
        identity, request = scope["identity"], scope["request"]
        if (not isinstance(identity, dict) or set(identity) != IDENTITY_FIELDS or
                any(not isinstance(value, str) or not value for value in identity.values()) or
                (identity["record_type"], identity["record_id"], identity["record_revision"]) != ("document", "document-" + name, "revision-one") or
                not isinstance(request, dict) or set(request) !=
                {"product_id", "project_id", "grant_id", "delegation_id", "delegation_revision", "operation_id", "attempt_id"} or
                request["project_id"] != identity["project_id"] or request["delegation_revision"] != 1 or
                request["operation_id"] != "run-" + name or request["attempt_id"] != "attempt-" + name):
            raise ValueError("context-authority canonical identity or request differs")
        consumer, audience = "registered-worker-" + name, "shared" if name == "one" else "private"
        prefix = audience + "-" + name + "/"
        destination = {"database_ref": "db-" + name, "role_ref": "role-" + name, "object_prefix": prefix}
        created, read = responses[name + "_resolve"]["body"], responses[name + "_read"]["body"]
        if set(created) != {"context_version", "handle", "expires_at"} or created["context_version"] != 1 or not isinstance(created["handle"], str):
            raise ValueError("context-authority opaque context is invalid")
        handles.append(created["handle"])
        expected = {"tenant_id": identity["tenant_id"], "project_id": identity["project_id"], "cell_id": "cell-" + name,
                    "grant_id": request["grant_id"], "operation_id": request["operation_id"], "attempt_id": request["attempt_id"],
                    "consumer": consumer, "audience": audience, "source_selections": [identity], "destination": destination,
                    "context_version": 1, "purpose": "collection", "lease_fence": 2, "source_generation": 1,
                    "routing_revision": 1, "module_generation": 1, "policy_revision": 1}
        destinations = {kind: prefix + kind + "/" for kind in (("raw", "results") if audience == "shared" else ("raw", "quarantine", "results"))}
        if (any(read.get(key) != value for key, value in expected.items()) or read.get("destinations") != destinations or
                read.get("expires_at") != created["expires_at"] or read.get("policy_envelope", {}).get("identity") != identity):
            raise ValueError("context-authority response escaped registered scope")
        cell = indexes["cells"].get("cell-" + name)
        grant = indexes["grants"].get(request["grant_id"], {})
        delegation = indexes["delegations"].get(request["delegation_id"], {})
        work = indexes["work"].get(request["operation_id"], {})
        context = indexes["contexts"].get(created["handle"], {})
        workload = indexes["workloads"].get(consumer, {})
        if (cell != {"id": "cell-" + name, "tenant_id": identity["tenant_id"], "project_id": identity["project_id"],
                     "workload_id": consumer, "audience": audience, **destination} or
                grant != {"id": request["grant_id"], "tenant_id": identity["tenant_id"], "project_id": identity["project_id"],
                          "cell_id": "cell-" + name, "consumer": consumer, "source_selections": [identity], "state": "active"} or
                delegation != {"id": request["delegation_id"], "tenant_id": identity["tenant_id"], "product_id": request["product_id"],
                               "project_id": identity["project_id"], "service_id": consumer, "sources": [identity], "revision": 1,
                               "operation_id": request["operation_id"], "attempt_id": request["attempt_id"], "lease_fence": 2} or
                context != {"id": created["handle"], "tenant_id": identity["tenant_id"], "product_id": request["product_id"],
                            "project_id": identity["project_id"], "cell_id": "cell-" + name, "grant_id": request["grant_id"],
                            "delegation_id": request["delegation_id"], "delegation_revision": 1, "consumer": consumer,
                            "operation_id": request["operation_id"], "attempt_id": request["attempt_id"], "lease_fence": 2,
                            "source_generation": 1, "routing_revision": 1, "module_generation": 1} or
                workload != {"agent_id": consumer, "agent_name": consumer, "role_arn": "arn:aws:iam::123456789012:role/" + consumer,
                             "org_id": "platform-service", "team_id": "registered-workers", "scope": "internal", "status": "active"}):
            raise ValueError("context-authority independent registry does not authorize returned context")
        if work != {"id": request["operation_id"], "tenant_id": identity["tenant_id"], "product_id": request["product_id"],
                    "project_id": identity["project_id"], "operation": "collectConnectorSource", "state": "running",
                    "lease_owner": request["attempt_id"], "attempt_count": 2,
                    "request": {"consumer": consumer, "delegation_id": request["delegation_id"], "delegation_revision": 1,
                                "source_ref": identity, "cell_id": "cell-" + name, "grant_id": request["grant_id"]}}:
            raise ValueError("context-authority durable work does not authorize returned context")
    identities = [scopes[name]["identity"] for name in ("one", "same", "other")]
    if (len(set(handles)) != 3 or identities[0]["tenant_id"] != identities[1]["tenant_id"] or
            identities[2]["tenant_id"] == identities[0]["tenant_id"] or len({item["project_id"] for item in identities}) != 3 or
            sorted(registry["remaining_work"]) != ["run-other", "run-same"]):
        raise ValueError("context-authority foreign scope or missing-work isolation differs")
    lookups = observed["registry_lookups"]
    if (not isinstance(lookups, list) or set(lookups) != {entry["role_arn"] for entry in registry["workloads"]} |
            {"arn:aws:iam::123456789012:role/unregistered"}):
        raise ValueError("context-authority registered IAM lookup was bypassed")


def verify(observed):
    """Derive expected policies/destinations from the independent fixture contract."""
    if not isinstance(observed, dict) or set(observed) != {"schema_version", "identities", "responses", "registry"}:
        raise ValueError("policy-realm observation inventory differs")
    identities, responses, registry = (observed[key] for key in ("identities", "responses", "registry"))
    if observed["schema_version"] != "controlled-policy-realms/1" or not isinstance(identities, dict) or set(identities) != {"shared", "private", "ci", "cost"}:
        raise ValueError("policy-realm identities are missing")
    for name, identity in identities.items():
        expected_type, expected_id = {"shared": ("document", "document-one"), "private": ("document", "document-same"),
                                      "ci": ("ci_report", "ci-one"), "cost": ("execution_cost", "cost-one")}[name]
        if (not isinstance(identity, dict) or set(identity) != IDENTITY_FIELDS or
                any(not isinstance(value, str) or not value for value in identity.values()) or
                (identity["record_type"], identity["record_id"], identity["record_revision"]) !=
                (expected_type, expected_id, "revision-one")):
            raise ValueError("policy-realm canonical identity differs")
    shared, private, ci, cost = (identities[key] for key in ("shared", "private", "ci", "cost"))
    if (shared["tenant_id"] != private["tenant_id"] or shared["project_id"] == private["project_id"] or
            any({key: identities[name][key] for key in IDENTITY_FIELDS - {"record_type", "record_id"}} !=
                {key: private[key] for key in IDENTITY_FIELDS - {"record_type", "record_id"}} for name in ("ci", "cost"))):
        raise ValueError("policy-realm source identities cross scopes")
    required_responses = {"private", "private_derived", "shared", "shared_derived", "false_shared", "unknown_root",
                          "private_dependency_read", "private_dependency_derive"}
    if not isinstance(responses, dict) or set(responses) != required_responses:
        raise ValueError("policy-realm route observations are incomplete")
    for name, response in responses.items():
        if (not isinstance(response, dict) or set(response) != {"status", "body"} or
                type(response["status"]) is not int or not isinstance(response["body"], dict)):
            raise ValueError("policy-realm route response is malformed")
        if name in {"false_shared", "unknown_root", "private_dependency_read", "private_dependency_derive"}:
            if response["status"] != 409 or {"destination", "destinations", "policy_envelope", "handle"} & set(response["body"]):
                raise ValueError("policy-realm denied route widened access")
        elif response["status"] != 200:
            raise ValueError("policy-realm authorized route failed")
    nodes = [
        {"identity": private, "revision": 1, "policy_refs": [], "depends_on": [ci]},
        {"identity": ci, "revision": 1, "policy_refs": ["ci-private"], "depends_on": [cost]},
        {"identity": cost, "revision": 1, "policy_refs": ["cost-private"], "depends_on": []},
    ]
    for name, identity, suffix in (("private", private, "same"), ("shared", shared, "one")):
        body = responses[name]["body"]
        derived = responses[name + "_derived"]["body"]
        envelope = body.get("policy_envelope")
        expected_refs = ({"ci-private": "current:ci-owner", "cost-private": "current:billing-owner",
                          "evidence-private": "current:owner", "source-private": "current:owner"} if name == "private" else
                         {"team-evidence": "current:team-readers", "team-source": "current:team-readers"})
        policies = envelope.get("required_policies") if isinstance(envelope, dict) else None
        if (not isinstance(policies, list) or
                policies != [{"ref": ref, "revision": 1, "visibility": name, "audience_expression": audience}
                             for ref, audience in sorted(expected_refs.items())] or
                envelope.get("identity") != identity or envelope.get("audience") != name or
                body.get("audience") != name or derived.get("policy_envelope") != envelope or
                body.get("tenant_id") != identity["tenant_id"] or body.get("project_id") != identity["project_id"]):
            raise ValueError("policy-realm nested policy conjunction or identity differs")
        if envelope.get("dependency_identities") != ([ci, private, cost] if name == "private" else [shared]):
            raise ValueError("policy-realm dependencies are incomplete")
        expected_nodes = [nodes[1], nodes[0], nodes[2]] if name == "private" else [
            {"identity": shared, "revision": 1, "policy_refs": [], "depends_on": []}]
        if envelope.get("dependency_versions") != [{"identity": node["identity"], "revision": 1,
                                                    "metadata_digest": digest(node)} for node in expected_nodes]:
            raise ValueError("policy-realm dependency versions differ")
        prefix = name + "-" + suffix + "/"
        destinations = {kind: prefix + kind + "/" for kind in
                        (("raw", "quarantine", "results") if name == "private" else ("raw", "results"))}
        if (body.get("destination") != {"database_ref": "db-" + suffix, "role_ref": "role-" + suffix, "object_prefix": prefix} or
                body.get("destinations") != destinations or derived.get("destinations") != destinations):
            raise ValueError("policy-realm storage destination widened")
    if not isinstance(registry, dict) or set(registry) != {"cells", "dependencies"}:
        raise ValueError("policy-realm independent registry readback is missing")
    cells = registry["cells"]
    if not isinstance(cells, list) or len(cells) != 3 or any(not isinstance(cell, dict) for cell in cells):
        raise ValueError("policy-realm registered cell inventory differs")
    by_id = {cell.get("id"): cell for cell in cells}
    if set(by_id) != {"cell-one", "cell-same", "cell-other"}:
        raise ValueError("policy-realm registered cell inventory differs")
    for suffix, audience, identity in (("one", "shared", shared), ("same", "private", private)):
        expected = {"id": "cell-" + suffix, "audience": audience, "object_prefix": audience + "-" + suffix + "/",
                    "tenant_id": identity["tenant_id"], "project_id": identity["project_id"],
                    "database_ref": "db-" + suffix, "role_ref": "role-" + suffix}
        if by_id["cell-" + suffix] != expected:
            raise ValueError("policy-realm registered destination changed")
    if by_id["cell-other"].get("tenant_id") == private["tenant_id"] or by_id["cell-other"].get("audience") != "private":
        raise ValueError("policy-realm foreign cell isolation differs")
    private_ci = {**shared, "record_type": "ci_report", "record_id": "personal-ci"}
    expected_nodes = nodes + [
        {"identity": shared, "revision": 1, "policy_refs": [], "depends_on": []},
        {"identity": shared, "revision": 2, "policy_refs": [], "depends_on": [private_ci]},
        {"identity": private_ci, "revision": 1, "policy_refs": ["ci-personal"], "depends_on": []},
    ]
    if (not isinstance(registry["dependencies"], list) or
            sorted(map(digest, registry["dependencies"])) != sorted(map(digest, expected_nodes))):
        raise ValueError("policy-realm independent dependency graph differs")


def validate_receipt(receipt, row, manifest):
    import verify_campaign

    pins = verify_campaign._pilot_pins(manifest)
    proof = receipt.get("observations") if isinstance(receipt, dict) else None
    criterion = row.get("criterion_id")
    scenario, reference = REFERENCES.get(criterion, (None, None))
    if (not isinstance(receipt, dict) or scenario is None or receipt.get("criterion_id") != criterion or
            row.get("scenario_reference") != reference or row.get("scenario_id") != scenario or row.get("scenario_kind") != "automatic-integration" or
            row.get("issue") != 8919 or receipt.get("scenario_id") != scenario or
            receipt.get("observer") != "independent-policy-realm-source" or receipt.get("evidence_ref") != reference or
            receipt.get("outcome") != "pass" or any(receipt.get(key) != value for key, value in pins.items()) or
            not isinstance(proof, dict) or set(proof) != {"scope", "route_observations"} or proof["scope"] != SCOPE):
        raise ValueError("policy-realm receipt differs from controlled authority contract")
    VALIDATORS[criterion](proof["route_observations"])


VALIDATORS = {"S12-AC-01": verify_context, "S12-AC-02": verify, "S12-AC-03": verify_replay}
