"""Original-allocation Node operations through the installed credential issuer.

This is an internal adapter for the existing issue execution, not a Kubernetes
proxy. The Product session and the namespace member token never enter it.
"""

import asyncio
from datetime import UTC, datetime
import ipaddress
import json
import re
from threading import Event, Lock
from urllib.parse import quote

import httpx
from harness_jobs.identity import OperationRefused
from harness_jobs.recovery_grant import RecoveryGrant
from superplane_executor.plan import Plan
from superplane_executor.serving_csr import approval, validate_node


def require(value):
    if not value:
        raise OperationRefused("original management Node authority unavailable")


def eligible(target):
    return (
        target.get("membership_credential") is not None
        and target.get("platform_eligible") is True
    )


class _RequestTransport:
    """One installed client for one execution request; every wire call is checked."""

    def __init__(self, binding, deadline):
        self.binding, self.deadline = binding, deadline
        self.lock, self.closed = Lock(), Event()
        self.active = None
        self.manager = self.issuer = None

    def verify_setup(self):
        require(
            not self.closed.is_set()
            and self.active is not None
            and not self.active.is_set()
            and datetime.now(UTC) < self.deadline
        )

    def client(self, config, authority, workspace):
        self.verify_setup()
        if self.manager is None:
            from app.services.management_registration import management_clients

            manager = management_clients(
                config, authority, workspace, self.verify_setup
            )
            issuer, _ = manager.__enter__()
            self.manager, self.issuer = manager, issuer
        self.issuer._verify_transport()
        return self.issuer

    def close(self):
        self.closed.set()
        # Cancellation can leave to_thread running. Let its bounded wire call
        # finish before closing the client; its next setup/wire check refuses.
        with self.lock:
            if self.manager is not None:
                self.manager.__exit__(None, None, None)
                self.manager = None


async def close(context):
    transport = getattr(context, "_management_node_transport", None)
    if transport is not None:
        await asyncio.to_thread(transport.close)


