"""Dependency-free selection protocol for one existing Well-Architected work item."""

import re


REQUEST_KEY = "l5_well_architected_work_dispatch"
PROTOCOL = "well-architected-work-dispatch/v1"
SELECTION_FIELDS = {"tenant_id", "product_id", "project_id", "parent_kind", "parent_id"}
WORK_FIELDS = {"work_id", "generation", "fence"}


def _identifier(value):
    return isinstance(value, str) and 0 < len(value) <= 255 and value.strip() == value


def validate_request(event):
    if not isinstance(event, dict) or set(event) != {REQUEST_KEY}:
        raise ValueError("Expected only the Well-Architected dispatch protocol")
    request = event[REQUEST_KEY]
    if not isinstance(request, dict):
        raise ValueError("Expected a dispatch request object")
    action = request.get("action")
    fields = {"protocol", "action", "selection"}
    if action == "dispatch":
        fields |= {"work", "parent_sha256"}
    if set(request) != fields or request.get("protocol") != PROTOCOL or action not in {"inspect", "dispatch"}:
        raise ValueError("Unsupported dispatch request")
    selection = request["selection"]
    if (not isinstance(selection, dict) or set(selection) != SELECTION_FIELDS
            or not all(_identifier(value) for value in selection.values())
            or selection["parent_kind"] not in {"setup", "run"}):
        raise ValueError("Expected an exact Product and original setup/run selection")
    if action == "dispatch":
        work = request["work"]
        if (not isinstance(work, dict) or set(work) != WORK_FIELDS
                or not _identifier(work["work_id"])
                or type(work["generation"]) is not int or work["generation"] < 1
                or type(work["fence"]) is not int or work["fence"] < 0
                or not isinstance(request["parent_sha256"], str)
                or not re.fullmatch(r"[a-f0-9]{64}", request["parent_sha256"])):
            raise ValueError("Expected the inspected original work identity and fence")
    return request


def validate_response(value, event):
    request = validate_request(event)
    if (not isinstance(value, dict) or value.get("protocol") != PROTOCOL
            or value.get("selection") != request["selection"]
            or value.get("action") != request["action"]
            or value.get("native_acceptance") != "not_evaluated"
            or value.get("release_qualification") != "not_evaluated"
            or value.get("outcome") not in {"ready", "noop", "worker_completed", "worker_incomplete"}
            or not isinstance(value.get("parent_sha256"), str)
            or not re.fullmatch(r"[a-f0-9]{64}", value["parent_sha256"])):
        raise ValueError("Response does not match the selected work observation")
    if request["action"] == "inspect":
        if value["outcome"] not in {"ready", "noop"} or value.get("worker_returned") is not None:
            raise ValueError("Inspection must not execute work")
    else:
        work = value.get("work")
        if (not isinstance(work, dict)
                or any(work.get(key) != request["work"][key] for key in ("work_id", "generation"))):
            raise ValueError("Response selected a different work item")
        if value["outcome"] == "worker_completed" and value.get("worker_returned") is not True:
            raise ValueError("Worker completion requires an explicit true return")
        if value["outcome"] == "worker_incomplete" and value.get("worker_returned") is not False:
            raise ValueError("Incomplete work must remain explicit")
        if value["outcome"] == "ready" or value["outcome"] == "noop" and value.get("worker_returned") is not None:
            raise ValueError("Invalid dispatch outcome")
        if value["parent_sha256"] != request["parent_sha256"]:
            raise ValueError("Response changed the original parent identity")
    return value


def request_from_inspection(value, event):
    observed = validate_response(value, event)
    if observed["action"] != "inspect" or observed["outcome"] != "ready":
        raise ValueError("Inspection did not find one currently due work item")
    request = {REQUEST_KEY: {
        "protocol": PROTOCOL, "action": "dispatch", "selection": observed["selection"],
        "parent_sha256": observed["parent_sha256"],
        "work": {field: observed["work"][field] for field in WORK_FIELDS},
    }}
    validate_request(request)
    return request
