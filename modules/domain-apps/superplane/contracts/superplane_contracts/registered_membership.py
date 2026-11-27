"""Validate a registered workspace's existing namespace membership.

Cluster ownership is not workspace membership. Dedicated registration retains
its original owner check; shared registration must supply the current canonical
membership, including the namespace incarnation and immutable receipt digest.
"""


def registered_membership(
    workspace, cluster, membership, registration, *, binding, digest
):
    """Return the current namespace UID or refuse a stale/foreign membership."""
    import hashlib
    import json
    import uuid

    identity = [
        str(value)
        for value in (
            workspace.org_id,
            workspace.id,
            cluster.id,
            workspace.operation_id,
        )
    ]
    generation = hashlib.sha256(
        (
            "superplane-membership:v1:" + json.dumps(identity, separators=(",", ":"))
        ).encode()
    ).hexdigest()
    if (
        membership is None
        or registration is None
        or getattr(workspace, "isolation_mode", None) != "namespace"
        or getattr(workspace, "shared_cluster_id", None) != cluster.id
        or workspace.cluster_id != cluster.id
        or getattr(cluster, "sharing_enabled", False) is not True
        or membership.org_id != workspace.org_id
        or membership.workspace_id != workspace.id
        or membership.cluster_id != cluster.id
        or membership.namespace != "sp-ws-" + uuid.UUID(str(workspace.id)).hex
        or membership.namespace != workspace.namespace_name
        or membership.namespace != binding["namespace"]
        or membership.namespace_uid != binding["namespace_uid"]
        or membership.generation != generation
        or membership.operation_id != workspace.operation_id
        or membership.credential_reference_id != "membership:" + generation
        or membership.state != "active"
        or registration.org_id != workspace.org_id
        or registration.workspace_id != workspace.id
        or registration.operation_id != workspace.operation_id
        or registration.binding_digest != digest
        or registration.project_id != binding["project_id"]
    ):
        raise ValueError("registered namespace membership changed")
    return membership.namespace_uid
