"""Local S13 access scenarios; deployed authority evidence is collected separately."""

import base64
import copy
import hashlib
import importlib.util
import json
import subprocess
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

import pytest


SPEC = importlib.util.spec_from_file_location(
    "s13_local_gateway_fixture", Path(__file__).resolve().parents[1] / "test_i23_registry.py"
)
fixture = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(fixture)


def foreign_reader(token):
    claims = {"username": "foreign-viewer", "sub": "foreign-viewer", "org_id": "another-tenant"}
    encoded = base64.urlsafe_b64encode(json.dumps(claims).encode()).decode().rstrip("=")
    return ".".join((token.split(".")[0], encoded, "sig"))


def test_protected_current_policy_producer_reads_live_shape_for_both_consumers(monkeypatch):
    sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "poc" / "devlake"))
    try:
        import result_criterion_source
        import verify_campaign

        shared, _, _, _ = fixture.fixed_snapshot()
        policy = fixture.qualified_shared_policy(shared)
        restricted = copy.deepcopy(shared)
        private = copy.deepcopy(shared["facts"][1])
        private["subject_ref"]["record_id"] = "example-private-cost"
        private["amount"] = "900.00"
        restricted["facts"].append(private)
        restricted_policy = fixture.qualified_shared_policy(restricted)
        restricted_policy["envelopes"][0]["required_policies"][1]["visibility"] = "private"
        state = {"snapshot": shared, "policy": policy, "granted": True,
                 "source_granted": True, "evidence_granted": True}
        revision = "a" * 40
        manifest = {"source_revision": revision, "definition_revision": "selected-definition",
                    "run_id": "123", "run_attempt": "1",
                    "component_digests": {name: "a" * 64 for name in verify_campaign.COMPONENTS}}
        mapping = Path(__file__).resolve().parents[4] / "docs/engineering-insights/devlake-poc/delivery-flow/acceptance-mapping.json"
        rows = {row["criterion_id"]: row for row in json.loads(mapping.read_text())["criteria"]}

        def stage(name, *, project="example-project"):
            return {"stage": name, "tenant_id": fixture.registry.TENANT, "cell_id": "example-cell",
                    "project_id": project, "product_id": "example-product",
                    "as_of": fixture.registry.EVENT_TIME,
                    "url": f"https://example.invalid/engineering-insights/v1/projects/{project}/results",
                    "authorization": "Bearer example-token", "allowed_hosts": ["example.invalid"], "cli_home": "/tmp"}

        selections = {"source_revision": revision, "authorized": stage("authorized"),
                      "restored": stage("restored"), "source": stage("source"),
                      "evidence": stage("evidence"), "private": stage("private"),
                      "revoked": stage("revoked"), "revoked_cursor": stage("revoked_cursor"),
                      "foreign_project": stage("foreign_project", project="another-project"),
                      "foreign_tenant": {**stage("foreign_tenant"), "tenant_id": "another-tenant"},
                      "stale_policy": stage("stale_policy"), "revoked_cell": stage("revoked_cell")}
        selections["revocation"] = {"binding_id": "example-binding", "source_connection_id": "native.source",
                                    "unlink_key": "example-unlink-key", "create_key": "example-create-key",
                                    "verify_key": "example-verify-key"}
        calls = []
        ineffective_denials = set()
        transition_active = [False]

        with fixture.installed_gateway(shared, state) as (binary, environment, token, gateway_url):
            foreign_token = foreign_reader(token)
            authenticated = fixture.LocalGateway.app.authenticate
            fixture.LocalGateway.app.authenticate = lambda environ: (
                ("another-tenant", "foreign-viewer") if environ.get("HTTP_AUTHORIZATION") == f"Bearer {foreign_token}"
                else authenticated(environ))
            for binding in selections.values():
                if isinstance(binding, dict) and "authorization" in binding:
                    binding["authorization"] = f"Bearer {token}"
            selections["foreign_tenant"]["authorization"] = f"Bearer {foreign_token}"

            def activate(binding):
                label = binding["stage"]
                denied = label not in ineffective_denials
                calls.append(label)
                state.update(snapshot=restricted if label == "private" else shared,
                             policy=restricted_policy if label == "private" else
                             {**policy, "policy_epoch": 2} if label == "stale_policy" and denied else policy,
                             evidence_granted=label != "evidence")
                if not transition_active[0] or label not in ("revoked", "revoked_cursor", "restored"):
                    state["source_granted"] = not (denied and label in ("source", "revoked", "revoked_cursor"))
                state["policy_authority"] = (
                    (lambda descriptor: descriptor.get("policy_epoch") == 1)
                    if label == "stale_policy" and denied else
                    (lambda descriptor: False) if label == "revoked_cell" else (lambda descriptor: True))

            def api(binding, *, cursor=None, limit=100):
                activate(binding)
                query = [("view", "business_context"), ("product_id", binding["product_id"]),
                         ("as_of", binding["as_of"]), ("limit", limit)]
                if cursor is not None:
                    query.append(("cursor", cursor))
                request = Request(f"{gateway_url}/engineering-insights/v1/projects/"
                                  f"{binding['project_id']}/results?{urlencode(query)}",
                                  headers={"Authorization": binding["authorization"]})
                try:
                    with urlopen(request, timeout=5) as response:
                        return response.status, json.load(response)
                except HTTPError as error:
                    with error:
                        return error.code, json.load(error)

            def cli(binding, *, cursor=None):
                activate(binding)
                command = [str(binary / "adp"), "insights", "context", "show", "--project",
                           binding["project_id"], "--product", binding["product_id"],
                           "--as-of", binding["as_of"], "--json"]
                if cursor is not None:
                    command.extend(("--cursor", cursor))
                result = subprocess.run(command, env=environment, capture_output=True, text=True, timeout=30)
                return result.returncode, json.loads(result.stdout)

            desired = {"kind": "repository", "provider": "github", "namespace": "example",
                       "native_id": "0035", "connection_ref": {"kind": "github_installation", "id": "native.source"}}
            source_state = {"revision": 1, "binding_id": "example-binding", "unlinked": False,
                            "verified": False, "verify_attempt": 0}
            monkeypatch.setattr(result_criterion_source.time, "sleep", lambda seconds: None)

            class Response:
                def __init__(self, document, status):
                    self.status = status
                    self.headers = {"Profile-Revision": str(source_state["revision"])}
                    self.document = document

                def __enter__(self):
                    return self

                def __exit__(self, *args):
                    return False

                def read(self, count):
                    return json.dumps(self.document).encode()

            class Opener:
                def open(self, request, timeout):
                    assert request.full_url.startswith("https://example.invalid/v1/products/example-product/projects/example-project")
                    assert request.get_header("Authorization") == f"Bearer {token}"
                    path = request.full_url.split("/projects/example-project", 1)[1].lstrip("/")
                    method = request.get_method()
                    if method != "GET":
                        assert request.get_header("If-profile-revision") == str(source_state["revision"])
                        assert request.get_header("Idempotency-key") in selections["revocation"].values()
                    if path == "bindings/example-binding" and method == "DELETE":
                        assert request.get_header("Idempotency-key") == selections["revocation"]["unlink_key"]
                        source_state["revision"] += 1
                        source_state["unlinked"] = True
                        state["source_granted"] = "revoked" in ineffective_denials
                        return Response({"id": "example-binding", "status": "unlinked"}, 200)
                    if path == "bindings" and method == "POST":
                        assert json.loads(request.data) == desired
                        assert request.get_header("Idempotency-key") == selections["revocation"]["create_key"]
                        source_state["revision"] += 1
                        source_state["binding_id"] = "restored-binding"
                        return Response({"id": "restored-binding", "selection": desired, "status": "unverified"},
                                        200 if source_state.get("create_replay") else 201)
                    if path == "bindings/restored-binding/verify" and method == "POST":
                        assert request.get_header("Idempotency-key") == selections["revocation"]["verify_key"]
                        source_state["verify_attempt"] += 1
                        source_state["verified"] = source_state["verify_attempt"] > 1
                        state["source_granted"] = source_state["verified"]
                        return Response({"operation_id": "example-verify", "status": "succeeded" if source_state["verified"] else "pending",
                                         "coverage": "complete" if source_state["verified"] else None}, 202)
                    if path == "operations/example-verify" and method == "GET":
                        return Response({"id": "example-verify", "tenant_id": fixture.registry.TENANT,
                                         "project_id": "example-project", "product_id": "example-product",
                                         "kind": "verifyBinding", "state": "succeeded" if source_state["verified"] else "pending",
                                         **({"coverage": "complete"} if source_state["verified"] else {})}, 200)
                    if path == "" and method == "GET":
                        return Response({"tenant_id": fixture.registry.TENANT, "project_id": "example-project",
                                         "product_id": "example-product",
                                         "delivery_home_repository": source_state.get("home")}, 200)
                    if path == "bindings?limit=100" and method == "GET":
                        if source_state["unlinked"] and source_state.pop("fail_revoked_listing", False):
                            raise URLError("controlled missing readback")
                        items = [{"id": "example-binding", "project_id": "example-project", "generation": 1,
                                  "revision": 1, "status": "unlinked" if source_state["unlinked"] else "healthy"}]
                        if not source_state["unlinked"]:
                            items[0]["selection"] = desired
                        if source_state["binding_id"] == "restored-binding":
                            items.append({"id": "restored-binding", "project_id": "example-project", "generation": 1,
                                          "revision": source_state["revision"], "status": "healthy" if source_state["verified"] else "pending",
                                          "selection": desired})
                        return Response({"items": items, "next_cursor": None}, 200)
                    raise AssertionError((path, method))

            monkeypatch.setattr(result_criterion_source.native_source, "build_opener", lambda *args: Opener())

            for criterion_id in ("S13-AC-01", "S13-AC-02", "S13-AC-03"):
                source_state.update(revision=1, binding_id="example-binding", unlinked=False, verified=False,
                                    verify_attempt=0, create_replay=False)
                transition_active[0] = criterion_id == "S13-AC-02"
                receipt = result_criterion_source.observe_policy(manifest, rows[criterion_id], selections,
                                                                  api=api, cli=cli)
                assert receipt["outcome"] == "pass"
                raw = json.dumps(receipt).encode()
                manifest["criteria"] = {criterion_id: {"ref": "protected-policy",
                                                        "sha256": hashlib.sha256(raw).hexdigest()}}
                for phase in ("pilot", "closure"):
                    assert verify_campaign._criterion_document(manifest, {criterion_id: rows[criterion_id]},
                                                               lambda ref: raw, phase)["required_passed"] == 1
                if criterion_id == "S13-AC-02":
                    assert source_state["revision"] == 3 and source_state["verified"]
                    assert source_state["verify_attempt"] == 2
                    assert source_state["unlinked"] and source_state["binding_id"] == "restored-binding"
                if criterion_id == "S13-AC-03":
                    assert source_state["revision"] == 1
                    assert state["source_granted"] and state["evidence_granted"]
                transition_active[0] = False
            assert {"source", "evidence", "private", "revoked", "revoked_cursor", "stale_policy",
                    "revoked_cell", "foreign_project", "foreign_tenant"} <= set(calls)
            for invalid in ({**selections["foreign_tenant"], "tenant_id": fixture.registry.TENANT},
                            {**selections["foreign_tenant"], "authorization": f"Bearer {token}"}):
                wrong = {**selections, "foreign_tenant": invalid}
                observed_foreign = calls.count("foreign_tenant")
                with pytest.raises(ValueError, match="foreign tenant reader lacks a separate identity"):
                    result_criterion_source.observe_policy(manifest, rows["S13-AC-03"], wrong,
                                                           api=api, cli=cli)
                assert calls.count("foreign_tenant") == observed_foreign
            for stage_name in ("revoked", "revoked_cursor", "restored"):
                wrong = {**selections, stage_name: {**selections[stage_name], "authorization": f"Bearer {foreign_token}"}}
                source_state.update(revision=1, binding_id="example-binding", unlinked=False)
                with pytest.raises(ValueError, match="revoked source reader or selected operation differs"):
                    result_criterion_source.observe_policy(manifest, rows["S13-AC-02"], wrong,
                                                           api=api, cli=cli)
                assert not source_state["unlinked"]
            for stage_name, criterion_id in (("stale_policy", "S13-AC-03"),
                                             ("revoked", "S13-AC-02")):
                ineffective_denials.add(stage_name)
                source_state.update(revision=1, binding_id="example-binding", unlinked=False, verified=False,
                                    verify_attempt=0, create_replay=stage_name == "revoked")
                state["source_granted"] = True
                transition_active[0] = criterion_id == "S13-AC-02"
                receipt = result_criterion_source.observe_policy(manifest, rows[criterion_id], selections,
                                                                  api=api, cli=cli)
                assert receipt["outcome"] == "not-run", stage_name
                receipt["outcome"] = "pass"
                raw = json.dumps(receipt).encode()
                manifest["criteria"] = {criterion_id: {"ref": "ineffective-" + stage_name,
                                                        "sha256": hashlib.sha256(raw).hexdigest()}}
                for phase in ("pilot", "closure"):
                    try:
                        verify_campaign._criterion_document(manifest, {criterion_id: rows[criterion_id]},
                                                            lambda ref: raw, phase)
                    except ValueError as error:
                        assert "current source policy readback" in str(error)
                    else:
                        raise AssertionError(f"{stage_name} earned a {phase} pass")
                ineffective_denials.clear()
                transition_active[0] = False
            source_state.update(revision=1, binding_id="example-binding", unlinked=False, verified=False,
                                verify_attempt=0, home={"repository_id": 35})
            try:
                result_criterion_source.observe_policy(manifest, rows["S13-AC-02"], selections, api=api, cli=cli)
            except ValueError as error:
                assert "delivery-home" in str(error)
            else:
                raise AssertionError("delivery-home source was unlinked")
            assert not source_state["unlinked"]
            source_state.update(revision=1, binding_id="example-binding", unlinked=False, verified=False,
                                verify_attempt=0, home=None, fail_revoked_listing=True)
            state["source_granted"] = True
            transition_active[0] = True
            try:
                result_criterion_source.observe_policy(manifest, rows["S13-AC-02"], selections, api=api, cli=cli)
            except ValueError as error:
                assert "readback" in str(error)
            else:
                raise AssertionError("missing unlink readback earned a pass")
            assert source_state["unlinked"] and source_state["verified"] and state["source_granted"]
    finally:
        sys.path.remove(str(Path(__file__).resolve().parents[2] / "poc" / "devlake"))


