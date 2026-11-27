"""CI guard: no internal-plane endpoint may read or write promotion state.

Issue #4196. This is the automated half of the story, and it deliberately ships
with the migration rather than after it.

**Why this guard exists.** Agent pods are trusted *internal* callers: they can
reach any `/internal/v1/*` endpoint with any HTTP method. That is not a bug
today — no internal endpoint touches promotion state. But if one ever did, agents
would gain write access to the record of what was approved with **no permission
change, no agent-side code change, and nothing to trigger a security review**.
The EPIC's central guarantee — that an agent cannot fake having been approved —
would fail silently.

A boundary that one line of config can erase is not a boundary. And retrofitting
this guard later means auditing already-merged work, which is why it is not split
out into a follow-up.

**Why it fails closed.** The route-inventory test asserts **equality** against an
allowlist rather than scanning only today's routes. A test that merely iterates
the current surface passes vacuously the moment someone adds a route — the exact
case it is supposed to catch. Equality means a NEW internal route breaks the
build until a human adds it to the allowlist, at which point they have to look at
whether it touches promotion state. Shaped after
`tests/budget/test_routes.py:344-360` (equality-against-allowlist) and
`tests/proxy/test_agent_run_id.py:94-116` (walking `route.dependant`).

Plain pytest under the existing `Test` job — **no workflow change needed**.
"""

import ast
import inspect
from pathlib import Path

import pytest

SRC_DIR = Path(__file__).resolve().parents[2] / "src"
INTERNAL_DIR = SRC_DIR / "internal"

# Every module that contributes routes to the internal plane. Equality-checked
# below, so a new internal_*_routes.py module fails the build until listed.
INTERNAL_ROUTE_MODULES = (
    "src.internal.routes",
    "src.internal.credential_routes",
    "src.internal.assume_role_routes",
    "src.internal.provenance_routes",
    "src.internal.status_callback_routes",
    # #4720: only knowledge registry/catalog state and ingestion backends are
    # reachable. Neither module nor its helpers imports promotion models or
    # reads/writes orchestration promotion state.
    "src.internal.ingestion_control_routes",
    "src.internal.ingestion_refresh_routes",
    "src.internal.admin_routes",
    # PMM-03 bounded-probe admission and result recording only. Reviewed at
    # 46b62cf8: it imports no orchestration package/model/table and cannot read
    # or mutate release-promotion state.
    "src.internal.persona_model_probe_routes",
    # w6-05 credential evidence, revocation state and operation-bound delivery.
    # Reviewed for this guard's specific question: it imports no orchestration
    # package, model or repository and references none of ORCHESTRATION_TABLES or
    # ORCHESTRATION_SYMBOLS, so it cannot read or mutate release-promotion state.
    # Its reads and writes are confined to credential ownership, delegation and
    # the credential-delivery audit trail.
    "src.internal.vault_evidence_routes",
    # Reads one existing paid lease after run/pod and scope verification. No
    # admission, approval mutation or release-promotion state is reachable.
    "src.internal.controller_execution_routes",
    "src.internal.domain_operation_routes",
    "src.internal.domain_operation_binding_proof_routes",
    "src.internal.l5_credential_routes",
    "src.internal.l5_product_routes",
    "src.internal.l5_snapshot_routes",
    # Schedule admission uses current Product, source, binding and delegation
    # authority. It cannot approve or advance an orchestration release.
    "src.internal.l5_schedule_routes",
    # L5 publication forwarding and current-authority checks access Product,
    # run, binding, delegation and Task records, never promotion state.
    "src.internal.l5_consumer_routes",
    "src.internal.connector_context_routes",
)

