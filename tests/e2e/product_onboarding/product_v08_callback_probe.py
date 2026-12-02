"""Bounded callback probe sent on stdin to a verified Gateway pod by Actions.

The existing producer mints an operation-scoped token inside the pod. Tokens and
signing material never leave that process. All writes use the real HTTP route;
database access only checks ownership and fingerprints saved state.
"""

import asyncio
from copy import deepcopy
from datetime import UTC, datetime
import hashlib
import json
import re
import sys
import time
from urllib.error import HTTPError
from urllib.request import Request, build_opener, HTTPRedirectHandler, ProxyHandler
from uuid import uuid4


def fingerprint(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, default=str).encode()).hexdigest()


class ControlFailure(AssertionError):
    def __init__(self, name, status, code):
        super().__init__("Callback control did not reject as expected: " + name)
        self.observation = {"control": name, "status": status,
                            "code": code if isinstance(code, str) and re.fullmatch(r"[a-z_]{1,64}", code) else None}


def check_owned(intent, product, project, binding, session, operation):
    keys = ("tenant_id", "product_id", "project_id", "session_id", "actor_id", "operation_id", "run_id", "plan", "native_id")
    if (set(intent) != set(keys)
            or not re.fullmatch(r"product-[1-9][0-9]*-[1-9][0-9]*", intent["run_id"])
            or any(item is None for item in (product, project, binding, session, operation))
            or product.name != "eval-product-" + intent["run_id"] + "-repository_recovery"
            or product.id != intent["product_id"] or project.id != intent["project_id"]
            or product.owner_user_id != intent["actor_id"] or product.created_by != intent["actor_id"]
            or project.owner_user_id != intent["actor_id"]
            or product.archived_at is not None or project.archived_at is not None
            or binding.product_id != product.id or binding.project_id != project.id or binding.valid_to is not None
            or any(item.tenant_id != intent["tenant_id"] for item in (product, project, binding, session, operation))
            or any(getattr(operation, key) != intent[key] for key in ("product_id", "project_id", "session_id", "actor_id"))
            or operation.id != intent["operation_id"] or operation.operation != "startHandoff"
            or operation.state != "succeeded" or operation.callback_sequence != 0
            or operation.request.get("request", {}).get("target") != "repository_create"
            or operation.request.get("request", {}).get("repository_plan") != {**intent["plan"], "confirmed": True}
            or operation.request.get("resume_operation_id") is not None
            or operation.receipt.get("native_id") != intent["native_id"]
            or operation.receipt.get("applied_plan") != {**intent["plan"], "confirmed": True}
            or session.id != intent["session_id"] or session.state != "open"
            or session.actor_user_id != intent["actor_id"] or session.product_id != product.id or session.project_id != project.id):
        raise ValueError("Callback probe requires its own completed repository confirmation")
    deadline = operation.expires_at.replace(tzinfo=UTC) if operation.expires_at.tzinfo is None else operation.expires_at
    if deadline.timestamp() < time.time() + 180:
        raise ValueError("Callback operation is too close to expiry for the token control")


async def read_owned(intent):
    from sqlalchemy import select
    from src.products.models import Product, Project, ProductProjectBinding, ProductOnboardingSession, ProductOperation, ProductChange, ProductSourceBinding
    from src.shared.database import get_session_factory

    async with get_session_factory()() as db:
        product = await db.get(Product, (intent["tenant_id"], intent["product_id"]))
        project = await db.get(Project, (intent["tenant_id"], intent["project_id"]))
        session = await db.get(ProductOnboardingSession, (intent["tenant_id"], intent["session_id"]))
        operation = await db.get(ProductOperation, (intent["tenant_id"], intent["operation_id"]))
        bindings = (await db.scalars(select(ProductProjectBinding).where(
            ProductProjectBinding.tenant_id == intent["tenant_id"],
            ProductProjectBinding.project_id == intent["project_id"], ProductProjectBinding.valid_to.is_(None)
        ).limit(2))).all()
        check_owned(intent, product, project, bindings[0] if len(bindings) == 1 else None, session, operation)
        # Include the entire Product's history, sessions and operations, not only
        # the receipt under test. Do not hold a transaction across HTTP requests.
        snapshot = {}
        for model, column, value in (
            (Product, Product.id, product.id), (Project, Project.id, project.id),
            (ProductProjectBinding, ProductProjectBinding.product_id, product.id),
            (ProductOnboardingSession, ProductOnboardingSession.product_id, product.id),
            (ProductOperation, ProductOperation.product_id, product.id),
            (ProductChange, ProductChange.product_id, product.id),
            (ProductSourceBinding, ProductSourceBinding.project_id, project.id),
        ):
            rows = (await db.scalars(select(model).where(model.tenant_id == intent["tenant_id"], column == value).limit(1001))).all()
            if len(rows) > 1000:
                raise ValueError("Callback state snapshot exceeded its bound")
            snapshot[model.__tablename__] = sorted(
                ({c.name: getattr(row, c.name) for c in model.__table__.columns} for row in rows),
                key=lambda row: str(row["id"]),
            )
        return operation, fingerprint(snapshot)


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *_args, **_kwargs):
        return None


