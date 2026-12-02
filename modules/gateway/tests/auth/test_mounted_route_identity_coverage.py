"""Mounted-route identity coverage for /internal/* — S10 continuation (#5972).

Builds on the Appendix B route-mount probe from S10-revalidation.md (PR #5890).
Constructs the real FastAPI application, walks every ``/internal/*`` route's
dependency tree, and classifies each route by its authentication mechanism.

The test fails when:
- A new ``/internal/*`` route is added without any authentication dependency
  and is not in the reviewed exceptions list.
- The total count of internal routes drops (removal without deliberate intent).
- The reviewed exceptions list grows without an update to this test.

No cloud credentials or live requests are needed. The app is constructed but
never entered into its lifespan or sent traffic.

Issue #5609 (S10 parent), PR #5890 evidence, issue #5972 continuation.
"""

from __future__ import annotations

import ast
import os
from pathlib import Path
from unittest.mock import patch

import pytest
from fastapi.routing import APIRoute

from src.agentauth.routes import require_agent_transport
from src.crew.checkpoint_routes import helper_identity, restore_identity
from src.internal.auth_deps import verify_internal_or_irsa
from src.internal.persona_model_probe_routes import verify_model_probe_irsa
from src.internal.route_authority_manifest import classify_internal_route
from src.products.runtime_proof_routes import require_runtime_proof_role

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def dependency_calls(dependant) -> set[object]:
    """Walk a FastAPI Dependant tree and return actual dependency callables."""
    names: set[object] = set()
    seen: set[int] = set()
    pending = [dependant]
    while pending:
        item = pending.pop()
        if id(item) in seen:
            continue
        seen.add(id(item))
        names.add(item.call)
        pending.extend(item.dependencies)
    return names


# Guards that are equivalent to verify_internal_or_irsa (reviewed wrappers).
# Adding a new wrapper here requires reviewing that it calls the canonical guard
# on every code path. This is an explicit allowlist, not a wildcard.
REVIEWED_WRAPPERS: frozenset[object] = frozenset(
    {
        require_agent_transport,
        verify_model_probe_irsa,
        require_runtime_proof_role,
    }
)