def test_campaign_current_policy_proves_original_s13_scenarios():
    sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "poc" / "devlake"))
    try:
        import verify_campaign

        shared, _, _, _ = fixture.fixed_snapshot()
        policy = fixture.qualified_shared_policy(shared)
        state = {"snapshot": shared, "policy": policy, "granted": True,
                 "source_granted": True, "evidence_granted": True}
        with fixture.installed_gateway(shared, state) as (binary, environment, token, gateway_url):
            foreign_token = foreign_reader(token)
            authenticated = fixture.LocalGateway.app.authenticate
            fixture.LocalGateway.app.authenticate = lambda environ: (
                ("another-tenant", "foreign-viewer") if environ.get("HTTP_AUTHORIZATION") == f"Bearer {foreign_token}"
                else authenticated(environ))
            authorized = fixture.read_result(binary, environment, token, gateway_url,
                                             fixture.registry.EVENT_TIME)

            def request(*, cursor=None, limit=100, project=None, bearer=None):
                query = [("view", "business_context"), ("product_id", "example-product"),
                         ("as_of", fixture.registry.EVENT_TIME), ("limit", limit)]
                if cursor is not None:
                    query.append(("cursor", cursor))
                endpoint = (f"{gateway_url}/engineering-insights/v1/projects/"
                            f"{project or fixture.registry.PROJECT}/results?{urlencode(query)}")
                call = Request(endpoint, headers={"Authorization": f"Bearer {bearer or token}"})
                try:
                    with urlopen(call, timeout=5) as response:
                        return response.status, json.load(response)
                except HTTPError as error:
                    with error:
                        return error.code, json.load(error)

            def denied(project=None):
                cli_status, cli = fixture.error_command(binary, environment, token,
                                                        project_id=project or fixture.registry.PROJECT)
                api_status, api = fixture.error_readback(gateway_url, token,
                                                         project_id=project or fixture.registry.PROJECT)
                return {"api_status": api_status, "api": api, "cli_status": cli_status, "cli": cli}

            first_status, first_page = request(limit=1)
            assert first_status == 200
            cursor = first_page["next_cursor"]
            state["source_granted"] = False
            source_denial = denied()
            cursor_status, cursor_body = request(cursor=cursor, limit=1)
            state["source_granted"] = True
            assert cursor_status == 404
            state["evidence_granted"] = False
            evidence_denial = denied()
            state["evidence_granted"] = True
            restricted = copy.deepcopy(shared)
            private_cost = copy.deepcopy(shared["facts"][1])
            private_cost["subject_ref"]["record_id"] = "example-private-cost"
            private_cost["amount"] = "900.00"
            restricted["facts"].append(private_cost)
            private_policy = fixture.qualified_shared_policy(restricted)
            private_policy["envelopes"][0]["required_policies"][1]["visibility"] = "private"
            state.update(snapshot=restricted, policy=private_policy)
            private_denial = denied()
            state.update(snapshot=shared, policy=policy)
            restored = fixture.read_result(binary, environment, token, gateway_url,
                                           fixture.registry.EVENT_TIME)
            second_status, second_page = request(cursor=cursor, limit=1)
            assert second_status == 200

            foreign_project = denied("another-project")
            tenant_status, tenant_body = request(bearer=foreign_token)
            assert tenant_status == 404
            state["policy_authority"] = lambda descriptor: descriptor["policy_epoch"] == 1
            state["policy"] = {**policy, "policy_epoch": 2}
            stale_policy = denied()
            state["policy"] = policy
            state["policy_authority"] = lambda descriptor: False
            revoked_cell = denied()
            state["policy_authority"] = lambda descriptor: True
            assert fixture.read_result(binary, environment, token, gateway_url,
                                       fixture.registry.EVENT_TIME) == authorized

        pins = {"source_revision": "a" * 40, "definition_revision": "selected-definition",
                "run_id": "123", "run_attempt": "1",
                "component_digests": {name: "b" * 64 for name in verify_campaign.COMPONENTS}}
        mapping = Path(__file__).resolve().parents[4] / "docs/engineering-insights/devlake-poc/delivery-flow/acceptance-mapping.json"
        rows = {row["criterion_id"]: row for row in json.loads(mapping.read_text())["criteria"]}

        def consume(criterion_id, proof, outcome="pass"):
            row = rows[criterion_id]
            receipt = {**verify_campaign._pilot_pins(pins), "criterion_id": criterion_id,
                       "scenario_id": row["scenario_id"], "evidence_ref": row["scenario_reference"],
                       "observer": "independent-current-policy-source", "outcome": outcome,
                       "observations": {"current_policy": proof}}
            raw = json.dumps(receipt).encode()
            manifest = {**pins, "criteria": {criterion_id: {"ref": "protected-policy-source",
                                                          "sha256": hashlib.sha256(raw).hexdigest()}}}
            for phase in ("pilot", "closure"):
                assert verify_campaign._criterion_document(manifest, {criterion_id: row},
                                                           lambda reference: raw, phase)["required_passed"] == 1

        base = {"source_revision": pins["source_revision"], "authorized": authorized}
        desired = {"kind": "repository", "provider": "github", "namespace": "example", "native_id": "0035",
                   "connection_ref": {"kind": "github_installation", "id": "native.source"}}
        transition = {"selection": {"tenant_id": fixture.registry.TENANT, "project_id": fixture.registry.PROJECT,
                                    "product_id": "example-product", "cell_id": "example-cell",
                                    "binding_id": "example-binding", "source_connection_id": "native.source",
                                    "unlink_key": "example-unlink-key", "create_key": "example-create-key",
                                    "verify_key": "example-verify-key"},
                      "before": {"binding": {"id": "example-binding", "project_id": fixture.registry.PROJECT,
                                             "generation": 1, "revision": 1, "status": "healthy",
                                             "selection": desired}, "profile_revision": 1},
                      "revoked": {"binding": {"id": "example-binding", "project_id": fixture.registry.PROJECT,
                                              "generation": 2, "revision": 1, "status": "unlinked"},
                                  "profile_revision": 2, "unlink": {"id": "example-binding", "status": "unlinked"},
                                  "desired": desired},
                      "restored": {"binding": {"id": "restored-binding", "project_id": fixture.registry.PROJECT,
                                               "generation": 1, "revision": 3, "status": "healthy", "selection": desired},
                                   "profile_revision": 3, "created": {"id": "restored-binding", "selection": desired},
                                   "verification": {"operation_id": "example-verify", "status": "succeeded",
                                                    "coverage": "complete"},
                                   "operation": {"id": "example-verify", "tenant_id": fixture.registry.TENANT,
                                                 "project_id": fixture.registry.PROJECT, "product_id": "example-product",
                                                 "kind": "verifyBinding", "state": "succeeded", "coverage": "complete"}}}
        cases = (
            ("S13-AC-01", {**base, "restored": restored, "refused": {"source": source_denial,
                                "evidence": evidence_denial, "private": private_denial}}),
            ("S13-AC-02", {**base, "source_transition": transition, "cursor": cursor, "first_page": first_page,
                                "revoked": source_denial,
                                "revoked_cursor": {"api_status": cursor_status, "api": cursor_body},
                                "restored": second_page}),
            ("S13-AC-03", {**base, "restored": restored, "refused": {
                                "foreign_project": foreign_project,
                                "foreign_tenant": {"api_status": tenant_status, "api": tenant_body,
                                                   "tenant_id": "another-tenant"},
                                "stale_policy": stale_policy, "revoked_cell": revoked_cell}}),
        )
        for criterion_id, proof in cases:
            consume(criterion_id, proof)
            if criterion_id == "S13-AC-03":
                for foreign in ({**proof["refused"]["foreign_tenant"],
                                 "tenant_id": fixture.registry.TENANT},
                                {**proof["refused"]["foreign_tenant"], "api_status": 401,
                                 "api": {"error": {"code": "unauthenticated",
                                                    "message": "Result unavailable"}}}):
                    changed = copy.deepcopy(proof)
                    changed["refused"]["foreign_tenant"] = foreign
                    with pytest.raises(ValueError, match="current source policy readback"):
                        consume(criterion_id, changed)
            stale = copy.deepcopy(proof)
            stale["source_revision"] = "f" * 40
            try:
                consume(criterion_id, stale)
            except ValueError as error:
                assert "current source policy readback" in str(error)
            else:
                raise AssertionError("stale source policy earned a pass")
    finally:
        sys.path.remove(str(Path(__file__).resolve().parents[2] / "poc" / "devlake"))


