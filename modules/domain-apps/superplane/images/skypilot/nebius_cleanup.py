"""Truthful, bounded native Nebius teardown for the qualified SkyPilot 0.12.3 base.

No credentials, retries of launches, or alternative cleanup API live here. These
helpers run inside SkyPilot's ordinary terminate_instances/down request.
"""

import time

POLL_ATTEMPTS = 60
POLL_SECONDS = 5
RULE_ATTEMPTS = 30
RULE_SECONDS = 2
DELETE_ATTEMPTS = 8
RPC_TIMEOUT = 10


def is_not_found(error):
    # Never infer absence from an authorization error's human-readable message.
    code = getattr(getattr(error, "status", None), "code", None)
    return getattr(code, "name", None) == "NOT_FOUND"


def wait_instances(instance_ids):
    """Wait for the original IDs to disappear, including their attached NICs."""
    from sky.adaptors import nebius

    remaining = set(instance_ids)
    service = nebius.compute().InstanceServiceClient(nebius.sdk())
    for attempt in range(POLL_ATTEMPTS):
        for instance_id in tuple(remaining):
            try:
                nebius.sync_call(
                    service.get(
                        nebius.compute().GetInstanceRequest(id=instance_id),
                        timeout=RPC_TIMEOUT,
                    )
                )
            except nebius.request_error() as error:
                if not is_not_found(error):
                    raise
                remaining.remove(instance_id)
        if not remaining:
            return
        if attempt + 1 < POLL_ATTEMPTS:
            time.sleep(POLL_SECONDS)
    raise TimeoutError(
        f"Nebius instances still present after termination: {sorted(remaining)}"
    )


def managed_security_group_id(project_id, name):
    """Lookup for teardown: only NOT_FOUND means the managed SG is gone."""
    from sky.adaptors import nebius

    service = nebius.vpc().SecurityGroupServiceClient(nebius.sdk())
    try:
        group = nebius.sync_call(
            service.get_by_name(
                nebius.nebius_common().GetByNameRequest(
                    parent_id=project_id, name=name
                ),
                timeout=RPC_TIMEOUT,
            )
        )
        return group.metadata.id
    except nebius.request_error() as error:
        if is_not_found(error):
            return None
        raise


def delete_security_group(sg_id):
    """Drain rules, delete with dependency retries, and require actual absence."""
    from sky.adaptors import nebius
    from sky.provision.nebius import utils

    service = nebius.vpc().SecurityGroupServiceClient(nebius.sdk())

    def absent():
        try:
            nebius.sync_call(
                service.get(
                    nebius.vpc().GetSecurityGroupRequest(id=sg_id), timeout=RPC_TIMEOUT
                )
            )
            return False
        except nebius.request_error() as error:
            if is_not_found(error):
                return True
            raise

    if absent():
        return
    rule_service = nebius.vpc().SecurityRuleServiceClient(nebius.sdk())
    try:
        for rule in utils.list_security_rules(sg_id):
            try:
                nebius.sync_call(
                    rule_service.delete(
                        nebius.vpc().DeleteSecurityRuleRequest(id=rule.metadata.id),
                        timeout=RPC_TIMEOUT,
                    )
                )
            except nebius.request_error() as error:
                if not is_not_found(error):
                    raise
        for attempt in range(RULE_ATTEMPTS):
            if not utils.list_security_rules(sg_id):
                break
            if attempt + 1 < RULE_ATTEMPTS:
                time.sleep(RULE_SECONDS)
        else:
            raise TimeoutError(f"Nebius security group {sg_id} rules did not drain")
    except nebius.request_error() as error:
        # An absent rule parent can race with another ordinary down. Verify the
        # SG itself; a failed listing alone is never proof of successful cleanup.
        if is_not_found(error) and absent():
            return
        raise

    for attempt in range(DELETE_ATTEMPTS):
        try:
            nebius.sync_call(
                service.delete(
                    nebius.vpc().DeleteSecurityGroupRequest(id=sg_id),
                    timeout=RPC_TIMEOUT,
                )
            )
            break
        except nebius.request_error() as error:
            if is_not_found(error):
                if absent():
                    return
                raise
            if error.status.code.name != "FAILED_PRECONDITION":
                raise
            if attempt + 1 == DELETE_ATTEMPTS:
                raise RuntimeError(
                    f"Nebius security group {sg_id} deletion exhausted"
                ) from error
            time.sleep(min(POLL_SECONDS * (2**attempt), 30))

    for attempt in range(POLL_ATTEMPTS):
        if absent():
            return
        if attempt + 1 < POLL_ATTEMPTS:
            time.sleep(POLL_SECONDS)
    raise TimeoutError(f"Nebius security group {sg_id} still present after delete")