# The full internal-plane surface as of this change, as (path, method) pairs.
# THIS IS AN ALLOWLIST AND IT IS CHECKED FOR EQUALITY. Adding an internal route
# requires adding it here — and that is the review moment where someone must
# confirm the route does not read or write promotion state.
EXPECTED_INTERNAL_ROUTES = {
    ("/internal/v1/tools/authorize", "POST"),
    ("/internal/v1/tools/l5-list", "POST"),
    ("/internal/v1/tools/l5-call", "POST"),
    ("/internal/v1/tools/outcome", "POST"),
    ("/internal/v1/tools/outcome-repair", "POST"),
    # Native tool dispatch and cleanup consume existing owner-approved authority
    # and write bounded dispatch/cleanup claims, tool receipts and budget holds.
    # Their native-test adapters do not read or mutate release-promotion state.
    ("/internal/v1/tools/native-dispatch", "POST"),
    ("/internal/v1/tools/native-cleanup", "POST"),
    ("/internal/v1/issue-magic-link", "POST"),
    ("/internal/v1/resolve-user", "POST"),
    ("/internal/v1/resolve-installation", "POST"),
    ("/internal/v1/user-credentials", "GET"),
    ("/internal/v1/proxy-request", "POST"),
    ("/internal/v1/credential-materialize", "POST"),
    ("/internal/v1/credential-raw-read", "POST"),
    ("/internal/v1/credential-assume-role", "POST"),
    ("/internal/v1/github-installation-token", "POST"),
    ("/internal/v1/l5/credential-session", "POST"),
    ("/internal/v1/l5/knowledge-publication-session", "POST"),
    ("/internal/v1/l5/contribution-authority", "POST"),
    # CloudWatch admission verifies current Product, alarm, delegation and
    # feature budget; it writes only L5 event/run records and queue work.
    # It cannot read, approve or advance orchestration release-promotion state.
    ("/internal/v1/l5/devops/alarm-admissions", "POST"),
    ("/internal/v1/l5/well-architected/schedule-admissions", "POST"),
    ("/internal/v1/l5/transform/schedule-admissions", "POST"),
    # Verify a leased operator candidate and capture its permitted source only;
    # neither route changes binding qualification or orchestration promotion.
    ("/internal/v1/l5/transform/qualification-authority", "POST"),
    ("/internal/v1/l5/transform/qualification-source", "POST"),
    ("/internal/v1/l5/security/schedule-admissions", "POST"),
    # Current Product consent, billing scope and run budget only; the FinOps
    # schedule path has no orchestration promotion model or state access.
    ("/internal/v1/l5/finops/schedule-admissions", "POST"),
    # Captures a scoped setup document; it has no promotion-state mutation.
    ("/internal/v1/l5/security/setup-document", "POST"),
    ("/internal/v1/context/l5-contributions", "POST"),
    ("/internal/v1/context/l5-contributions/{contribution_id}", "GET"),
    ("/internal/v1/context/l5-contributions/{contribution_id}/projection", "GET"),
    ("/internal/v1/context/l5-contributions/{contribution_id}/invalidate", "POST"),
    ("/internal/v1/context/l5-devops-contributions", "POST"),
    ("/internal/v1/context/l5-devops-contributions/{contribution_id}", "GET"),
    ("/internal/v1/context/l5-devops-contributions/{contribution_id}/projection", "GET"),
    ("/internal/v1/context/l5-devops-contributions/{contribution_id}/invalidate", "POST"),
    ("/internal/v1/context/l5-cost-contributions", "POST"),
    ("/internal/v1/context/l5-cost-contributions/{contribution_id}", "GET"),
    ("/internal/v1/context/l5-cost-contributions/{contribution_id}/projection", "GET"),
    ("/internal/v1/context/l5-cost-contributions/{contribution_id}/invalidate", "POST"),
    ("/internal/v1/context/l5-transform-contributions", "POST"),
    ("/internal/v1/context/l5-transform-contributions/{contribution_id}", "GET"),
    ("/internal/v1/context/l5-transform-contributions/{contribution_id}/projection", "GET"),
    ("/internal/v1/context/l5-transform-contributions/{contribution_id}/invalidate", "POST"),
    ("/internal/v1/context/l5-wa-contributions", "POST"),
    ("/internal/v1/context/l5-wa-contributions/{contribution_id}", "GET"),
    ("/internal/v1/context/l5-wa-contributions/{contribution_id}/projection", "GET"),
    ("/internal/v1/context/l5-wa-contributions/{contribution_id}/invalidate", "POST"),
    ("/internal/v1/insights/l5-devops-contributions", "POST"),
    ("/internal/v1/insights/l5-devops-contributions/{contribution_id}", "GET"),
    ("/internal/v1/insights/l5-devops-contributions/{contribution_id}/projection", "GET"),
    ("/internal/v1/insights/l5-devops-contributions/{contribution_id}/invalidate", "POST"),
    ("/internal/v1/insights/l5-cost-contributions", "POST"),
    ("/internal/v1/insights/l5-cost-contributions/{contribution_id}", "GET"),
    ("/internal/v1/insights/l5-cost-contributions/{contribution_id}/projection", "GET"),
    ("/internal/v1/insights/l5-cost-contributions/{contribution_id}/invalidate", "POST"),
    ("/internal/v1/insights/l5-transform-contributions", "POST"),
    ("/internal/v1/insights/l5-transform-contributions/{contribution_id}", "GET"),
    ("/internal/v1/insights/l5-transform-contributions/{contribution_id}/projection", "GET"),
    ("/internal/v1/insights/l5-transform-contributions/{contribution_id}/invalidate", "POST"),
    ("/internal/v1/insights/l5-wa-contributions", "POST"),
    ("/internal/v1/insights/l5-wa-contributions/{contribution_id}", "GET"),
    ("/internal/v1/insights/l5-wa-contributions/{contribution_id}/projection", "GET"),
    ("/internal/v1/insights/l5-wa-contributions/{contribution_id}/invalidate", "POST"),
    ("/internal/v1/insights/usage-export", "GET"),
    ("/internal/v1/products/{product_id}/projects/{project_id}", "GET"),
    ("/internal/v1/products/{product_id}/projects/{project_id}/revisions/{revision}", "GET"),
    ("/internal/v1/products/{product_id}/projects/{project_id}/changes", "GET"),
    ("/internal/v1/products/{product_id}/projects/{project_id}/project-bindings", "GET"),
    ("/internal/v1/products/{product_id}/projects/{project_id}/bindings", "GET"),
    ("/internal/v1/products/{product_id}/projects/{project_id}/sources", "GET"),
    ("/internal/v1/products/{product_id}/projects/{project_id}/source-snapshots/{snapshot_id}/read", "POST"),
    ("/internal/v1/connector-contexts/module/{tenant_id}", "PUT"),
    ("/internal/v1/connector-contexts/resolve", "POST"),
    ("/internal/v1/connector-contexts/{handle}", "GET"),
    ("/internal/v1/connector-contexts/{handle}/derive", "POST"),
    ("/internal/v1/provenance", "POST"),
    ("/internal/v1/knowledge-assets/status-callback", "POST"),
    ("/internal/v1/knowledge-assets/ingestion-control", "POST"),
    ("/internal/v1/knowledge-assets/refresh", "POST"),
    ("/internal/v1/admin/tenant-config/{tenant}", "GET"),
    ("/internal/v1/admin/audit-entries", "GET"),
    ("/internal/v1/persona-model-probes/claim", "POST"),
    ("/internal/v1/persona-model-probes/{slot_id}/start", "POST"),
    ("/internal/v1/persona-model-probes/{slot_id}/complete", "POST"),
    ("/internal/v1/credential-evidence", "POST"),
    ("/internal/v1/credential-revocation-state", "POST"),
    ("/internal/v1/credential-delivery", "POST"),
    # Same delivery authority checks, with version metadata only and no new
    # access to release-promotion state.
    ("/internal/v1/credential-delivery/preflight", "POST"),
    ("/internal/v1/controller-execution/authority", "POST"),
    ("/internal/v1/controller-execution/current-identity", "POST"),
    ("/internal/v1/controller-execution/serving-result", "POST"),
    ("/internal/v1/controller-execution/issue-admission", "POST"),
    ("/internal/v1/controller-execution/current-identity/readiness", "POST"),
    ("/internal/v1/controller-execution/provider-session", "POST"),
    ("/internal/v1/controller-execution/provider-preflight", "POST"),
    ("/internal/v1/controller-execution/producer-readiness", "POST"),
    ("/internal/v1/controller-execution/binding-proof", "POST"),
    ("/internal/v1/controller-execution/dispatch", "POST"),
    # Original admission recovery touches only Harness/domain authority and the
    # protected dispatch store; it cannot mutate orchestration promotion state.
    ("/internal/v1/controller-execution/recover-undispatched", "POST"),
    ("/internal/v1/controller-execution/recover-uncredentialed", "POST"),
    # Same original-domain recovery boundary with owner start-barrier evidence;
    # no release-promotion state is read or mutated.
    ("/internal/v1/controller-execution/recover-unstarted-planning", "POST"),
    # Interrupted planning joins protected owner evidence to an original domain
    # admission and Harness retry receipt; it cannot access promotion state.
    ("/internal/v1/controller-execution/recover-interrupted-planning", "POST"),
    # Bootstrap retry reads domain journals and cannot mutate orchestration state.
    ("/internal/v1/controller-execution/recover-unstarted-bootstrap", "POST"),
    # Settled bootstrap recovery changes only the original domain/Harness claim,
    # after fresh approval and protected owner evidence; no promotion state.
    ("/internal/v1/controller-execution/recover-settled-bootstrap", "POST"),
    # Owner-verified saved-plan completion is confined to the original domain
    # approval, Harness lease/receipt and protected provider evidence. Its shared
    # recovery handler cannot read or mutate orchestration promotion state.
    ("/internal/v1/controller-execution/complete-saved-plan", "POST"),
    # Partial recovery observes original domain evidence or records its Harness
    # receipt after producer/human approval checks. The handler imports no
    # orchestration model/repository and cannot alter release-promotion state.
    ("/internal/v1/controller-execution/partial-apply-observation", "POST"),
    ("/internal/v1/controller-execution/repair-partial-apply", "POST"),
    ("/internal/v1/controller-execution/task/acquire", "POST"),
    ("/internal/v1/controller-execution/bootstrap", "POST"),
    ("/internal/v1/controller-execution/task/heartbeat", "POST"),
    ("/internal/v1/controller-execution/task/ack", "POST"),
    ("/internal/v1/controller-execution/task/status", "POST"),
    ("/internal/v1/controller-execution/verify-run", "POST"),
    ("/internal/v1/controller-execution/renew", "POST"),
    ("/internal/v1/controller-execution/lease", "POST"),
    ("/internal/v1/controller-execution/recovery/scope", "POST"),
    ("/internal/v1/controller-execution/recovery/authority", "POST"),
    ("/internal/v1/controller-execution/recovery/observe", "POST"),
    ("/internal/v1/controller-execution/recovery/inventory", "POST"),
    # Original-claim-bound lifecycle observations only. The domain reads saved
    # artifacts and provider facts; this route has no promotion-state access.
    ("/internal/v1/controller-execution/recovery/lifecycle", "POST"),
    ("/internal/v1/controller-execution/recovery/account-creation", "POST"),
    ("/internal/v1/controller-execution/recovery/bootstrap", "POST"),
    ("/internal/v1/controller-execution/recovery/settlement", "POST"),
}