async def request(context, method, path, *, body=None, content_type=None):
    """Private fixed-resource transport; callers validate original allocation IDs."""
    from app.services.management_registration import (
        configuration,
        installed,
    )

    # The execution was admitted before this adapter is reached. Recheck full
    # current authority once, after SDK setup and immediately before the wire
    # call below; repeating it before setup and after every reply adds no new
    # effect boundary. Subsequent mutations and native settlement verify again.
    target = context.target
    require(eligible(target))
    config, entry = configuration(None)
    require(entry["cluster_id"] == target["cluster_id"])
    _, authority = await installed(
        context.db, context.intent.org_id, target["cluster_id"]
    )
    require(authority.document["target"]["endpoint"] == target["endpoint"])
    allowed = (
        (
            method in {"GET", "PATCH", "DELETE"}
            and re.fullmatch(r"/api/v1/nodes/mi-[a-f0-9]{17}", path)
        )
        or (
            method == "GET"
            and re.fullmatch(r"/apis/cilium.io/v2/ciliumnodes/mi-[a-f0-9]{17}", path)
        )
        or (
            method == "GET"
            and path
            == "/apis/certificates.k8s.io/v1/certificatesigningrequests?limit=129"
        )
        or (
            method == "GET"
            and re.fullmatch(
                r"/apis/certificates.k8s.io/v1/certificatesigningrequests/[a-z0-9][a-z0-9.-]{0,252}",
                path,
            )
        )
        or (
            method == "PUT"
            and re.fullmatch(
                r"/apis/certificates.k8s.io/v1/certificatesigningrequests/[a-z0-9][a-z0-9.-]{0,252}/approval",
                path,
            )
        )
    )
    require(allowed)
    loop = asyncio.get_running_loop()
    if isinstance(context.operation.grant, RecoveryGrant):
        # Recovery observes the original allocation under its current claim.
        # The expired execution deadline cannot authorize mutations or block
        # these reads; verify_request still checks the actual recovery grant.
        require(method == "GET")
        deadline = context.operation.grant.lease.expires_at
    else:
        deadline = min(
            context.operation.grant.lease.expires_at,
            Plan.operation_deadline(context.operation),
        )
    stopped = Event()
    binding = json.dumps(
        [config, authority.document, str(context.intent.workspace_id)], sort_keys=True
    )
    transport = getattr(context, "_management_node_transport", None)
    if transport is None:
        transport = _RequestTransport(binding, deadline)
        context._management_node_transport = transport
    require(transport.binding == binding)

    def verify_setup():
        # Transport construction performs only issuer/entry/cluster and policy
        # reads. Preserve their checks without repeating full native admission
        # for every setup callback. Never extend this request's original expiry.
        require(not stopped.is_set() and datetime.now(UTC) < deadline)

    def verify_request():
        verify_setup()
        check = asyncio.run_coroutine_threadsafe(
            context.verify(require_active=method != "GET"), loop
        )
        try:
            check.result(
                timeout=min(30, (deadline - datetime.now(UTC)).total_seconds())
            )
        except BaseException:
            check.cancel()
            raise
        verify_setup()

    def execute():
        from kubernetes.client.exceptions import ApiException

        with transport.lock:
            transport.active = stopped
            issuer = transport.client(
                config, authority, str(context.intent.workspace_id)
            )
            api = issuer.client.client
            wire = api.rest_client.request

            def authorized_request(*args, **kwargs):
                # This client belongs only to this request. SDK authentication
                # refresh/serialization has finished before this wire boundary.
                verify_request()
                issuer._verify_transport()
                verify_setup()
                kwargs["_request_timeout"] = min(
                    15, (deadline - datetime.now(UTC)).total_seconds()
                )
                return wire(*args, **kwargs)

            api.rest_client.request = authorized_request
            api_path, _, query = path.partition("?")
            try:
                parameters = dict(
                    query_params=[("limit", "129")] if query else [],
                    header_params={
                        "Content-Type": content_type or "application/json",
                        "Accept": "application/json",
                    },
                    body=body,
                    auth_settings=["BearerToken"],
                )
                if hasattr(api, "param_serialize"):
                    # Kubernetes 37 separates serialization, HTTP and decoding.
                    serialized = api.param_serialize(method, api_path, **parameters)
                    response = api.call_api(*serialized, _request_timeout=15)
                    response.read()
                    decoded = api.response_deserialize(
                        response, response_types_map={"2XX": "object"}
                    )
                    data, status = decoded.data, decoded.status_code
                else:
                    # Retained installations still use the supported 31 client.
                    data, status, _ = api.call_api(
                        api_path,
                        method,
                        **parameters,
                        response_type="object",
                        _return_http_data_only=False,
                        _request_timeout=15,
                    )
                return httpx.Response(status, json=data)
            except ApiException as exc:
                if exc.status == 404:
                    return httpx.Response(404)
                raise OperationRefused("management Node request refused") from None
            finally:
                api.rest_client.request = wire

    try:
        response = await asyncio.to_thread(execute)
        verify_setup()
    finally:
        # to_thread keeps running after coroutine cancellation. Its next setup
        # or pre-wire check must refuse before this request's clients are closed.
        stopped.set()
    require(len(response.content) <= 4 * 2**20)
    return response


async def owned_read(provider, name):
    """Names come from the original operation's saved SSM activation, not labels."""
    require(re.fullmatch(r"mi-[a-f0-9]{17}", name))
    for index in range(provider.plan.data["node_count"]):
        if str(index) not in provider.meta.get("activations", {}):
            continue
        managed = await provider.managed(index)
        saved = provider.meta.get("nodes", {}).get(str(index))
        if (managed and managed["InstanceId"] == name) or (
            saved and saved["name"] == name
        ):
            response = await request(provider.context, "GET", "/api/v1/nodes/" + name)
            if response.status_code == 200:
                node = response.json()
                from superplane_executor.node_inventory import hybrid_provider_id

                require(node.get("metadata", {}).get("name") == name)
                require(
                    node.get("spec", {}).get("providerID")
                    == hybrid_provider_id(provider.plan.data["cluster_arn"], name)
                )
                if saved:
                    require(node["metadata"].get("uid") == saved["uid"])
            return response
        # Failed joins can retain a cleanup name without ever observing a Node
        # UID. After SSM removal that original name permits only a fresh absence
        # check, never adoption of a live/replaced Node or a mutation.
        if (
            managed is None
            and not saved
            and provider.meta["activations"][str(index)].get("state") == "cleaned"
            and provider.meta.get("steps", {})
            .get("cleanup-node-" + str(index), {})
            .get("cleaned")
            is True
            and provider.meta.get("cleanup_node_names", {}).get(str(index)) == name
        ):
            response = await request(provider.context, "GET", "/api/v1/nodes/" + name)
            require(response.status_code == 404)
            return response
    raise OperationRefused("Node is outside the original allocation")