# Routes that use independent cryptographic proof, body-level authentication,
# or are intentionally public. Each entry is (methods_frozenset, path).
# Extending this list is a deliberate decision that must come with a review
# of the independent mechanism.
#
# Routes are mounted under /internal/v1/ in the real app because the router
# prefix is /internal/v1 and sub-routers add further prefixes.
REVIEWED_EXCEPTIONS: frozenset[tuple[frozenset[str], str]] = frozenset(
    {
        (frozenset({"POST"}), "/internal/v1/collection-jobs/{tenant}/{job_id}/publication-authority"),
        # Sealed-batch publication uses the same tenant/job-bound bearer
        # capability and fresh native authority before accepting upload bytes.
        # Missing, revoked and wrong-kind requests cannot reach the worker;
        # rejection tests live in tests/insights/test_publication_route.py.
        (frozenset({"POST"}), "/internal/v1/stories/publish"),
        (frozenset({"POST"}), "/internal/v1/pipelines/publish"),
        (frozenset({"POST"}), "/internal/v1/deployments/publish"),
        (frozenset({"POST"}), "/internal/v1/jira-snapshots/publish"),
        # Ed25519 audience/expiry/semantic-key proof plus fresh Product, grant,
        # publication and task authority. Returns only a non-cacheable boolean.
        # Mounted crypto rejection tests: test_l5_contribution_callback.py.
        (frozenset({"POST"}), "/internal/v1/l5/contribution-authority"),
        # Metadata-only disabled connector: exact Gateway role and both private
        # edge proofs are verified before reading the body. All data operations
        # are refused; tests/internal/test_tools_disabled.py pins these denials.
        (frozenset({"POST"}), "/internal/v1/tools/disabled/mcp"),
        (frozenset({"POST"}), "/internal/v1/tools/knowledge/mcp"),
        (frozenset({"POST"}), "/internal/v1/tools/github/mcp"),
        (frozenset({"POST"}), "/internal/v1/tools/slack/mcp"),
        (frozenset({"POST"}), "/internal/v1/tools/jira/mcp"),
        # knowledge_assets_internal.py: signed asset/tenant/attempt grant,
        # verified against the stored grant digest and current attempt before writes.
        (frozenset({"POST"}), "/internal/v1/knowledge-assets/status-callback"),
        # #4720: control verifies the signed asset/tenant/attempt grant against
        # persisted lifecycle, attempt and digest before backend access. Refresh
        # verifies RS256 Kubernetes JWT issuer, audience, expiry and exact SA sub.
        # Adversarial checks live in tests/internal/test_ingestion_capabilities.py
        # and test_ingestion_control_postgres.py; the named-verifier guard also
        # checks that the mounted routes retain these verifiers.
        (frozenset({"POST"}), "/internal/v1/knowledge-assets/ingestion-control"),
        (frozenset({"POST"}), "/internal/v1/knowledge-assets/refresh"),
        # --- Agent routes: STS GetCallerIdentity SigV4 proof (/agent/ subrouter) ---
        # work_routes.py: STS SigV4 proof + signed invocation header + role allowlist
        (frozenset({"POST"}), "/internal/v1/agent/work/admit"),
        # repository_context_routes.py: the same producer role allowlist and STS
        # proof, bound to SHA256 of the complete source/tenant/human request.
        # test_repository_context_routes.py rejects shared keys, worker roles
        # and changed identities before any lookup; execution authority is separate.
        (frozenset({"POST"}), "/internal/v1/agent/work/repository-context"),
        (frozenset({"POST"}), "/internal/v1/agent/roots/admit"),
        (frozenset({"POST"}), "/internal/v1/agent/chat/data/admit"),
        (frozenset({"POST"}), "/internal/v1/agent/chat/data/exit"),
        (frozenset({"POST"}), "/internal/v1/agent/chat/data/teardown"),
        (frozenset({"POST"}), "/internal/v1/agent/chat/data/finalize"),
        (frozenset({"POST"}), "/internal/v1/agent/chat/data/complete"),
        (frozenset({"POST"}), "/internal/v1/agent/chat/data/session/commit"),
        (frozenset({"POST"}), "/internal/v1/agent/chat/data/resume"),
        (frozenset({"POST"}), "/internal/v1/agent/chat/data/reserve"),
        (frozenset({"POST"}), "/internal/v1/agent/chat/crew-run"),
        (frozenset({"POST"}), "/internal/v1/agent/chat/crew-run/lease"),
        (frozenset({"POST"}), "/internal/v1/agent/chat/crew-run/activate"),
        (frozenset({"POST"}), "/internal/v1/agent/chat/crew-run/ready"),
        (frozenset({"DELETE"}), "/internal/v1/agent/chat/crew-run/{run_id}"),
        # persona_model_selection.py: STS SigV4 proof via require_agent_transport
        (frozenset({"POST"}), "/internal/v1/agent/persona-model/resolve"),
        # chat_model.py: Kubernetes TokenReview pod identity + live grant + bound dispatch
        (frozenset({"POST"}), "/internal/v1/agent/chat/model-decision"),
        (frozenset({"POST"}), "/internal/v1/agent/crew/checkpoints/{checkpoint_id}/upload-grant"),
        (frozenset({"POST"}), "/internal/v1/agent/crew/checkpoints/{checkpoint_id}/complete"),
        (frozenset({"POST"}), "/internal/v1/agent/crew/checkpoints/{checkpoint_id}/restore-grant"),
        (frozenset({"POST"}), "/internal/v1/agent/crew/checkpoints/{checkpoint_id}/restore-release"),
        # arc_model.py: GitHub OIDC claims -> registered workflow + human owner
        (frozenset({"POST"}), "/internal/v1/agent/arc/model-decision"),
        # cyber_jobs.py: GitHub OIDC claims -> registered workflow + human owner
        (frozenset({"POST"}), "/internal/v1/agent/arc/cyber/jobs"),
        (frozenset({"POST"}), "/internal/v1/agent/arc/cyber/result"),
        # model_policy_keys.py: legacy-chat-preflight uses provenance helper
        (frozenset({"POST"}), "/internal/v1/agent/legacy-chat-preflight"),
        # model_policy_keys.py: intentionally public — publishes only the public
        # half of a signing key; no secret material in the response
        (frozenset({"GET"}), "/internal/v1/agent/model-policy-keys"),
        # --- Task routes: STS SigV4 producer proof (verify_producer in body) ---
        # task_admission_routes.py: require_agent_transport + verify_producer + caller authz
        (frozenset({"POST"}), "/internal/v1/tasks/admit"),
        # task_dispatch_routes.py: require_adapters_enabled (Depends) + verify_producer in body
        (frozenset({"POST"}), "/internal/v1/tasks/dispatch/claim"),
        (frozenset({"POST"}), "/internal/v1/tasks/dispatch/settle"),
        # task_dispatch_routes.py: recovery endpoints, same pattern
        (frozenset({"POST"}), "/internal/v1/tasks/recovery/claim"),
        (frozenset({"POST"}), "/internal/v1/tasks/recovery/settle"),
    }
)