# Promotion state: the tables and models this guard protects. A reference to any
# of these names from internal-plane code is a build failure.
ORCHESTRATION_TABLES = frozenset(
    {
        "orchestration_flows",
        "orchestration_nodes",
        "orchestration_edges",
        "orchestration_accepted_plans",
        "orchestration_decisions",
    }
)

ORCHESTRATION_SYMBOLS = frozenset(
    {
        "OrchestrationFlow",
        "OrchestrationNode",
        "OrchestrationEdge",
        "OrchestrationAcceptedPlan",
        "OrchestrationDecision",
        "OrchestrationRepository",
    }
)


def _internal_route_modules():
    """Import every internal-plane router module."""
    from importlib import import_module

    return [import_module(path) for path in INTERNAL_ROUTE_MODULES]


def _internal_routes():
    """Every (path, method) pair on the internal plane."""
    routes = set()
    for module in _internal_route_modules():
        for route in module.router.routes:
            path = getattr(route, "path", None)
            for method in getattr(route, "methods", set()) or set():
                if path:
                    routes.add((path, method))
    return routes


def _internal_source_files():
    """Every Python file under src/internal/."""
    return sorted(p for p in INTERNAL_DIR.glob("*.py") if p.name != "__init__.py")


class TestInternalPlaneInventory:
    """Fail-closed: the internal surface cannot grow without review."""

    def test_internal_route_modules_are_exactly_the_known_set(self):
        """A new src/internal/*_routes.py module fails until it is listed.

        Without this, a whole new internal router could appear and every other
        test in this file would keep passing while never inspecting it.
        """
        discovered = {f"src.internal.{p.stem}" for p in _internal_source_files() if p.stem.endswith("routes")}
        assert discovered == set(INTERNAL_ROUTE_MODULES), (
            "internal-plane route modules changed.\n"
            "  unlisted (add to INTERNAL_ROUTE_MODULES only after confirming it does not "
            f"touch promotion state): {sorted(discovered - set(INTERNAL_ROUTE_MODULES))}\n"
            f"  listed but missing: {sorted(set(INTERNAL_ROUTE_MODULES) - discovered)}"
        )

    def test_internal_route_surface_is_exactly_the_allowlist(self):
        """Equality, not subset — a NEW internal route must break this test.

        This is the whole mechanism. Agent pods can call any internal route with
        any method, so every addition to this surface is a security-relevant
        change and has to be seen by a human. If you are here because you added a
        route: confirm it does not read or write the orchestration tables, then
        add it to EXPECTED_INTERNAL_ROUTES.
        """
        actual = _internal_routes()
        added = actual - EXPECTED_INTERNAL_ROUTES
        removed = EXPECTED_INTERNAL_ROUTES - actual

        assert actual == EXPECTED_INTERNAL_ROUTES, (
            "the internal-plane route surface changed.\n"
            f"  ADDED (must be confirmed not to touch promotion state, then allowlisted): {sorted(added)}\n"
            f"  REMOVED (delete from EXPECTED_INTERNAL_ROUTES): {sorted(removed)}"
        )


class TestNoPromotionStateOnInternalPlane:
    """The guard proper: promotion state is unreachable from the internal plane."""

    @pytest.mark.parametrize("path", _internal_source_files(), ids=lambda p: p.name)
    def test_internal_module_does_not_import_orchestration(self, path):
        """No internal-plane module imports the orchestration package.

        Static AST check, so it holds regardless of whether the import is
        reachable at runtime — an unused import today is a used one tomorrow.
        """
        tree = ast.parse(path.read_text(), filename=str(path))
        offenders = []

        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if "orchestration" in alias.name:
                        offenders.append(alias.name)
            elif isinstance(node, ast.ImportFrom):
                if node.module and "orchestration" in node.module:
                    offenders.append(node.module)
                # Also catch `from src.orchestration import models`-style names.
                if node.module and node.module.endswith("orchestration"):
                    offenders.extend(a.name for a in node.names)

        assert offenders == [], (
            f"{path.name} imports orchestration code: {offenders}. "
            "Promotion state must not be reachable from the internal plane — agent "
            "pods can call every internal route with any HTTP method, so an import "
            "here silently grants agents write access to what was approved."
        )

    @pytest.mark.parametrize("path", _internal_source_files(), ids=lambda p: p.name)
    def test_internal_module_does_not_reference_orchestration_models(self, path):
        """No internal-plane module names an orchestration model class."""
        source = path.read_text()
        tree = ast.parse(source, filename=str(path))

        referenced = {node.id for node in ast.walk(tree) if isinstance(node, ast.Name) and node.id in ORCHESTRATION_SYMBOLS}
        referenced |= {node.attr for node in ast.walk(tree) if isinstance(node, ast.Attribute) and node.attr in ORCHESTRATION_SYMBOLS}

        assert referenced == set(), f"{path.name} references orchestration models: {sorted(referenced)}"

    @pytest.mark.parametrize("path", _internal_source_files(), ids=lambda p: p.name)
    def test_internal_module_does_not_name_orchestration_tables(self, path):
        """No internal-plane module contains a raw orchestration table name.

        Catches the bypass the model check misses: hand-written SQL against the
        tables, which needs no import at all.
        """
        source = path.read_text()
        found = sorted(t for t in ORCHESTRATION_TABLES if t in source)
        assert found == [], (
            f"{path.name} references orchestration tables in raw SQL: {found}. Raw SQL bypasses both the ORM append-only guard and tenant scoping."
        )

    def test_no_internal_route_handler_touches_orchestration(self):
        """Runtime check over each handler's own source.

        The file-level checks above cover the module; this narrows to the actual
        registered endpoints, following the `route.dependant`-walking shape of
        `tests/proxy/test_agent_run_id.py`. Belt and braces: a handler could be
        defined elsewhere and merely registered here.
        """
        offenders = []

        for module in _internal_route_modules():
            for route in module.router.routes:
                endpoint = getattr(route, "endpoint", None)
                callables = [endpoint] if endpoint else []
                # Include the route's dependency callables — a dependency is as
                # good a place to reach promotion state as the handler body.
                for dep in getattr(getattr(route, "dependant", None), "dependencies", []) or []:
                    if getattr(dep, "call", None):
                        callables.append(dep.call)

                for fn in callables:
                    try:
                        source = inspect.getsource(fn)
                    except (OSError, TypeError):
                        continue
                    hits = sorted({name for name in ORCHESTRATION_SYMBOLS if name in source} | {t for t in ORCHESTRATION_TABLES if t in source})
                    if hits:
                        offenders.append((getattr(route, "path", "?"), getattr(fn, "__name__", str(fn)), hits))

        assert offenders == [], f"internal-plane handlers/dependencies touch promotion state: {offenders}"