def evidence(receipt):
    return {
        "node_name": receipt["name"],
        "node_uid": receipt["uid"],
        "provider_id": receipt["provider_id"],
        "advertised_ip": receipt["gateway_vpc_ip"],
        "managed_instance_id": receipt["managed_instance_id"],
    }


async def prepare(provider, index):
    # One node and one mutation per execution poll. Kubernetes retains labels
    # and approvals, so the next poll resumes from live state without a new job.
    if getattr(provider, "_node_preparation_attempted", False):
        return False
    if hasattr(provider, "_node_preparation_attempted"):
        provider._node_preparation_attempted = True
    observed = await provider.observe_node(index, include_document=True)
    if observed is None:
        return False
    receipt, node = observed
    original = evidence(receipt)
    validate_node(node, original)
    labels = node["metadata"].get("labels", {})
    wanted = {
        "superplane.ai/capacity": provider.plan.cluster_name,
        "superplane.ai/workspace": str(provider.context.intent.workspace_id),
    }
    require(all(labels.get(k) in (None, v) for k, v in wanted.items()))
    if any(labels.get(k) != v for k, v in wanted.items()):
        patch = [
            {"op": "test", "path": "/metadata/uid", "value": receipt["uid"]},
            {"op": "test", "path": "/spec/providerID", "value": receipt["provider_id"]},
            {
                "op": "test",
                "path": "/metadata/resourceVersion",
                "value": node["metadata"]["resourceVersion"],
            },
            {"op": "add", "path": "/metadata/labels", "value": {**labels, **wanted}},
        ]
        response = await request(
            provider.context,
            "PATCH",
            "/api/v1/nodes/" + receipt["name"],
            body=patch,
            content_type="application/json-patch+json",
        )
        require(response.status_code == 200)
        node = response.json()
        validate_node(node, original)
        require(
            all(
                node["metadata"].get("labels", {}).get(k) == v
                for k, v in wanted.items()
            )
        )
        if hasattr(provider, "_node_documents"):
            provider._node_documents[receipt["name"]] = node
        return False
    response = await request(
        provider.context,
        "GET",
        "/apis/certificates.k8s.io/v1/certificatesigningrequests?limit=129",
    )
    require(response.status_code == 200)
    listing = response.json()
    require(
        isinstance(listing.get("items"), list)
        and len(listing["items"]) <= 128
        and not listing.get("metadata", {}).get("continue")
    )
    for csr in listing["items"]:
        if (
            csr.get("spec", {}).get("username") != "system:node:" + receipt["name"]
            or csr.get("status", {}).get("conditions")
            or csr.get("status", {}).get("certificate")
        ):
            continue
        # Typed LIST items omit apiVersion/kind. Read the exact selected CSR,
        # as the original issue-agent helper does, before validating its type,
        # requester and certificate contents. Retain the listed incarnation.
        name = csr.get("metadata", {}).get("name", "")
        uid = csr.get("metadata", {}).get("uid")
        require(re.fullmatch(r"[a-z0-9][a-z0-9.-]{0,252}", name) and uid)
        response = await request(
            provider.context,
            "GET",
            "/apis/certificates.k8s.io/v1/certificatesigningrequests/"
            + quote(name, safe=""),
        )
        require(response.status_code == 200)
        csr = response.json()
        require(
            csr.get("metadata", {}).get("name") == name
            and csr.get("metadata", {}).get("uid") == uid
        )
        # Same cryptographic, authenticated requester, SAN and live UID checks
        # as the maintained issue-agent helper; never bulk-approve serving CSRs.
        current = await owned_read(provider, receipt["name"])
        require(current.status_code == 200)
        approved = approval(csr, current.json(), original)
        if hasattr(provider, "_node_documents"):
            provider._node_documents[receipt["name"]] = current.json()
        response = await request(
            provider.context,
            "PUT",
            "/apis/certificates.k8s.io/v1/certificatesigningrequests/"
            + quote(csr["metadata"]["name"], safe="")
            + "/approval",
            body=approved,
        )
        require(response.status_code == 200)
        return False
    return True


