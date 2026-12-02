"""Proof for one state-only recovery of an unused Browser first create.

This never authorizes replacement. The caller may clear the one taint, then
must generate another plan through the normal no-delete first-install gate.
"""

from copy import deepcopy
import hashlib
import json
from pathlib import Path
import re

from install_plan import validate
from release_plan import require, unique_object

BROWSER = "kubernetes_deployment.browser[0]"
FILES = {"config.json", "deployment-verifier.private.json", "backend.json", "before.private.json",
         "after.private.json", "variables.tfvars.json", "plan.tfplan", "plan.private.json", "review.json"}


def fingerprint(value):
    return hashlib.sha256((json.dumps(value, sort_keys=True, separators=(",", ":")) + "\n").encode()).hexdigest()


def instances(state):
    result = {}
    for resource in (state or {}).get("resources", []):
        if resource.get("mode") != "managed":
            continue
        base = ".".join(filter(None, (resource.get("module"), resource["type"], resource["name"])))
        for instance in resource.get("instances", []):
            address = base + (f"[{json.dumps(instance['index_key'])}]" if "index_key" in instance else "")
            require(address not in result and not instance.get("deposed"), "ambiguous or deposed recovery resource")
            result[address] = instance
    return result


def one_browser(plan):
    matches = [item for item in plan.get("resource_changes", []) if item.get("address") == BROWSER]
    require(len(matches) == 1, "recovery needs exactly one Browser plan entry")
    return matches[0]


def original(request):
    require(isinstance(request, dict) and set(request) == {"version", "original_stage_directory", "files_sha256", "live"}
            and type(request["version"]) is int and request["version"] == 1,
            "invalid failed-Browser recovery input")
    stage = Path(request["original_stage_directory"])
    require(stage.is_absolute() and stage == stage.resolve()
            and re.fullmatch(r"shared-[a-f0-9]{32}", stage.name)
            and re.fullmatch(r"attempt-[a-f0-9]{32}", stage.parent.name), "original shared-stage journal required")
    hashes = request["files_sha256"]
    require(isinstance(hashes, dict) and set(hashes) == FILES, "complete original recovery journal hashes required")
    values = {}
    for name in sorted(FILES):
        path = (stage.parent.parent if name == "config.json" else stage.parent
                if name == "deployment-verifier.private.json" else stage) / name
        require(path == path.resolve() and re.fullmatch(r"[a-f0-9]{64}", hashes[name]), "invalid recovery artifact binding")
        raw = path.read_bytes()
        require(hashlib.sha256(raw).hexdigest() == hashes[name], "original recovery journal changed")
        if name != "plan.tfplan":
            values[name] = json.loads(raw, object_pairs_hook=unique_object)
    return values


def live_proof(request, config, deployment, pods, replicasets, events):
    expected = request["live"]
    require(isinstance(expected, dict) and set(expected) == {"uid", "generation", "spec_sha256"}
            and isinstance(expected["uid"], str) and bool(expected["uid"])
            and type(expected["generation"]) is int and expected["generation"] == 1
            and re.fullmatch(r"[a-f0-9]{64}", expected["spec_sha256"]), "reviewed first-generation Browser required")
    metadata, spec, status = deployment["metadata"], deployment["spec"], deployment.get("status", {})
    name, namespace = f"adp-{config['environment']}-shared-tools-browser", config["core"]["browser_namespace"]
    require(deployment.get("kind") == "Deployment" and metadata.get("name") == name
            and metadata.get("namespace") == namespace and metadata.get("uid") == expected["uid"]
            and metadata.get("generation") == expected["generation"] and not metadata.get("deletionTimestamp")
            and fingerprint(spec) == expected["spec_sha256"], "live Browser ownership/spec changed")
    require(spec.get("replicas") == 1 and status.get("observedGeneration") == 1
            and all(status.get(key, 0) == 0 for key in ("replicas", "readyReplicas", "availableReplicas", "updatedReplicas", "terminatingReplicas"))
            and pods.get("items") == [], "Browser has consumers or is no longer an unused failed create")
    selector = {"app.kubernetes.io/name": name}
    require(spec.get("selector") == {"matchLabels": selector}, "unexpected Browser Pod selector")
    sets = replicasets.get("items", [])
    require(len(sets) == 1, "first-create recovery requires one original ReplicaSet")
    rs = sets[0]
    require(rs["metadata"].get("namespace") == namespace and not rs["metadata"].get("deletionTimestamp")
            and any(owner.get("uid") == expected["uid"] and owner.get("kind") == "Deployment" and owner.get("controller") is True
                    for owner in rs["metadata"].get("ownerReferences", []))
            and rs.get("spec", {}).get("replicas") == 1 and rs.get("status", {}).get("replicas", 0) == 0,
            "ReplicaSet ownership or consumers changed")
    def rejection(value):
        return value.get("reason") == "FailedCreate" and all(word in value.get("message", "") for word in
                    ('violates PodSecurity "restricted:', "allowPrivilegeEscalation", "capabilities", "seccompProfile"))
    require(any(item.get("type") == "ReplicaFailure" and item.get("status") == "True" and rejection(item)
                for item in status.get("conditions", [])), "Browser failure is not the reviewed PodSecurity rejection")
    require(any(item.get("involvedObject", {}).get("uid") == rs["metadata"].get("uid") and rejection(item)
                for item in events.get("items", [])), "original ReplicaSet PodSecurity event required")
    return {"deployment_uid": expected["uid"], "replicaset_uid": rs["metadata"]["uid"], "zero_pods": True}


