"""Map L5 service ownership to the installed worker registry identity."""

WORKER_IDS = {
    "security": "l5-worker",
    "devops": "l5-devops-worker",
    "finops": "l5-finops-worker",
    "transform": "l5-transform-worker",
    "well_architected": "l5-well-architected-worker",
}


def worker_id(service_id: str) -> str:
    return WORKER_IDS[service_id]


def service_for_worker(identity: str) -> str | None:
    return next((service_id for service_id, worker in WORKER_IDS.items() if worker == identity), None)
