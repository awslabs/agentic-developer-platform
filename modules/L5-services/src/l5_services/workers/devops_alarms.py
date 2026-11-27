"""CloudWatch EventBridge receiver. Never invokes AWS investigations directly."""

import asyncio
import os
import logging


def lambda_handler(event, context, *, service=None):
    from l5_services.runtime_support import gateway_transport
    from l5_services.workers.database_probe import REQUEST_KEY, run_probe

    if isinstance(event, dict) and REQUEST_KEY in event:
        return asyncio.run(run_probe(event))
    if event == {"l5_runtime_probe": 1}:
        return {"service_id": "devops"}
    if (not isinstance(event, dict) or event.get("source") != "aws.cloudwatch"
            or event.get("detail-type") != "CloudWatch Alarm State Change"
            or event.get("account") != context.invoked_function_arn.split(":")[4]
            or event.get("region") != os.environ["AWS_REGION"]):
        raise ValueError("Alarm event differs from the installed account and Region")
    if event.get("detail", {}).get("state", {}).get("value") != "ALARM":
        return {"deliveries": []}

    async def deliver():
        async with gateway_transport() as transport:
            response = await transport.post("/internal/v1/l5/devops/alarm-admissions", json={"event": event}, timeout=120)
        if response.status_code != 200:
            # A failed read is not delivery acceptance; let native retry/DLQ work.
            raise ConnectionError(f"Alarm admission returned HTTP {response.status_code}")
        result = response.json()
        logging.getLogger(__name__).warning("CloudWatch admission outcomes: %s", result)
        return result

    return asyncio.run(deliver())