def _classify_route(route: APIRoute) -> str:
    """Classify an internal route by its authentication mechanism."""
    names = dependency_calls(route.dependant)
    if verify_internal_or_irsa in names:
        return "direct"
    if names & REVIEWED_WRAPPERS:
        return "wrapper"
    methods = frozenset(route.methods) if route.methods else frozenset()
    if (methods, route.path) in REVIEWED_EXCEPTIONS:
        return "exception"
    return "unguarded"


# ---------------------------------------------------------------------------
# App construction (cached per module to avoid repeated startup cost)
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module")
def internal_routes():
    """All /internal/* APIRoutes from the real application.

    The app is constructed with placeholder env vars so that import-time
    configuration reads succeed. No lifespan or requests are executed.
    """
    env_patches = {
        "BG_TOKEN_SECRET_KEY": "test-placeholder-key-for-route-probe",
        "BG_INTERNAL_API_KEY": "test-placeholder-key-for-route-probe",
        "AWS_EC2_METADATA_DISABLED": "true",
    }
    with patch.dict(os.environ, env_patches):
        from src.app import create_app

        app = create_app()

    routes = []
    for route in app.routes:
        if not isinstance(route, APIRoute):
            continue
        if route.path.startswith("/internal/"):
            routes.append(route)
    return routes


# ---------------------------------------------------------------------------
# Coverage tests
# ---------------------------------------------------------------------------


class TestMountedRouteInventory:
    """The inventory reproduces and pins the route count from the S10 probe."""

    def test_internal_route_count_at_least_78(self, internal_routes):
        """The S10 revalidation counted 78 /internal/* routes. New routes may be
        added but the count must not drop — that would indicate removed coverage."""
        assert len(internal_routes) >= 78, (
            f"Expected at least 78 /internal/* routes (S10 baseline), found {len(internal_routes)}. "
            f"If routes were intentionally removed, update this bound."
        )

    def test_every_internal_route_has_reviewed_authentication_classification(self, internal_routes):
        """Every /internal/* route must have a reviewed authentication classification.

        Routes are classified as: direct (verify_internal_or_irsa), wrapper
        (reviewed wrapper that calls it), exception (independent crypto proof
        or intentionally public), or unguarded (a finding).
        """
        unguarded = []
        for route in internal_routes:
            if _classify_route(route) == "unguarded":
                methods = ",".join(sorted(route.methods)) if route.methods else "?"
                unguarded.append(f"{methods} {route.path}")

        assert unguarded == [], (
            "Found /internal/* routes with no authentication dependency:\n"
            + "\n".join(f"  {u}" for u in unguarded)
            + "\nEach route must either depend on verify_internal_or_irsa, use a "
            "reviewed wrapper, or be added to REVIEWED_EXCEPTIONS with a review "
            "of its independent authentication mechanism."
        )

    def test_classification_counts_are_plausible(self, internal_routes):
        """Guard against a broken classifier that vacuously passes.

        If the classifier marks everything as 'exception' or if no routes are
        found at all, the authentication test passes trivially. This pins the
        expected shape: most routes should be direct or wrapper, and the
        exception count should match the pinned number.
        """
        from collections import Counter

        counts = Counter(_classify_route(r) for r in internal_routes)
        # At least some routes must be directly guarded
        assert counts["direct"] >= 30, f"Expected >= 30 direct, found {counts['direct']}"
        assert counts["wrapper"] >= 25, f"Expected >= 25 wrapper, found {counts['wrapper']}"
        assert counts["unguarded"] == 0


