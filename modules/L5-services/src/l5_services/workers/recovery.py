"""Scheduled Lambda entry point for owed SQL work."""

import asyncio

from l5_services.workers.execution import load_service
from l5_services.workers.relay import repair_once


def lambda_handler(event, context, *, service=None):
    service = service or load_service()
    if event == {"l5_runtime_probe": 1}:
        return {"service_id": service.service_id}
    return {"enqueued": asyncio.run(repair_once(service))}
