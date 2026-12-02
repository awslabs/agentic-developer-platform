"""Explicit audit dispatch for retained Product publication only.

Native successor Task recovery intentionally continues to use the historical
reader. A prospective refusal audit never grants new Task execution authority.
"""

from src.agentauth import task_publication_recovery as historical
from src.agentauth import task_publication_refusal_recovery as refusal


def select(operations):
    audits = [row for row in operations if row.get("arrived_at", "").startswith("PUBLICATION_RECOVERY#")]
    if len(audits) != 1:
        raise ValueError("Exactly one stopped-publication audit is required")
    audit = audits[0]
    contracts = {historical.AUDIT_KEY: historical, refusal.AUDIT_KEY: refusal}
    contract = contracts.get(audit["arrived_at"])
    if contract is None or audit.get("plan", {}).get("basis", {}).get("contract") != contract.CONTRACT:
        raise ValueError("Publication audit key and contract differ")
    return audit, contract


def read_snapshot(repository, task_id):
    from src.agentauth.task_recovery_eligibility import _inventory
    from src.tasks.records import task_ops_partition

    operations = _inventory(repository, table=repository.table_name, partition=task_ops_partition(task_id))
    return select(operations)[0].get("snapshot")


def retained_basis(repository, context):
    task, grant, operations, validation, _events, _artifact = context
    _audit, contract = select(operations)
    basis = contract._basis(*context)
    audit = contract.publication_closure(
        repository=repository, task=task, grant=grant, operations=operations, validation=validation, tool=basis["tool"]
    )
    return basis, audit