def validate_pod_range(document, receipt, pool):
    """Cilium's one original Node-owned slice, never a caller-provided route."""
    metadata = document.get("metadata", {})
    require(metadata.get("name") == receipt["name"] and metadata.get("uid"))
    owners = metadata.get("ownerReferences", [])
    require(
        len(owners) == 1
        and all(
            owners[0].get(k) == v
            for k, v in {
                "apiVersion": "v1",
                "kind": "Node",
                "name": receipt["name"],
                "uid": receipt["uid"],
            }.items()
        )
    )
    ranges = document.get("spec", {}).get("ipam", {}).get("podCIDRs", [])
    require(isinstance(ranges, list) and len(ranges) == 1)
    try:
        cidr = ipaddress.IPv4Network(ranges[0])
        require(
            cidr.subnet_of(ipaddress.IPv4Network(pool)) and 16 <= cidr.prefixlen <= 28
        )
    except (ValueError, TypeError):
        raise OperationRefused("original Cilium Pod range is invalid") from None
    return {
        "node_name": receipt["name"],
        "node_uid": receipt["uid"],
        "cilium_node_uid": metadata["uid"],
        "pod_cidr": str(cidr),
    }


async def pod_range(provider, index):
    pool = provider.plan.hybrid["remote_pod_cidr"]
    observed = await provider.observe_node(index, include_document=True)
    if observed is None:
        return None
    receipt, node = observed
    validate_node(node, evidence(receipt))
    response = await request(
        provider.context, "GET", "/apis/cilium.io/v2/ciliumnodes/" + receipt["name"]
    )
    if response.status_code == 404:
        return None
    require(response.status_code == 200)
    if not response.json().get("spec", {}).get("ipam", {}).get("podCIDRs"):
        return None
    return validate_pod_range(response.json(), receipt, pool)


async def delete(provider, index):
    """Called only by cleanup-node after fresh provider absence was established."""
    receipt = provider.meta.get("nodes", {}).get(str(index))
    if receipt is None:
        # Creation saves its intent before calling SSM. No intent means this
        # node never joined; a retained unresolved intent must still refuse.
        if str(index) not in provider.meta.get("activations", {}):
            return
        receipt = await provider.observe_node(index)
    if receipt is None:
        return
    response = await owned_read(provider, receipt["name"])
    if response.status_code == 404:
        return
    require(response.status_code == 200)
    validate_node(response.json(), evidence(receipt))
    labels = response.json()["metadata"].get("labels", {})
    require(
        labels.get("superplane.ai/workspace")
        in (None, str(provider.context.intent.workspace_id))
    )
    require(labels.get("superplane.ai/capacity") in (None, provider.plan.cluster_name))
    response = await request(
        provider.context,
        "DELETE",
        "/api/v1/nodes/" + receipt["name"],
        body={
            "apiVersion": "v1",
            "kind": "DeleteOptions",
            "preconditions": {
                "uid": receipt["uid"],
                "resourceVersion": response.json()["metadata"]["resourceVersion"],
            },
        },
    )
    require(response.status_code in {200, 202, 404})


async def observations(provider):
    """Fresh native Nodes for the agent's existing placement verifier."""
    result = []
    for index, receipt in provider.meta.get("nodes", {}).items():
        if (
            provider.meta.get("steps", {})
            .get("cleanup-node-" + index, {})
            .get("cleaned")
        ):
            continue
        # Use a Node read already validated during this same execution call.
        # The map is reset on every request and never retained in provider.meta.
        document = getattr(provider, "_node_documents", {}).get(receipt["name"])
        if document is None:
            response = await owned_read(provider, receipt["name"])
            if response.status_code != 200:
                continue
            document = response.json()
        validate_node(document, evidence(receipt))
        result.append(document)
    return result