def test_source_policy_reads():
    shared, _, _, _ = fixture.fixed_snapshot()
    shared_policy = fixture.qualified_shared_policy(shared)
    state = {
        "snapshot": shared, "policy": shared_policy, "granted": True,
        "source_granted": True, "evidence_granted": True,
    }
    with fixture.installed_gateway(shared, state) as (binary, environment, token, gateway_url):
        authorized = fixture.read_result(binary, environment, token, gateway_url, fixture.registry.EVENT_TIME)
        assert authorized["work_count"] == 1
        assert authorized["cost_by_currency"] == {"USD": "10.00"}
        assert authorized["coverage"] == "complete"
        assert {item["subject_ref"]["record_id"] for item in authorized["contexts"]} == {
            "example-work", "example-cost"
        }
        assert len(fixture.LocalGateway.requests) == 2

        for grant in ("source_granted", "evidence_granted"):
            state[grant] = False
            cli_exit, cli = fixture.error_command(binary, environment, token)
            api_status, api = fixture.error_readback(gateway_url, token)
            assert (cli_exit, cli["error"]["code"]) == (5, "not_found")
            assert (api_status, api) == (
                404, {"error": {"code": "not_found", "message": "Result unavailable"}}
            )
            assert not any(hidden in json.dumps(cli) + json.dumps(api) for hidden in (
                "example-cost", "example-work", "example-source", "10.00", "work_count"
            ))
            state[grant] = True

        restricted = copy.deepcopy(shared)
        private_cost = copy.deepcopy(shared["facts"][1])
        private_cost["subject_ref"]["record_id"] = "example-private-cost"
        private_cost["amount"] = "900.00"
        restricted["facts"].append(private_cost)
        private_link = copy.deepcopy(shared["relationships"][1])
        private_link["relationship_id"] = "example-private-link"
        private_link["from_ref"] = private_cost["subject_ref"]
        restricted["relationships"].append(private_link)
        private_policy = fixture.qualified_shared_policy(restricted)
        private_policy["envelopes"][0]["required_policies"][1]["visibility"] = "private"
        state["snapshot"] = restricted
        state["policy"] = private_policy
        cli_exit, cli = fixture.error_command(binary, environment, token)
        api_status, api = fixture.error_readback(gateway_url, token)
        assert (cli_exit, cli["error"]["code"]) == (4, "projection_incomplete")
        assert (api_status, api) == (
            409, {"error": {"code": "projection_incomplete", "message": "Result unavailable"}}
        )
        assert "900.00" not in json.dumps(cli) + json.dumps(api)
        assert "example-private-cost" not in json.dumps(cli) + json.dumps(api)

        state["snapshot"] = shared
        state["policy"] = shared_policy
        current = fixture.read_result(binary, environment, token, gateway_url, fixture.registry.EVENT_TIME)
        assert (current["work_count"], current["cost_by_currency"], current["coverage"]) == (
            1, {"USD": "10.00"}, "complete"
        )