def review(request, config, verifier, current, plan, variables, *, comparable):
    records = original(request)
    old = records["config.json"]
    require({k: v for k, v in old.items() if k != "source_revision"}
            == {k: v for k, v in config.items() if k != "source_revision"}, "recovery account/profile/core/backend/owner inputs changed")
    previous_verifier = records["deployment-verifier.private.json"]
    require(all(previous_verifier.get(key) == verifier.get(key) for key in ("role_arn", "role_id")), "recovery operator identity changed")
    backend = config["backends"]["shared"]
    require(records["backend.json"] == {**backend, "allowed_account_ids": [config["account"]]}, "original shared backend differs")
    original_review = records["review.json"]
    require(original_review.get("status") == "applying" and original_review.get("stage") == "shared"
            and original_review.get("source_revision") == old["source_revision"] and original_review.get("backend") == backend
            and original_review.get("plan_sha256") == request["files_sha256"]["plan.tfplan"], "original failed apply is not bound")
    before, after = records["before.private.json"], records["after.private.json"]
    require(BROWSER not in instances(before) and isinstance(after, dict) and isinstance(current, dict)
            and (before is None or before.get("lineage") == after.get("lineage") and before.get("serial") <= after.get("serial"))
            and comparable(after) == comparable(current), "recovery is not the unchanged original first-create state")
    managed = instances(current)
    require({address for address, item in managed.items() if item.get("status") == "tainted"} == {BROWSER},
            "recovery requires exactly the one failed Browser taint")
    attributes = managed[BROWSER].get("attributes", {})
    expected_id = config["core"]["browser_namespace"] + f"/adp-{config['environment']}-shared-tools-browser"
    require(attributes.get("id") == expected_id and attributes["metadata"][0].get("uid") in ("", request["live"]["uid"]),
            "tainted Browser differs from reviewed live identity")
    original_plan = records["plan.private.json"]
    validate(original_plan, stage="shared", variables=records["variables.tfvars.json"])
    require(one_browser(original_plan)["change"].get("actions") == ["create"]
            and all(item.get("mode") == "data" or item["change"]["actions"] in (["create"], ["no-op"])
                    for item in original_plan.get("resource_changes", [])), "original shared plan was not first-create only")
    browser = one_browser(plan)
    change = browser["change"]
    require(browser.get("action_reason") == "replace_because_tainted" and change.get("actions") == ["delete", "create"]
            and not change.get("replace_paths") and change.get("before", {}).get("id") == expected_id,
            "fresh plan does not contain only the expected Browser taint replacement")
    desired = change["after"]["spec"][0]["template"][0]["spec"][0]
    security = desired["security_context"][0]
    containers = desired["container"]
    require(security.get("run_as_non_root") is True and str(security.get("run_as_user")) == "1001"
            and str(security.get("run_as_group")) == "1001"
            and security.get("seccomp_profile") == [{"type": "RuntimeDefault", "localhost_profile": None}]
            and len(containers) == 1 and containers[0].get("name") == "browser"
            and containers[0]["security_context"][0].get("run_as_non_root") is True
            and containers[0]["security_context"][0].get("allow_privilege_escalation") is False
            and containers[0]["security_context"][0].get("capabilities", [{}])[0].get("drop") == ["ALL"],
            "fixed Browser PodSecurity configuration required before recovery")
    # Check every other operation with the unchanged no-delete validator. This
    # projection is never saved as an executable plan or passed to Terraform.
    projected = deepcopy(plan)
    one_browser(projected)["change"]["actions"] = ["update"]
    validate(projected, stage="shared", variables=variables)
    return {"address": BROWSER, "original_source_revision": old["source_revision"],
            "original_lineage": current["lineage"], "original_serial": current["serial"]}


def state_only(before, after, *, comparable):
    expected = deepcopy(before)
    require(type(before.get("serial")) is int, "original state serial required")
    expected["serial"] += 1
    require(instances(expected)[BROWSER].pop("status", None) == "tainted", "original Browser taint missing")
    require(comparable(expected) == comparable(after), "recovery changed more than the single Browser taint and serial")