class TestReviewedExceptionsAreStable:
    """The exceptions list must not grow silently."""

    def test_exception_count_is_pinned(self):
        """S10 counted 9 exceptions (Appendix B §2). This continuation added 5
        task-api routes with independent STS SigV4 producer-proof authentication,
        and the asset/attempt-scoped signed ingestion callback brought the total to 15.
        Chat data admission adds body-bound STS producer proof, restricted by the
        registered chat producer, tenant and persona. Sandbox exit separately checks
        a body-bound STS supervisor proof, registered tenant/persona, and current
        run/attempt/pod binding before observing exit. Teardown uses the same
        supervisor proof and requires durable exit evidence before confirming
        removal. Finalization uses that same proof and records terminal state
        only after removal. Completion repeats that proof and removal check before
        atomically releasing the owner-bound processing lock. Recovery uses the same
        body-bound supervisor proof and registered tenant/persona before returning
        the original launch binding without model authority. Creation reservation
        verifies a body-bound STS supervisor proof, the registered tenant/persona
        and owner session, and live root authority before atomically reserving the
        approved image and original pod name. Persistent turn completion uses
        the same body-bound STS supervisor proof and registered tenant/persona
        checks, verifies the original run/attempt/pod binding, and requires a
        sealed result and owner delivery without removing the live pod. Crew-run
        creation verifies body-bound STS supervisor proof and the registered
        tenant against the active persistent session's human owner. Revocation
        and activation use the same supervisor proof; activation additionally
        requires a reserved creation, a verified pod, ready inventory, and the
        current owner lease before its conditional transaction. Revocation
        binds the supervisor proof to the requested run ID, checks its tenant,
        and conditionally revokes only the matching lease marker. Lease publication
        and readiness also verify the body-bound STS supervisor proof and registered
        tenant/persona before checking the persistent human owner, pod and inventory
        generation. These two routes bring the total to 32. The four checkpoint
        helper routes remain reviewed: upload-grant and complete require
        helper_identity, while restore-grant and restore-release require the
        separate restore_identity. Both verify bearer credentials via Kubernetes
        TokenReview, bind the audience and service account to a live admitted pod,
        and check its approved image and owner mount. The checkpoint store then
        binds the checkpoint digest and owner to the current executor generation.
        Negative authentication cases live in test_chat_sandbox_exit.py,
        test_chat_teardown.py, test_chat_turn_finalization.py, test_chat_turn_completion.py,
        test_chat_supervisor_resume.py, test_chat_sandbox_creation.py and
        test_chat_persistent_completion.py. Crew-run creation and revocation
        rejection cases live in test_chat_data_routes.py.
        Checkpoint rejection cases live in tests/crew/test_checkpoint_identity.py
        and tests/crew/test_checkpoint_routes.py; the test below pins each mounted
        checkpoint route to its reviewed identity dependency.
        Slack MCP verifies private edge provenance and the registered gateway
        role before reading the request body. Tool calls additionally verify
        the signed facade assertion and current owned Slack connection.
        Jira uses the same private edge/role verifier before body reads, then
        verifies the signed facade assertion, current ADP consent, independently
        observed Atlassian account and protected site before reading an issue.
        Mounted rejection tests cover missing and forged transport proof.
        Disabled connector metadata uses the same exact Gateway role and both
        private edge proofs before reading the body, with no callable tools.
        Pipeline publication authority compares a bearer capability's SHA-256
        to the tenant/job-bound stored digest in constant time, then rechecks job
        expiry, export leases, grants, delegation and source ownership. Mounted
        token and revocation rejection tests live in test_collection_jobs.py.
        The story and pipeline sealed-batch proxies use that same verifier
        before accepting bytes, and the worker rechecks authority on admission.
        These two routes bring the reviewed exception count to 44. Jira snapshot
        and deployment publication use the same scoped verifier and each add a reviewed route.
        Updating this count requires reviewing the
        new route's authentication mechanism."""
        assert len(REVIEWED_EXCEPTIONS) == 46, (
            f"REVIEWED_EXCEPTIONS has {len(REVIEWED_EXCEPTIONS)} entries, expected 46. If a new exception was reviewed and added, update this count."
        )

    @pytest.mark.parametrize("kind", ["stories", "pipelines", "deployments", "jira-snapshots"])
    def test_publication_exception_keeps_reviewed_native_authority_verifier(self, internal_routes, kind):
        routes = [route for route in internal_routes if route.path == f"/internal/v1/{kind}/publish" and route.methods == {"POST"}]
        assert len(routes) == 1
        assert _classify_route(routes[0]) == "exception"
        assert classify_internal_route(routes[0]).verifier == "verify_publication_authority"

    def test_disabled_metadata_keeps_reviewed_private_transport_verifier(self, internal_routes):
        routes = [route for route in internal_routes if route.path == "/internal/v1/tools/disabled/mcp" and route.methods == {"POST"}]
        assert len(routes) == 1
        assert _classify_route(routes[0]) == "exception"
        assert classify_internal_route(routes[0]).verifier == "require_private_transport"

    @pytest.mark.parametrize("namespace", ["slack", "jira"])
    def test_oauth_exception_keeps_reviewed_transport_verifier(self, internal_routes, namespace):
        routes = [route for route in internal_routes if route.path == f"/internal/v1/tools/{namespace}/mcp" and route.methods == {"POST"}]
        assert len(routes) == 1
        assert _classify_route(routes[0]) == "exception"
        assert classify_internal_route(routes[0]).verifier == "require_transport"

    @pytest.mark.parametrize(
        ("operation", "identity_guard"),
        [
            ("upload-grant", helper_identity),
            ("complete", helper_identity),
            ("restore-grant", restore_identity),
            ("restore-release", restore_identity),
        ],
    )
    def test_checkpoint_exception_keeps_reviewed_workload_identity_guard(self, internal_routes, operation, identity_guard):
        path = "/internal/v1/agent/crew/checkpoints/{checkpoint_id}/" + operation
        routes = [route for route in internal_routes if route.path == path and route.methods == {"POST"}]
        assert len(routes) == 1
        assert identity_guard in dependency_calls(routes[0].dependant)
        assert _classify_route(routes[0]) == "exception"

    def test_every_exception_exists_in_the_app(self, internal_routes):
        """Every reviewed exception must correspond to a real mounted route.

        A stale exception entry hides drift — it makes the list look complete
        when a route has actually been removed or renamed.
        """
        mounted = {(frozenset(r.methods) if r.methods else frozenset(), r.path) for r in internal_routes}
        stale = REVIEWED_EXCEPTIONS - mounted
        assert stale == set(), "REVIEWED_EXCEPTIONS contains entries not mounted in the app:\n" + "\n".join(
            f"  {','.join(sorted(m))} {p}" for m, p in sorted(stale)
        )