def test_live_revocation():
    shared, _, _, _ = fixture.fixed_snapshot()
    state = {
        "snapshot": shared, "policy": fixture.qualified_shared_policy(shared),
        "granted": True, "source_granted": True, "evidence_granted": True,
    }
    with fixture.installed_gateway(shared, state) as (_, _, token, gateway_url):
        endpoint = f"{gateway_url}/engineering-insights/v1/projects/{fixture.registry.PROJECT}/results"

        def request(*, limit=100, cursor=None):
            params = [
                ("view", "business_context"), ("product_id", "example-product"),
                ("as_of", fixture.registry.EVENT_TIME), ("limit", limit),
            ]
            if cursor is not None:
                params.append(("cursor", cursor))
            call = Request(f"{endpoint}?{urlencode(params)}", headers={"Authorization": f"Bearer {token}"})
            try:
                with urlopen(call, timeout=15) as response:
                    return response.status, response.read()
            except HTTPError as error:
                with error:
                    return error.code, error.read()

        status, body = request(limit=1)
        assert status == 200
        cursor = json.loads(body)["next_cursor"]
        assert cursor
        loaded = threading.Event()
        release = threading.Event()
        reads = 0
        pause = False

        def on_snapshot_load():
            nonlocal reads
            reads += 1
            if pause:
                loaded.set()
                assert release.wait(timeout=10), "snapshot load barrier timed out"

        state["on_snapshot_load"] = on_snapshot_load
        for grant in ("source_granted", "evidence_granted", "granted"):
            loaded.clear()
            release.clear()
            pause = True
            before = reads
            with ThreadPoolExecutor(max_workers=1) as executor:
                pending = executor.submit(request)
                try:
                    assert loaded.wait(timeout=5), "snapshot load was not reached"
                    state[grant] = False
                finally:
                    release.set()
                status, body = pending.result(timeout=15)
            pause = False
            assert reads == before + 1
            assert status == 404
            assert json.loads(body) == {"error": {"code": "not_found", "message": "Result unavailable"}}
            assert not any(value in body for value in (b"example-work", b"example-cost", b"10.00"))

            for options in ({}, {"limit": 1, "cursor": cursor}):
                status, body = request(**options)
                assert status == 404
                assert json.loads(body) == {"error": {"code": "not_found", "message": "Result unavailable"}}
                assert reads == before + 1

            state[grant] = True
            status, body = request(limit=1, cursor=cursor)
            assert status == 200
            assert len(json.loads(body)["contexts"]) == 1


