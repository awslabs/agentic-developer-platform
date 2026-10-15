"""One-time Crew link minting against an owner-bound private custody listener."""

import asyncio
import ipaddress
import json
import os
import re
import ssl
from datetime import UTC, datetime
from urllib.parse import urlsplit
from uuid import uuid4

import httpx
from fastapi import HTTPException

from src.agentauth.chat_crew_run import current_crew_store
from src.agentauth.envelope import EnvelopeError, sign_envelope
from src.crew.targets import CrewOwner, ResolvedCrewTarget


def custody_client() -> httpx.AsyncClient:
    return httpx.AsyncClient(trust_env=False, timeout=5)


def crew_host_context() -> ssl.SSLContext:
    ca_file = os.environ.get("ADP_CREW_HOST_CA_FILE")
    client_certificate = os.environ.get("ADP_CREW_HOST_CLIENT_CERT_FILE")
    client_key = os.environ.get("ADP_CREW_HOST_CLIENT_KEY_FILE")
    if not all((ca_file, client_certificate, client_key)):
        raise HTTPException(503, detail={"error": "crew_host_trust_unavailable"})
    try:
        context = ssl.create_default_context(cafile=ca_file)
        context.load_cert_chain(certfile=client_certificate, keyfile=client_key)
        return context
    except (OSError, ssl.SSLError):
        raise HTTPException(503, detail={"error": "crew_host_trust_unavailable"}) from None


def crew_host_client() -> httpx.AsyncClient:
    return httpx.AsyncClient(verify=crew_host_context(), trust_env=False, timeout=5)


async def active_crew_run(owner: CrewOwner, target: ResolvedCrewTarget, *, now: int) -> str:
    store = current_crew_store()
    lease = target.lease
    host = lease.target_kind == "ec2-instance"
    if host and not all((target.host_run_id, target.host_instance_ref)):
        raise HTTPException(409, detail={"error": "lease_fenced"}, headers={"Cache-Control": "no-store"})
    marker_key = f"crew-lease#{owner.tenant_id}#{lease.target_ref}#{lease.generation}" if host else f"crew-owner#{owner.tenant_id}#{owner.user_id}"
    marker = await asyncio.to_thread(
        store.table.get_item,
        Key={"event_id": marker_key, "arrived_at": "crew"},
        ConsistentRead=True,
    )
    marker = marker.get("Item") or {}
    run_id = marker.get("run_id")
    row = await asyncio.to_thread(store.read_run, run_id) if isinstance(run_id, str) and run_id else None
    expected_scope = "session" if host else "user"
    expected_ref = target.host_instance_ref if host else lease.target_ref
    if (
        not row
        or (host and (run_id != target.host_run_id or marker.get("status") != "active"))
        or (
            not host
            and (
                marker.get("executor_scope") != "user"
                or marker.get("generation") != lease.generation
                or marker.get("target_kind") != lease.target_kind
                or marker.get("target_ref") != lease.target_ref
                or marker.get("lease_expires_at", 0) <= now
            )
        )
        or row.get("run_id") != run_id
        or row.get("status") != "active"
        or row.get("tenant_id") != owner.tenant_id
        or row.get("user_id") != owner.user_id
        or row.get("root_human_id") != owner.user_id
        or row.get("kind") != "crew"
        or row.get("executor_scope") != expected_scope
        or row.get("lease_generation") != lease.generation
        or row.get("target_kind") != lease.target_kind
        or row.get("target_ref") != expected_ref
        or (host and row.get("session_id") != lease.target_ref)
        or row.get("lease_expires_at", 0) <= now
    ):
        raise HTTPException(409, detail={"error": "lease_fenced"}, headers={"Cache-Control": "no-store"})
    return run_id


async def mint_crew_link(owner: CrewOwner, target: ResolvedCrewTarget, *, now: int) -> str:
    run_id = await active_crew_run(owner, target, now=now)
    request_id = str(uuid4())
    body = json.dumps(
        {"run_id": run_id, "lease_generation": target.lease.generation, "user_id": owner.user_id, "request_id": request_id},
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    try:
        signature = sign_envelope(
            tenant_id=owner.tenant_id,
            principal=owner.user_id,
            target_run_id=run_id,
            target_generation=target.lease.generation,
            action="dashboard.mint",
            command_id=request_id,
            request_body=body,
            authority_kind="human_session",
            audience="adp-crew-dashboard-mint",
        )
    except EnvelopeError:
        raise HTTPException(503, detail={"error": "crew_mint_unavailable"}) from None
    try:
        endpoint = urlsplit(target.endpoint)
        address = ipaddress.ip_address(endpoint.hostname or "")
        port = endpoint.port
    except ValueError:
        raise HTTPException(503, detail={"error": "crew_mint_unavailable"}) from None
    if (
        not isinstance(address, ipaddress.IPv4Address)
        or not any(
            address in network
            for network in (
                ipaddress.IPv4Network("10.0.0.0/8"),
                ipaddress.IPv4Network("172.16.0.0/12"),
                ipaddress.IPv4Network("192.168.0.0/16"),
            )
        )
        or not (
            (target.lease.target_kind == "eks-pod" and endpoint.scheme == "http" and port == 5476)
            or (target.lease.target_kind == "ec2-instance" and endpoint.scheme == "https" and port == 8443)
        )
        or endpoint.username is not None
        or endpoint.path not in ("", "/")
        or endpoint.query
        or endpoint.fragment
    ):
        raise HTTPException(503, detail={"error": "crew_mint_unavailable"})
    host = target.lease.target_kind == "ec2-instance"
    mint_url = f"https://{address}:8443/mint" if host else f"http://{address}:5477/mint"
    try:
        async with crew_host_client() if host else custody_client() as client:
            response = await client.post(
                mint_url,
                content=body,
                headers={"Content-Type": "application/json", "X-Adp-Crew-Signature": signature},
            )
    except httpx.HTTPError:
        raise HTTPException(503, detail={"error": "crew_mint_unavailable"}) from None
    if response.status_code == 409:
        raise HTTPException(409, detail={"error": "lease_fenced"}, headers={"Cache-Control": "no-store"})
    if response.status_code != 200:
        raise HTTPException(503, detail={"error": "crew_mint_unavailable"})
    try:
        payload = response.json()
        token = payload["link_token"]
        expires = datetime.fromisoformat(payload["expires_at"].replace("Z", "+00:00"))
        if (
            type(payload["lease_generation"]) is not int
            or payload["lease_generation"] != target.lease.generation
            or not isinstance(token, str)
            or re.fullmatch(r"[A-Za-z0-9_.-]{16,4096}", token) is None
            or expires.tzinfo is None
            or not datetime.fromtimestamp(now, UTC) < expires <= datetime.fromtimestamp(now + 305, UTC)
        ):
            raise ValueError("invalid custody response")
    except (KeyError, TypeError, ValueError):
        raise HTTPException(503, detail={"error": "crew_mint_unavailable"}) from None
    return token