class TestOrchestrationRouterIsOperatorPlane:
    """The orchestration router exists (Issue #4200) and is operator-plane only.

    Issue #4196 shipped storage with no router at all, and asserted that. Its
    docstring set the instruction this class follows: "When a later story adds an
    operator-plane router, this test changes to assert it is NOT in UNIT_MODULES'
    internal set — it should not simply be deleted."

    #4200 added `POST /orchestration/flows/{flow_id}/amendments`, so the
    no-router assertion is now converted rather than dropped. What has to stay
    true is narrower but is the part that actually matters: the router is reachable
    only from the Cognito-authenticated operator plane, never from `/internal/v1/*`
    where agent pods can call anything with any method.
    """

    def test_orchestration_package_still_exports_no_router(self):
        """The PACKAGE (`src/orchestration/__init__.py`) must stay router-free.

        `app.py` auto-registers any `router` attribute on a listed module. The
        router lives in the `src.orchestration.routes` submodule, which is listed
        explicitly; re-exporting it from the package would create a second
        registration path that no allowlist here covers.
        """
        import src.orchestration as orchestration

        assert not hasattr(orchestration, "router"), (
            "src.orchestration (the package) now re-exports a `router`. Keep the router in "
            "src.orchestration.routes so registration stays explicit and single-path."
        )

    def test_orchestration_routes_are_registered_on_the_operator_plane(self):
        """The router is in UNIT_MODULES under its own non-internal module path."""
        from src.app import UNIT_MODULES

        assert "src.orchestration.routes" in UNIT_MODULES, "src.orchestration.routes is not registered; the amendment endpoint would 404."

    def test_draft_router_is_registered_on_the_operator_plane(self):
        """Issue #4528's draft-registration router is operator-plane, like the rest.

        It is a separate module because it carries a *weaker* permission
        (`PLAN_DRAFT`, see the sibling test below), and `routes.py`'s guarantee is
        that nothing on it is reachable below approval authority. Separate module,
        same plane: the weaker permission must not come with weaker
        authentication.
        """
        from src.app import UNIT_MODULES

        assert "src.orchestration.draft_routes" in UNIT_MODULES, "src.orchestration.draft_routes is not registered; draft registration would 404."

    def test_intake_router_is_registered_on_the_operator_plane(self):
        """Issue #5331's intake-conversation router, same plane as the rest.

        A third module for the same structural reason as the second: it carries
        permissions weaker than approval authority (`PLAN_DRAFT` to speak in a
        planning conversation, `USAGE_READ` to read one back), and `routes.py`'s
        guarantee is that nothing on it is reachable below `PLAN_APPROVE`. Separate
        module, identical authentication — a weaker permission must never arrive
        with weaker authentication.
        """
        from src.app import UNIT_MODULES

        assert "src.orchestration.intake_routes" in UNIT_MODULES, (
            "src.orchestration.intake_routes is not registered; `adp flow start` would 404 rather than plan."
        )

    def test_orchestration_is_not_registered_as_an_internal_module(self):
        """Registering orchestration routes under /internal/v1 is the failure mode."""
        from src.app import UNIT_MODULES

        internal_orchestration = [m for m in UNIT_MODULES if "orchestration" in m and "internal" in m]
        assert internal_orchestration == [], f"orchestration registered on the internal plane: {internal_orchestration}"

    def test_orchestration_router_is_not_in_the_internal_route_surface(self):
        """No orchestration path may appear under the internal-plane prefix.

        Belt and braces against the mount-path variant of the mistake: a router
        listed as an operator module could still declare an `/internal/v1` prefix
        and land on the plane agents can reach.
        """
        from src.orchestration.routes import router as orchestration_router

        internal_paths = [route.path for route in orchestration_router.routes if "/internal/" in getattr(route, "path", "")]
        assert internal_paths == [], f"orchestration router declares internal-plane paths: {internal_paths}"

        assert _internal_routes().isdisjoint(
            {(route.path, method) for route in orchestration_router.routes for method in getattr(route, "methods", set()) or set()}
        ), "an orchestration route collides with the internal-plane surface"

    def test_every_orchestration_route_requires_authentication_and_permission(self):
        """Each route depends on `get_current_user` and checks an allowlisted permission.

        The router has no router-level dependency, so a future route added here
        would be unauthenticated by default. This walks every registered endpoint
        rather than trusting that the current ones are the only ones.

        Issue #4207: this required `Permission.PLAN_APPROVE` on *every* route,
        which was right while every route wrote promotion state. `GET
        /flows/{flow_id}/cost` only reads spend, and gating a read of cost on
        approval authority would mean nobody could see what a flow cost without
        also being able to accept plans — granting strictly more than the
        operation needs.

        So the invariant is now per-route rather than uniform, and it stays
        fail-closed by **equality against an allowlist** (the same shape as
        EXPECTED_INTERNAL_ROUTES above): a new route is not covered by a default,
        it breaks this test until someone adds it here and states its permission
        out loud. Anything that touches promotion state must still be
        PLAN_APPROVE — that is asserted separately below.

        Issue #4869: the allowlist is keyed by **(path, method)**, not by path.
        It was path-keyed while every path had exactly one method, and `GET
        /orchestration/flows` (the flows list) ended that: it shares its path with
        the `POST` that creates flow, node and edge rows. Under a path-keyed dict
        the two methods cannot state different permissions, and the failure mode is
        the dangerous direction — whichever entry was written would be asserted
        against BOTH handlers, so the list read and the promotion write would be
        held to one permission and one of them would be wrong. Keying on the method
        too is strictly more precise and keeps the equality check intact: a new
        METHOD on an existing path is now also a review moment, where before it
        would have inherited its sibling's entry silently.
        """
        from src.auth.dependencies import get_current_user
        from src.orchestration.routes import router as orchestration_router

        # (path, method) -> the permission that route must check. ADDING A ROUTE
        # REQUIRES A LINE HERE, and that is the review moment: if the route reads or
        # writes promotion state, the answer is PLAN_APPROVE and nothing weaker.
        expected_permissions = {
            # Maintenance changes the accepted release authority on the same
            # story. Both steps require human PLAN_APPROVE, plus platform-admin
            # and original-owner checks in the endpoint/service.
            ("/orchestration/flows/{flow_id}/maintenance-adoption/preview", "POST"): "Permission.PLAN_APPROVE",
            ("/orchestration/flows/{flow_id}/maintenance-adoption/accept", "POST"): "Permission.PLAN_APPROVE",
            # Issue #4320: the engine's ingress for plan state. It CREATES flow,
            # node and edge rows, so it is promotion activity of the strongest
            # kind — PLAN_APPROVE and nothing weaker.
            ("/orchestration/flows", "POST"): "Permission.PLAN_APPROVE",
            # Observation is read-only; enabling paid supervision requires flow control.
            ("/orchestration/flows/{flow_id}/supervisor", "GET"): "Permission.USAGE_READ",
            ("/orchestration/flows/{flow_id}/supervisor", "PUT"): "Permission.PLAN_APPROVE",
            # Issue #4869: the flows list — the engine's entry point in the UI.
            # Same path as the POST above, deliberately weaker permission, and the
            # two must not be confused for each other. This handler reads
            # `orchestration_flows` plus node and decision AGGREGATES: per-flow
            # counts, a stalled/not-stalled boolean, and wave rollups. It carries
            # USAGE_READ because that is what the operator it exists for holds, and
            # because it surfaces no acceptance record — no `actor_id`, no
            # `actor_role`, no reason text, no plan document. The `orchestration_
            # decisions` read is a COUNT of stalls per flow, not an approval.
            #
            # If a future change surfaces attribution or plan content here, the
            # permission must become PLAN_APPROVE: *who approved what* is the
            # approval record, and reading it under a spend-read permission is the
            # escalation the sibling guard below exists to stop.
            ("/orchestration/flows", "GET"): "Permission.USAGE_READ",
            ("/orchestration/flows/{flow_id}/amendments", "POST"): "Permission.PLAN_APPROVE",
            ("/orchestration/flows/{flow_id}/legacy-migration", "GET"): "Permission.PLAN_APPROVE",
            ("/orchestration/flows/{flow_id}/legacy-migration", "POST"): "Permission.PLAN_APPROVE",
            ("/orchestration/flows/{flow_id}/draft/preview", "POST"): "Permission.PLAN_APPROVE",
            ("/orchestration/flows/{flow_id}/draft/revise", "POST"): "Permission.PLAN_APPROVE",
            ("/orchestration/flows/{flow_id}/draft/product", "POST"): "Permission.PLAN_APPROVE",
            ("/orchestration/flows/{flow_id}/plans", "GET"): "Permission.PLAN_APPROVE",
            # Read-only cost rollup. Reads usage_logs, never promotion state.
            ("/orchestration/flows/{flow_id}/cost", "GET"): "Permission.USAGE_READ",
            # Issue #4212: the graph view's read. Returns the flow's nodes, edges
            # and cost — the graph's *structure and progress*, which is what the
            # sibling `plan_approve` guard below deliberately excludes from its
            # acceptance-record scan.
            #
            # It does consult `orchestration_decisions`, via `_stalled_node_ids`,
            # and that is worth stating out loud because the scan below would not
            # catch it (the read is in a helper, not in the handler body). What it
            # takes from those rows is one derived boolean per node — "was the
            # latest stall-or-halt finding a stall?" — and nothing else: no
            # `actor_id`, no `actor_role`, no `actor_kind`, no reason text, no
            # approval record. That distinction is asserted directly, on the
            # response body rather than on source text, by
            # `test_read_api.py::TestNoApprovalRecordLeak`.
            #
            # If a future change surfaces attribution here, the permission must
            # become PLAN_APPROVE: *who approved what* is the approval record,
            # and reading it under a spend-read permission is the escalation the
            # sibling guard exists to stop.
            ("/orchestration/flows/{flow_id}", "GET"): "Permission.USAGE_READ",
            ("/orchestration/flows/{flow_id}/activity", "GET"): "Permission.USAGE_READ",
            ("/orchestration/flows/{flow_id}/human-decisions", "GET"): "Permission.USAGE_READ",
            ("/orchestration/flows/{flow_id}/nodes/{node_id}/operations-fixture-evidence", "GET"): "Permission.USAGE_READ",
            # Story elapsed time, dispatch counts and state transitions only;
            # no approval identities, reason text or plan content are exposed.
            ("/orchestration/flows/{flow_id}/timeline", "GET"): "Permission.USAGE_READ",
            ("/orchestration/flows/{flow_id}/archive", "POST"): "Permission.PLAN_APPROVE",
            ("/orchestration/flows/{flow_id}/unarchive", "POST"): "Permission.PLAN_APPROVE",
            # Issue #5145: the delivery ledger's read model — per node and cycle,
            # the phase, whether it is moving, the next scheduled check and the
            # typed block naming who must act. USAGE_READ, because this answers
            # "why is delivery waiting" for the operator watching it, and making
            # *progress visibility* require approval authority would push people
            # back to reading logs, which is the problem the ledger exists to fix.
            #
            # It surfaces no acceptance record, and that is enforced rather than
            # asserted: this route deliberately does NOT serve
            # `accepted_plan_version`, even though the ledger row carries it. An
            # earlier draft did, and the sibling guard below caught it — which is
            # the guard working exactly as intended, because "which approved plan
            # authorized this" is the approval record. The response also carries no
            # `actor_id`, `actor_role`, `actor_kind`, reason text or plan document.
            #
            # It likewise does not publish `claim_id`/`claim_generation`: those are
            # the authority binding `execution_store`'s fence tests, and the store
            # withholds them from a refused caller precisely so a refusal cannot
            # disclose what would satisfy it. Serving them to a browser would undo
            # that. Asserted on the response body in
            # `test_execution_read.py::test_the_claim_binding_is_never_published`.
            ("/orchestration/flows/{flow_id}/execution", "GET"): "Permission.USAGE_READ",
            # Pause/resume changes execution authority; visibility alone cannot
            # grant control. The handler also requires a live human session.
            ("/orchestration/flows/{flow_id}/execution", "POST"): "Permission.PLAN_APPROVE",
            ("/orchestration/flows/{flow_id}/recovery", "POST"): "Permission.PLAN_APPROVE",
            # Build completion changes the accepted completion boundary while
            # retaining deployment and human acceptance. Both routes require
            # explicit plan approval and an authenticated human session.
            ("/orchestration/flows/{flow_id}/build-completion/preview", "POST"): "Permission.PLAN_APPROVE",
            ("/orchestration/flows/{flow_id}/build-completion/accept", "POST"): "Permission.PLAN_APPROVE",
            ("/orchestration/flows/{flow_id}/devlake-completion/preview", "POST"): "Permission.PLAN_APPROVE",
            ("/orchestration/flows/{flow_id}/devlake-completion/close", "POST"): "Permission.PLAN_APPROVE",
            # External completion requires plan authority and a live human
            # session, preserving worker failure and recording attributed evidence.
            ("/orchestration/flows/{flow_id}/external-completion/preview", "POST"): "Permission.PLAN_APPROVE",
            ("/orchestration/flows/{flow_id}/external-completion/accept", "POST"): "Permission.PLAN_APPROVE",
            # Partial human observations read accepted scope and append attributed
            # decisions; they retain plan authority without completing release checks.
            ("/orchestration/flows/{flow_id}/l5-observations/prepare", "POST"): "Permission.PLAN_APPROVE",
            ("/orchestration/flows/{flow_id}/l5-observations/{challenge_id}", "GET"): "Permission.PLAN_APPROVE",
            ("/orchestration/flows/{flow_id}/l5-observations/{challenge_id}/observe", "POST"): "Permission.PLAN_APPROVE",
            ("/orchestration/flows/{flow_id}/l5-observations/{challenge_id}/endorse", "POST"): "Permission.PLAN_APPROVE",
            ("/orchestration/flows/{flow_id}/l5-observations/{challenge_id}/effects", "GET"): "Permission.PLAN_APPROVE",
            # Read-only acknowledgment projection; no worker capability,
            # acceptance identity, ownership nonce or raw envelope is exposed.
            ("/orchestration/flows/{flow_id}/run-reports", "GET"): "Permission.USAGE_READ",
            # Budget balances expose only effective limits and accounting totals.
            ("/orchestration/flows/{flow_id}/budget", "GET"): "Permission.USAGE_READ",
            ("/orchestration/flows/{flow_id}/nodes/{node_id}/budget", "GET"): "Permission.USAGE_READ",
            ("/orchestration/flows/{flow_id}/continuation/preview", "POST"): "Permission.PLAN_APPROVE",
            ("/orchestration/flows/{flow_id}/continuation/accept", "POST"): "Permission.PLAN_APPROVE",
            ("/orchestration/flows/{flow_id}/evaluation/preview", "POST"): "Permission.PLAN_APPROVE",
            ("/orchestration/flows/{flow_id}/evaluation/accept", "POST"): "Permission.PLAN_APPROVE",
            # Scoped manual reviews retain approval records, but grant no
            # execution authority and cannot replace node-completion evidence.
            ("/orchestration/flows/{flow_id}/evidence-reviews/preview", "POST"): "Permission.PLAN_APPROVE",
            ("/orchestration/flows/{flow_id}/evidence-reviews/accept", "POST"): "Permission.PLAN_APPROVE",
            ("/orchestration/flows/{flow_id}/evidence-reviews/{decision_id}", "GET"): "Permission.PLAN_APPROVE",
            # Human owner exceptions use the same approval boundary; never internal routes.
            ("/orchestration/flows/{flow_id}/evaluation-waiver/preview", "POST"): "Permission.PLAN_APPROVE",
            ("/orchestration/flows/{flow_id}/evaluation-waiver/accept", "POST"): "Permission.PLAN_APPROVE",
            ("/orchestration/flows/{flow_id}/append/preview", "POST"): "Permission.PLAN_APPROVE",
            ("/orchestration/flows/{flow_id}/append/accept", "POST"): "Permission.PLAN_APPROVE",
            # Dependency edits read the accepted plan and require its human owner.
            ("/orchestration/flows/{flow_id}/wave-dependencies/preview", "POST"): "Permission.PLAN_APPROVE",
            ("/orchestration/flows/{flow_id}/wave-dependencies/accept", "POST"): "Permission.PLAN_APPROVE",
            # Financial supplements retain plan approval and additionally require
            # platform administration, budget update and authenticated humanity.
            ("/orchestration/flows/{flow_id}/budget/preview", "POST"): "Permission.PLAN_APPROVE",
            ("/orchestration/flows/{flow_id}/budget/accept", "POST"): "Permission.PLAN_APPROVE",
            ("/orchestration/flows/{flow_id}/budget/writeoff/preview", "POST"): "Permission.PLAN_APPROVE",
            ("/orchestration/flows/{flow_id}/budget/writeoff/accept", "POST"): "Permission.PLAN_APPROVE",
            # Live worker limits change execution authority and require plan approval.
            ("/orchestration/flows/{flow_id}/concurrency/preview", "POST"): "Permission.PLAN_APPROVE",
            ("/orchestration/flows/{flow_id}/concurrency/accept", "POST"): "Permission.PLAN_APPROVE",
            # Retry supplements require platform-admin human plan approval.
            ("/orchestration/flows/{flow_id}/retry/preview", "POST"): "Permission.PLAN_APPROVE",
            ("/orchestration/flows/{flow_id}/retry/accept", "POST"): "Permission.PLAN_APPROVE",
            ("/orchestration/flows/{flow_id}/window/accept", "POST"): "Permission.PLAN_APPROVE",
            ("/orchestration/flows/{flow_id}/window/preview", "POST"): "Permission.PLAN_APPROVE",
            # Issue #5301: attributed recovery of a *historically unbound* story —
            # a human asserting which pull request delivered work that no run ever
            # registered. PLAN_APPROVE and nothing weaker, for two reasons.
            #
            # It establishes the association that completion is then read from, so
            # under a weaker permission it would be an indirect route to advancing
            # accepted work without approval authority — the escalation this guard
            # exists to stop. And it writes an attribution record (*who* established
            # the binding), which is approval-record material by the same rule the
            # sibling entries above state.
            #
            # A delivering run registering its OWN pull request is deliberately not
            # here: that path carries no permission at all, because its authority is
            # the run credential, which is strictly narrower. See
            # `src/agentauth/pr_binding_routes.py`.
            ("/orchestration/flows/{flow_id}/nodes/{node_id}/pull-request-recovery", "POST"): "Permission.PLAN_APPROVE",
            # Issue #5329: the amendment review loop — propose, preview the graph change,
            # edit, reject, accept. `PLAN_APPROVE` on all seven, including the two GETs,
            # and each is worth stating for its own reason rather than by a blanket rule.
            #
            # `proposals` files an INERT pending draft, which is the one entry here that
            # could plausibly argue for PLAN_DRAFT by analogy with #4528/#4529. It does not
            # get it: those routes exist so an *agent* can publish what it authored, and
            # their justification rests on the author having no say in what happens next.
            # This route is the operator surface — the same human then previews and accepts
            # — so putting it behind approval authority keeps "who may propose against a
            # plan of record" and "who may approve" as one deliberate grant instead of two
            # that drift.
            #
            # `edit` is the load-bearing one. It writes no plan, so a weaker permission
            # looks defensible; it is PLAN_APPROVE because an edit chooses *what a human
            # will be asked to approve*. An agent that could edit a pending draft could
            # rewrite it after a reviewer read it and before they accepted it, which
            # defeats review without ever touching promotion state.
            #
            # `preview` reads live execution state and therefore requires PLAN_APPROVE
            # for ordinary callers. #5329 also permits the assignment-bound author to
            # read only its own proposal under PLAN_DRAFT; route tests pin tenant, flow,
            # request and run filtering for that narrow exception.
            #
            # The two GETs have the same split: PLAN_APPROVE for operator readback, or
            # assignment-bound PLAN_DRAFT readback limited to that author's own rows.
            #
            # `accept` writes the record of what a human approved and is the reason this
            # feature's routes live on THIS router at all: `draft_routes.py`'s allowlist
            # states that no acceptance endpoint may ever be added to the PLAN_DRAFT
            # router, because an agent-reachable accept — even one limited to drafts that
            # agent authored — is the self-approval the EPIC exists to prevent.
            # Read-only frozen fixture metadata additionally requires the
            # original flow-policy owner or authenticated platform operator.
            ("/orchestration/flows/{flow_id}/security-evidence-rosters", "GET"): "Permission.PLAN_APPROVE",
            ("/orchestration/flows/{flow_id}/amendments/requests", "POST"): "Permission.PLAN_APPROVE",
            ("/orchestration/flows/{flow_id}/amendments/proposals", "POST"): "Permission.PLAN_APPROVE",
            ("/orchestration/flows/{flow_id}/amendments/drafts", "GET"): "Permission.PLAN_APPROVE",
            ("/orchestration/flows/{flow_id}/amendments/drafts/{draft_id}", "GET"): "Permission.PLAN_APPROVE",
            ("/orchestration/flows/{flow_id}/amendments/drafts/{draft_id}/preview", "POST"): "Permission.PLAN_APPROVE",
            ("/orchestration/flows/{flow_id}/amendments/drafts/{draft_id}/edit", "POST"): "Permission.PLAN_APPROVE",
            ("/orchestration/flows/{flow_id}/amendments/drafts/{draft_id}/reject", "POST"): "Permission.PLAN_APPROVE",
            ("/orchestration/flows/{flow_id}/amendments/drafts/{draft_id}/accept", "POST"): "Permission.PLAN_APPROVE",
        }

        actual_routes = set()
        unguarded = []
        for route in orchestration_router.routes:
            endpoint = getattr(route, "endpoint", None)
            if endpoint is None:
                continue

            path = getattr(route, "path", "?")
            dependency_calls = {getattr(dep, "call", None) for dep in getattr(getattr(route, "dependant", None), "dependencies", []) or []}
            source = inspect.getsource(endpoint)

            # HEAD/OPTIONS are synthesised by Starlette alongside a GET handler and
            # have no handler of their own, so they are not their own review moment.
            for method in sorted(set(getattr(route, "methods", set()) or set()) - {"HEAD", "OPTIONS"}):
                actual_routes.add((path, method))
                required = expected_permissions.get((path, method))
                if get_current_user not in dependency_calls or required is None or required not in source:
                    unguarded.append((path, method))

        assert actual_routes == set(expected_permissions), (
            f"orchestration route surface changed: {sorted(actual_routes ^ set(expected_permissions))}. "
            "Add the new route to expected_permissions with the permission it enforces."
        )

        assert unguarded == [], (
            f"orchestration routes missing authentication or their required permission check: {unguarded}. "
            "Promotion state must never be reachable without an explicit approval authority."
        )

    def test_routes_that_mutate_or_read_acceptance_records_require_plan_approve(self):
        """The part of the old uniform rule that must never relax.

        `test_every_orchestration_route_requires_authentication_and_permission`
        allows a per-route permission so a pure cost read is not forced to demand
        approval authority. That flexibility must not become a hole, so the two
        cases that genuinely ARE approval authority are pinned here regardless of
        what the allowlist says:

          1. **Any non-GET method.** Writing anything on this router is promotion
             activity.
          2. **Any handler touching the acceptance records** — accepted plans and
             decisions. These are "what was approved"; reading them under a
             weaker permission leaks the approval record.

        Deliberately NOT included: `OrchestrationFlow`/`Node`/`Edge` and
        `OrchestrationRepository`. Those are the graph's *structure*, and the cost
        route reads them purely to resolve `flow_id` within the caller's org
        before querying the ledger — refusing that would force every read on this
        router back to demanding approval authority, which is the very thing this
        change fixes. The scan below is on the acceptance records only.
        """
        from src.orchestration.routes import router as orchestration_router

        # Model/table names alone would be VACUOUS here: handlers reach these
        # records through repository methods and response fields, never by naming
        # the ORM class. Verified by mutation — flipping `list_plans` to
        # USAGE_READ must make this test fail, and with only the class names in
        # this set it did not.
        acceptance_records = frozenset(
            {
                "OrchestrationAcceptedPlan",
                "OrchestrationDecision",
                "orchestration_accepted_plans",
                "orchestration_decisions",
                "list_plan_versions",
                "accepted_by_decision_id",
                "accepted_plan",
                "plan_document",
                "record_decision",
            }
        )

        offenders = []
        for route in orchestration_router.routes:
            endpoint = getattr(route, "endpoint", None)
            if endpoint is None:
                continue

            source = inspect.getsource(endpoint)
            methods = set(getattr(route, "methods", set()) or set())
            mutating = sorted(methods - {"GET", "HEAD", "OPTIONS"})
            touches = sorted(name for name in acceptance_records if name in source)

            if (mutating or touches) and "Permission.PLAN_APPROVE" not in source:
                offenders.append((getattr(route, "path", "?"), mutating, touches))

        assert offenders == [], (
            f"orchestration routes mutate state or read acceptance records without PLAN_APPROVE: {offenders}. "
            "A weaker permission on promotion state is exactly the escalation this guard exists to stop."
        )

    def test_draft_route_surface_is_exactly_the_allowlist(self):
        """Issue #4528: the draft router's surface, checked for equality.

        `routes.py`'s allowlist above cannot cover this router, because the rule it
        enforces (`PLAN_APPROVE` on every non-GET handler) is the rule draft
        registration deliberately does not satisfy. So the draft router gets its
        own equality-checked allowlist, and adding a route to it is the same review
        moment: state the permission out loud, and justify anything weaker than
        approval authority.
        """
        from src.auth.dependencies import get_current_user
        from src.orchestration.draft_routes import router as draft_router

        expected_permissions = {
            # Issue #4528: an authoring agent registering a compiled proposal as an
            # INERT draft. PLAN_DRAFT, not PLAN_APPROVE, and that is the whole
            # point: an agent that could hold PLAN_APPROVE could accept the plan it
            # just wrote, which is the self-approval this EPIC exists to prevent.
            #
            # The weaker permission is safe because inertness is structural, not
            # policy — see src/orchestration/registration.py. Two independent
            # guards: the decision row is PLAN_DRAFTED, which is absent from
            # `genesis.APPROVAL_DECISION_KINDS` so dispatch has nothing to root a
            # chain in; and the whole graph sits behind an acceptance gate created
            # in `awaiting_gate`, whose progress edges are `_HUMAN_ONLY` in
            # state.py. Both are asserted directly in test_registration.py.
            #
            # If a future change on this router makes anything it writes *executable*
            # without a separate human approval, the permission must become
            # PLAN_APPROVE.
            "/orchestration/flows/drafts": "Permission.PLAN_DRAFT",
            # Issue #5331: computing what that registration WOULD produce — the
            # effective graph including server-inserted gates, the revision hash an
            # acceptance binds to, and the authority the plan proposes.
            #
            # It is a POST, so this guard demands a justification for anything below
            # PLAN_APPROVE. The justification is that it writes nothing and reads
            # nothing: the handler takes no `get_db` dependency at all, and its four
            # computations (transform_for_registration, validate_proposal, plan_hash,
            # summarize_policy) are pure functions of the request body. There is no
            # session through which it could create a flow, stamp a policy or
            # supersede a plan.
            #
            # PLAN_DRAFT rather than PLAN_APPROVE because an author must be able to
            # see the effective shape of their own plan, and a preview grants no
            # authority. It reveals nothing a caller could not learn by registering,
            # which they may already do at this same permission.
            #
            # The reason this route exists at all is a safety one worth keeping next
            # to the permission: a policy-bearing document CANNOT be registered as a
            # draft (accept_execution_policy refuses a SERVICE actor), so before this
            # route the only way to see a policy's bounds was the acceptance surface,
            # which compiles and approves in one call. If a future change here takes
            # a session or persists any part of a preview, the permission must be
            # re-argued from scratch — a stored unaccepted policy would be read as
            # authority by load_in_force_policy, whose permit path formats
            # `policy_id or '(unstamped)'` rather than refusing.
            "/orchestration/flows/drafts/preview": "Permission.PLAN_DRAFT",
            # Issue #4529: an authoring agent filing an AMENDMENT to an
            # already-accepted plan as a pending draft. Same permission, and inert in
            # a stronger sense than #4528's: registration writes no node, no edge, no
            # decision, no work claim and no accepted-plan version — one row holding a
            # proposal document, referenced by no graph query at all. There is
            # therefore no filter anywhere whose omission could make it executable,
            # which is asserted by row-counting in test_pending_amendments.py rather
            # than by reading the implementation.
            #
            # It is worth being explicit about why PLAN_DRAFT is still right when the
            # target is a plan of record rather than a new flow. The route cannot
            # promote, and it cannot even *choose* what it proposes against: a
            # required `request_id` must name an authoring assignment the server
            # created from a verified human `replan:`, and the presented
            # `X-Agent-RunId` must equal the `author_run_id` the server wrote on that
            # assignment. So holding PLAN_DRAFT is necessary but NOT sufficient here —
            # the server must also have commissioned this run for this request, and
            # the flow comes from the assignment rather than from the path or the
            # document (#4556). Acceptance is a separate, human-only act
            # (`@agent-engine accept amendment <draft-id>`) that runs `amend_plan`
            # under the accepting human's own context.
            #
            # The line that must not be crossed: **no acceptance endpoint may ever be
            # added to this router.** Acceptance reads and writes the record of what a
            # human approved, so it belongs on `routes.py` behind PLAN_APPROVE, and
            # an agent-reachable accept — even one restricted to "drafts this agent
            # authored" — is the self-approval the EPIC exists to prevent.
            "/orchestration/flows/{flow_id}/amendments/drafts": "Permission.PLAN_DRAFT",
        }

        actual_paths = set()
        unguarded = []
        for route in draft_router.routes:
            endpoint = getattr(route, "endpoint", None)
            if endpoint is None:
                continue

            path = getattr(route, "path", "?")
            actual_paths.add(path)
            dependency_calls = {getattr(dep, "call", None) for dep in getattr(getattr(route, "dependant", None), "dependencies", []) or []}
            source = inspect.getsource(endpoint)

            required = expected_permissions.get(path)
            if get_current_user not in dependency_calls or required is None or required not in source:
                unguarded.append(path)

        assert actual_paths == set(expected_permissions), (
            f"draft router surface changed: {sorted(actual_paths ^ set(expected_permissions))}. "
            "Add the new route to expected_permissions with the permission it enforces."
        )

        assert unguarded == [], f"draft routes missing authentication or their required permission check: {unguarded}."

    def test_draft_router_declares_no_internal_plane_path(self):
        """The mount-path variant of the mistake, for the new router too."""
        from src.orchestration.draft_routes import router as draft_router

        internal_paths = [route.path for route in draft_router.routes if "/internal/" in getattr(route, "path", "")]
        assert internal_paths == [], f"draft router declares internal-plane paths: {internal_paths}"

    def test_intake_route_surface_is_exactly_the_allowlist(self):
        """Issue #5331: the intake router's surface, checked for equality.

        A third equality-checked allowlist, for the same reason the draft router got
        the second: this router's rule is neither "PLAN_APPROVE everywhere" nor
        "PLAN_DRAFT everywhere" — it is split by verb, and a split rule is exactly
        the kind that erodes silently. Adding a route here is a review moment: name
        the permission, and justify anything below approval authority.
        """
        from src.auth.dependencies import get_current_user
        from src.orchestration.intake_routes import router as intake_router

        expected_permissions = {
            # GET — discover the caller's tenant/Product-scoped repositories for
            # an inert planning draft. This neither registers nor accepts a plan.
            "/orchestration/intake/gitlab-repositories": "Permission.PLAN_DRAFT",
            # POST — starting a planning conversation. PLAN_DRAFT, matching draft
            # registration, because refining an intent IS authoring: it produces the
            # document a human is later asked to approve.
            #
            # Below PLAN_APPROVE, so this guard demands the justification. It is that
            # nothing reachable from this router can accept a plan, stamp an
            # execution policy, record a decision or move a gate. The router imports
            # no compile, acceptance or state-transition symbol at all; what it can
            # produce is a queue message and a conversation row, and a conversation's
            # output is inert until a human with PLAN_APPROVE acts on it.
            #
            # If a future change here lets an intake turn register, compile or accept
            # a plan, the permission must be re-argued — an agent-driven conversation
            # that could accept its own output is the self-approval inversion this
            # EPIC exists to prevent.
            "/orchestration/intake/sessions": "Permission.PLAN_DRAFT",
            # POST — a turn in an existing conversation. Same permission, same
            # reasoning. Ownership is additionally resolved from the STORED row
            # before the turn is enqueued (see intake_session.py): a session id
            # appears in logs and shell history, so possession of one is never
            # authority, and the check happens before the send because no later
            # rejection could unsend a caller's words into somebody else's
            # conversation.
            "/orchestration/intake/sessions/{session_id}/turns": "Permission.PLAN_DRAFT",
            # GET — reading a conversation back, which is what `--resume` is built
            # on. USAGE_READ: a transcript and a draft are not an approval record.
            # They carry no actor_id, no decision row and no accepted plan, so
            # reading them is not reading who approved what. Gating this on
            # PLAN_APPROVE would mean nobody could resume their own planning
            # conversation without also being able to accept plans — strictly more
            # authority than the operation needs.
            "/orchestration/intake/sessions/{session_id}": "Permission.USAGE_READ",
            # GET — the caller's own most recent conversation. Same permission, and
            # scoped to the authenticated identity with no user_id parameter: one
            # would turn this into a way to read other people's planning
            # conversations.
            "/orchestration/intake/sessions/latest": "Permission.USAGE_READ",
            # POST — derive a plan DOCUMENT from the conversation's refined draft
            # (#5331 blocker 4). PLAN_DRAFT, matching the two write routes above and
            # draft registration, for the same reason: producing the document a human
            # is later asked to approve is authoring.
            #
            # Below PLAN_APPROVE, so this guard demands the justification. It is
            # stronger here than for the turn routes rather than weaker, because this
            # route's whole output is a document and nothing else:
            #
            # * It writes nothing at all — no flow, no plan version, no decision, no
            #   gate movement. `wrote_nothing` is on the response model with a pinned
            #   default so a client can repeat the claim, and the route takes the
            #   session reader and a db session only to READ the draft and resolve the
            #   caller's own repository connections.
            # * The derived document carries NO execution policy in either field, so
            #   even registering it grants no authority. `execution_is_unbounded` is
            #   likewise pinned.
            # * The router still imports and calls none of `compile_proposal`,
            #   `accept_execution_policy`, `stamp_policy` or `apply_gate_answer`,
            #   which `test_intake_routes.py` now asserts by PARSING the module rather
            #   than scanning its text.
            #
            # A repository name is the one thing here that could become authority, and
            # it is resolved against the authenticated tenant's real GitHub App
            # installations and refused when absent — never accepted from the caller.
            #
            # If a future change lets this route register or accept what it derived,
            # the permission must be re-argued from scratch: a conversation accepting
            # the plan it just wrote is the self-approval inversion this EPIC exists
            # to prevent.
            "/orchestration/intake/sessions/{session_id}/plan": "Permission.PLAN_DRAFT",
        }

        actual_paths = set()
        unguarded = []
        for route in intake_router.routes:
            endpoint = getattr(route, "endpoint", None)
            if endpoint is None:
                continue

            path = getattr(route, "path", "?")
            actual_paths.add(path)
            dependency_calls = {getattr(dep, "call", None) for dep in getattr(getattr(route, "dependant", None), "dependencies", []) or []}
            source = inspect.getsource(endpoint)

            required = expected_permissions.get(path)
            if get_current_user not in dependency_calls or required is None or required not in source:
                unguarded.append(path)

        assert actual_paths == set(expected_permissions), (
            f"intake router surface changed: {sorted(actual_paths ^ set(expected_permissions))}. "
            "Add the new route to expected_permissions with the permission it enforces."
        )

        assert unguarded == [], f"intake routes missing authentication or their required permission check: {unguarded}."

    def test_intake_router_declares_no_internal_plane_path(self):
        """The mount-path variant of the mistake, for the third router too."""
        from src.orchestration.intake_routes import router as intake_router

        internal_paths = [route.path for route in intake_router.routes if "/internal/" in getattr(route, "path", "")]
        assert internal_paths == [], f"intake router declares internal-plane paths: {internal_paths}"

    def test_intake_router_cannot_reach_acceptance_or_compilation(self):
        """The load-bearing one: PLAN_DRAFT on this router must not reach approval.

        Asserted on the module's IMPORTS rather than on prose, because the weaker
        permission is justified entirely by what this router is unable to do. A
        conversation that could compile and accept its own refined plan would turn
        the intake door into the escalation path — the plan's author approving
        itself, which is precisely what the acceptance gate exists to stop.

        Checked by symbol rather than by string search for "PLAN_APPROVE" so that
        adding an acceptance call fails here even if it is written via an alias.
        """
        tree = ast.parse(Path("src/orchestration/intake_routes.py").read_text())

        imported: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom):
                module = node.module or ""
                for alias in node.names:
                    imported.add(f"{module}.{alias.name}")
            elif isinstance(node, ast.Import):
                for alias in node.names:
                    imported.add(alias.name)

        forbidden = sorted(
            name
            for name in imported
            if any(
                marker in name
                for marker in (
                    "orchestration.compile",
                    "orchestration.registration",
                    "orchestration.genesis",
                    "accept_execution_policy",
                    "stamp_policy",
                    "plan_hash",
                    "DecisionKind",
                )
            )
        )
        assert forbidden == [], (
            f"intake_routes.py now imports acceptance/compilation symbols: {forbidden}. "
            "Its PLAN_DRAFT/USAGE_READ permissions are justified by being unable to reach them; "
            "if an intake turn must compile or accept a plan, the permission has to be re-argued first."
        )

    def test_draft_route_never_records_an_approval_kind_decision(self):
        """The load-bearing one: PLAN_DRAFT must not be able to write an approval.

        `PLAN_DRAFT` is weaker than `PLAN_APPROVE` only because the row it writes
        cannot root a dispatch. If the draft path ever recorded a kind inside
        `APPROVAL_DECISION_KINDS`, the weaker permission would become a route to
        arming execution — the escalation, arriving through the door built to be
        harmless.

        Asserted on the DECISION KIND rather than on source text, because that is
        the property dispatch actually reads.
        """
        from src.orchestration.genesis import APPROVAL_DECISION_KINDS
        from src.orchestration.models import DecisionKind

        assert DecisionKind.PLAN_DRAFTED.value not in APPROVAL_DECISION_KINDS, (
            "PLAN_DRAFTED is now an approval kind, so a draft registered by an agent can root an engine "
            "dispatch. Registration would auto-start execution — issue #4528's first bug class."
        )