# ---------------------------------------------------------------------------
# R4 residual: no non-constant-time secret comparison in source
# ---------------------------------------------------------------------------


class TestNoNonConstantTimeSecretComparison:
    """R4 from S10 revalidation: the unused duplicate _verify_internal_key that
    used != for secret comparison has been removed (#5972). This test ensures
    no such comparison is reintroduced anywhere in the gateway source.

    The check is AST-based, not regex, so it detects ``x != expected`` and
    ``x == expected`` regardless of formatting. The variable-name heuristic
    targets the specific secret names rather than flagging every != in the codebase.
    """

    @staticmethod
    def _gateway_python_files() -> list[Path]:
        """All .py files under modules/gateway/src/."""
        src = Path(__file__).resolve().parents[2] / "src"
        return sorted(src.rglob("*.py"))

    def test_no_plain_operator_comparison_of_internal_api_key(self):
        """No != or == comparison of internal_api_key / x_internal_api_key in source.

        The canonical comparison is hmac.compare_digest in auth_deps.py.
        Any plain operator comparison is a timing oracle reintroduction (R4).
        """
        suspicious: list[str] = []
        secret_names = {"internal_api_key", "x_internal_api_key"}

        for pyfile in self._gateway_python_files():
            try:
                tree = ast.parse(pyfile.read_text(), filename=str(pyfile))
            except SyntaxError:
                continue

            for node in ast.walk(tree):
                if not isinstance(node, ast.Compare):
                    continue
                # Check if any comparator or the left side names a secret variable
                all_operands = [node.left, *node.comparators]
                names_in_compare = set()
                for operand in all_operands:
                    if isinstance(operand, ast.Name):
                        names_in_compare.add(operand.id)
                    elif isinstance(operand, ast.Attribute):
                        names_in_compare.add(operand.attr)

                if not (names_in_compare & secret_names):
                    continue

                # Only flag != and == (not `is`, `in`, etc.)
                for op in node.ops:
                    if isinstance(op, ast.NotEq | ast.Eq):
                        rel = pyfile.relative_to(pyfile.parents[2])
                        suspicious.append(f"{rel}:{node.lineno}")

        assert suspicious == [], (
            "Found non-constant-time comparison of internal API key secret:\n"
            + "\n".join(f"  {s}" for s in suspicious)
            + "\nUse hmac.compare_digest (see src/internal/auth_deps.py) instead."
        )

    def test_removed_duplicate_in_routes_py(self):
        """The unused _verify_internal_key in src/internal/routes.py is gone.

        It was the R4 residual from S10 revalidation: an unused function using !=
        for secret comparison. No mounted route called it, but its presence was
        a future reuse hazard.
        """
        routes_py = Path(__file__).resolve().parents[2] / "src" / "internal" / "routes.py"
        source = routes_py.read_text()
        assert "_verify_internal_key" not in source, (
            "src/internal/routes.py still contains _verify_internal_key. This unused duplicate was removed by #5972 (S10 R4 residual)."
        )