def post(operation_id, token, body):
    # The producer credential remains on loopback; environment proxies and
    # redirects cannot forward it to another origin.
    opener = build_opener(ProxyHandler({}), NoRedirect())
    request = Request("http://127.0.0.1:8080/v1/product-callbacks/" + operation_id,
                      data=json.dumps(body).encode(), method="POST",
                      headers={"Authorization": "Bearer " + token, "Content-Type": "application/json"})
    try:
        response = opener.open(request, timeout=15)
    except HTTPError as error:
        response = error
    with response:
        raw = response.read(8193)
        if len(raw) > 8192:
            raise ValueError("Callback response exceeded its bound")
        value = json.loads(raw)
        return response.code, value.get("detail", {}).get("code")


def exercise(operation, *, mint, lifetime, send=post, sleep=time.sleep):
    body = {"sequence": 1, "binding_generation": operation.request["generation"], "receipt": {
        "tenant_id": operation.tenant_id, "product_id": operation.product_id,
        "project_id": operation.project_id, "profile_revision": operation.expected_revision,
        "provider_operation_id": operation.receipt["native_id"], "status": "succeeded"}}
    observations = []
    token = mint(operation)

    def check(name, payload, credential, expected):
        observed = send(operation.id, credential, payload)
        observations.append({"case": name, "status": observed[0], "code": observed[1]})
        if observed != expected:
            raise ControlFailure(name, observed[0], observed[1])

    check("late_callback", body, token, (409, "operation_resolved"))
    check("duplicate_callback", body, token, (409, "operation_resolved"))
    wrong = deepcopy(body)
    wrong["receipt"]["project_id"] = str(uuid4())
    check("wrong_scope", wrong, token, (409, "callback_scope_mismatch"))
    # Wait out the real deployed token lifetime. Do not rewrite JWT claims,
    # patch clocks, or treat malformed/unsigned input as a stale callback.
    if type(lifetime) is not int or not 1 <= lifetime <= 60:
        raise ValueError("Unexpected callback producer lifetime")
    sleep(lifetime + 2)
    check("expired_token", body, token, (403, "callback_audience_denied"))
    check("fresh_token_control", body, mint(operation), (409, "operation_resolved"))
    return observations


async def verify(intent):
    from src.product_onboarding.callback_auth import mint_callback_token, TOKEN_LIFETIME_SECONDS

    before_operation, before = await read_owned(intent)
    observations = exercise(before_operation, mint=mint_callback_token, lifetime=TOKEN_LIFETIME_SECONDS)
    _, after = await read_owned(intent)
    if before != after:
        raise AssertionError("Rejected callbacks changed saved Product state")
    print(json.dumps({"operation_id": before_operation.id, "checked_at": datetime.now(UTC).isoformat(),
                      "semantics": "terminal_repository_rejection", "observations": observations,
                      "before_sha256": before, "after_sha256": after, "state_unchanged": True}))


if __name__ == "__main__":
    try:
        asyncio.run(verify(json.loads(sys.stdin.read(65537))))
    except ControlFailure as error:
        print(json.dumps({"error": "callback_control_failed", **error.observation}))
        raise SystemExit(1) from None
    except Exception as error:
        # A traceback may include a request object or database parameters. The
        # caller records only a bounded failure type, never credential values.
        print(json.dumps({"error": type(error).__name__}))
        raise SystemExit(1) from None