def test_scope_boundaries():
    shared, _, _, _ = fixture.fixed_snapshot()
    policy = fixture.qualified_shared_policy(shared)
    state = {"snapshot": shared, "policy": policy, "granted": True}
    trusted_realm = tuple(policy["envelopes"][0][key] for key in (
        "realm_id", "realm_revision", "descriptor_digest"
    ))
    outage = [False]

    def current_authority(descriptor):
        if outage[0]:
            raise OSError("authority unavailable")
        return descriptor["policy_epoch"] == policy["policy_epoch"] and all(
            tuple(envelope[key] for key in ("realm_id", "realm_revision", "descriptor_digest")) == trusted_realm
            for envelope in descriptor["envelopes"]
        )

    state["policy_authority"] = current_authority
    reads = []
    state["on_snapshot_load"] = lambda: reads.append((state["snapshot"]["dataset_version"]))
    with fixture.installed_gateway(shared, state) as (_, _, token, gateway_url):
        def request(*, project=fixture.registry.PROJECT, bearer=None, cursor=None, limit=1, extra=()):
            query = [
                ("view", "business_context"), ("product_id", "example-product"),
                ("as_of", fixture.registry.EVENT_TIME), ("limit", limit), *extra,
            ]
            if cursor is not None:
                query.append(("cursor", cursor))
            url = (f"{gateway_url}/engineering-insights/v1/projects/{project}/results"
                   f"?{urlencode(query)}")
            call = Request(url, headers={"Authorization": f"Bearer {token if bearer is None else bearer}"})
            try:
                with urlopen(call, timeout=5) as response:
                    return response.status, response.read(), response.headers
            except HTTPError as error:
                with error:
                    return error.code, error.read(), error.headers

        def denied(expected_status, expected_code, *, no_snapshot=True, **kwargs):
            before = len(reads)
            status, body, headers = request(**kwargs)
            assert status == expected_status
            assert json.loads(body) == {"error": {"code": expected_code, "message": "Result unavailable"}}
            assert headers["Cache-Control"] == "no-store"
            assert not any(hidden in body for hidden in (
                b"example-work", b"example-cost", b"example-source", b"10.00", b"work_count",
                b"dataset_version",
            ))
            if no_snapshot:
                assert len(reads) == before

        status, body, _ = request()
        assert status == 200
        assert json.loads(body)["cost_by_currency"] == {"USD": "10.00"}
        old_cursor = json.loads(body)["next_cursor"]
        assert old_cursor

        denied(404, "not_found", project="other-project")
        denied(401, "unauthenticated", bearer=token + ".other-tenant")
        denied(400, "invalid_request", project="..")
        denied(400, "invalid_request", extra=(("path", "results/v1/other-project/published.json"),))
        denied(400, "invalid_request", no_snapshot=False, cursor="0." + "a" * 513)
        denied(400, "invalid_request", limit=101)

        state["policy"] = None
        denied(409, "projection_incomplete")
        denied(409, "projection_incomplete", cursor=old_cursor)
        for field, value in (("tenant_id", "other-tenant"), ("project_id", "other-project")):
            foreign = copy.deepcopy(policy)
            foreign[field] = value
            state["policy"] = foreign
            denied(409, "projection_incomplete")
        foreign = copy.deepcopy(policy)
        foreign["envelopes"][0]["realm_id"] = "other-realm"
        state["policy"] = foreign
        denied(404, "not_found")
        unqualified = copy.deepcopy(policy)
        unqualified["envelopes"][0]["audience"] = "private"
        state["policy"] = unqualified
        denied(409, "projection_incomplete")
        unqualified = copy.deepcopy(policy)
        unqualified["schema_version"] = "results-policy/2.0"
        state["policy"] = unqualified
        denied(409, "projection_incomplete")
        foreign = copy.deepcopy(policy)
        foreign["policy_epoch"] += 1
        state["policy"] = foreign
        denied(404, "not_found", cursor=old_cursor)
        state["policy"] = policy

        outage[0] = True
        denied(409, "projection_incomplete")
        denied(409, "projection_incomplete", cursor=old_cursor)
        outage[0] = False
        status, body, _ = request(cursor=old_cursor)
        assert status == 200
        assert len(json.loads(body)["contexts"]) == 1

        other_version = copy.deepcopy(shared)
        other_version["dataset_version"] = "example-dataset-2"
        state["snapshot"] = other_version
        state["policy"] = fixture.qualified_shared_policy(other_version)
        status, body, _ = request()
        assert status == 200
        foreign_cursor = json.loads(body)["next_cursor"]
        assert foreign_cursor
        state["snapshot"] = shared
        state["policy"] = policy
        denied(400, "invalid_request", no_snapshot=False, cursor=foreign_cursor)
        status, body, _ = request(cursor=old_cursor)
        assert status == 200
        assert json.loads(body)["dataset_version"] == shared["dataset_version"]
