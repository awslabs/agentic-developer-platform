"""Failed-create recovery must preserve every live resource and reject ambiguity."""

from copy import deepcopy
import hashlib
import json
from pathlib import Path
from unittest.mock import patch

import pytest

from test_first_install import config, installer, operator_identity, operator_role, plan, resource, VARIABLES
from failed_browser_recovery import BROWSER, FILES, fingerprint, instances, live_proof, review, state_only
from release_plan import Refused


@pytest.fixture
def case(tmp_path):
    selected = config()
    selected["source_revision"] = "b" * 40
    original = tmp_path / "original"
    stage = original / ("attempt-" + "a" * 32) / ("shared-" + "b" * 32)
    stage.mkdir(parents=True)
    (original / "lock").touch()
    name, namespace = "adp-dev-shared-tools-browser", selected["core"]["browser_namespace"]
    attributes = {"id": namespace + "/" + name, "metadata": [{"name": name, "namespace": namespace, "uid": ""}]}
    before = {"lineage": "original", "serial": 1, "resources": []}
    current = {"lineage": "original", "serial": 2, "resources": [
        {"mode": "managed", "type": "kubernetes_deployment", "name": "browser", "instances": [
            {"index_key": 0, "status": "tainted", "attributes": attributes}]},
        {"mode": "managed", "type": "aws_sqs_queue", "name": "browser", "instances": [
            {"index_key": 0, "attributes": {"id": "retained-queue"}}]},
    ]}
    desired = {"security_context": [{"run_as_non_root": True, "run_as_user": "1001", "run_as_group": "1001",
                                    "seccomp_profile": [{"type": "RuntimeDefault", "localhost_profile": None}]}],
               "container": [{"name": "browser", "security_context": [{"run_as_non_root": True,
                                                                         "allow_privilege_escalation": False,
                                                                         "capabilities": [{"drop": ["ALL"]}]}]}]}
    browser = resource(BROWSER, ["delete", "create"], {"spec": [{"template": [{"spec": [desired]}]}]})
    browser["change"]["before"] = deepcopy(attributes)
    browser["action_reason"] = "replace_because_tainted"
    pending = plan(browser)
    verifier = installer.deployment_verifier(selected, operator_identity(), operator_role())
    records = {"config.json": config(), "deployment-verifier.private.json": verifier,
               "backend.json": {**selected["backends"]["shared"], "allowed_account_ids": [selected["account"]]},
               "before.private.json": before, "after.private.json": deepcopy(current), "variables.tfvars.json": VARIABLES,
               "plan.private.json": plan(resource(BROWSER)),
               "review.json": {"status": "applying", "stage": "shared", "source_revision": config()["source_revision"],
                               "backend": selected["backends"]["shared"], "plan_sha256": hashlib.sha256(b"original-plan").hexdigest()}}
    failure = {"reason": "FailedCreate", "message": 'violates PodSecurity "restricted:latest": allowPrivilegeEscalation capabilities seccompProfile'}
    deployment = {"kind": "Deployment", "metadata": {"name": name, "namespace": namespace, "uid": "original-uid", "generation": 1},
                  "spec": {"replicas": 1, "selector": {"matchLabels": {"app.kubernetes.io/name": name}}},
                  "status": {"observedGeneration": 1, "conditions": [{**failure, "type": "ReplicaFailure", "status": "True"}]}}
    observed = {"deployment": deployment, "pods": {"items": []},
                "replicasets": {"items": [{"metadata": {"namespace": namespace, "uid": "original-rs", "ownerReferences": [
                    {"kind": "Deployment", "controller": True, "uid": "original-uid"}]}, "spec": {"replicas": 1}, "status": {"replicas": 0}}]},
                "events": {"items": [{**failure, "involvedObject": {"uid": "original-rs"}}]}}
    request = {"version": 1, "original_stage_directory": str(stage), "files_sha256": {},
               "live": {"uid": "original-uid", "generation": 1, "spec_sha256": fingerprint(deployment["spec"])}}
    def save():
        for name in FILES:
            path = (original if name == "config.json" else stage.parent if name == "deployment-verifier.private.json" else stage) / name
            if name == "plan.tfplan":
                path.write_bytes(b"original-plan")
            else:
                installer.write(path, records[name])
            request["files_sha256"][name] = hashlib.sha256(path.read_bytes()).hexdigest()
    save()
    return {"config": selected, "request": request, "records": records, "save": save,
            "current": current, "plan": pending, "observed": observed, "verifier": verifier, "stage": stage}


def inspect(case):
    return review(case["request"], case["config"], case["verifier"], case["current"], case["plan"], VARIABLES,
                  comparable=installer.comparable_state)


def test_exact_first_create_proof_and_no_mutation(case):
    before = deepcopy(case["plan"])
    assert inspect(case)["address"] == BROWSER
    assert live_proof(case["request"], case["config"], **case["observed"])["zero_pods"]
    assert case["plan"] == before
    with pytest.raises(Refused, match="deletion or replacement"):
        installer.validate_plan(case["plan"], stage="shared", variables=VARIABLES)


@pytest.mark.parametrize("change", ["hash", "backend", "role", "before_owned", "after_changed", "healthy", "second_taint", "deposed", "original_update", "review_status"])
def test_original_journal_and_single_taint_required(case, change):
    if change == "hash":
        case["request"]["files_sha256"]["plan.tfplan"] = "0" * 64
    elif change == "backend":
        case["config"]["backends"]["shared"]["key"] = "another/key"
    elif change == "role":
        case["verifier"] = {**case["verifier"], "role_id": "foreign"}
    elif change == "before_owned":
        case["records"]["before.private.json"]["resources"] = deepcopy(case["current"]["resources"])
    elif change == "after_changed":
        case["current"]["serial"] += 1
    elif change in {"healthy", "second_taint", "deposed"}:
        target = case["current"]["resources"][1 if change == "second_taint" else 0]["instances"][0]
        if change == "healthy":
            target.pop("status")
        elif change == "second_taint":
            target["status"] = "tainted"
        else:
            target["deposed"] = "original"
        case["records"]["after.private.json"] = deepcopy(case["current"])
    elif change == "original_update":
        case["records"]["plan.private.json"]["resource_changes"][0]["change"]["actions"] = ["update"]
    else:
        case["records"]["review.json"]["status"] = "applied"
    if change != "hash":
        case["save"]()
    with pytest.raises(Refused):
        inspect(case)


@pytest.mark.parametrize("change", ["uid", "generation", "spec", "deleting", "pods", "ready", "replicaset_owner", "replicaset_count", "event", "other_failure"])
def test_live_replacement_consumers_and_wrong_failure_refused(case, change):
    live = case["observed"]
    if change in {"uid", "generation"}:
        live["deployment"]["metadata"][change] = "foreign" if change == "uid" else 2
    elif change == "spec":
        live["deployment"]["spec"]["replicas"] = 2
    elif change == "deleting":
        live["deployment"]["metadata"]["deletionTimestamp"] = "now"
    elif change == "pods":
        live["pods"]["items"] = [{"metadata": {"name": "consumer"}}]
    elif change == "ready":
        live["deployment"]["status"]["readyReplicas"] = 1
    elif change == "replicaset_owner":
        live["replicasets"]["items"][0]["metadata"]["ownerReferences"][0]["uid"] = "foreign"
    elif change == "replicaset_count":
        live["replicasets"]["items"].append(deepcopy(live["replicasets"]["items"][0]))
    elif change == "event":
        live["events"]["items"] = []
    else:
        live["deployment"]["status"]["conditions"][0]["message"] = "ImagePullBackOff"
    with pytest.raises(Refused):
        live_proof(case["request"], case["config"], **live)


@pytest.mark.parametrize("change", ["reason", "identity", "replace_paths", "another_delete", "import", "missing_fix"])
def test_fresh_plan_cannot_expand_recovery_or_skip_pod_security_fix(case, change):
    browser = case["plan"]["resource_changes"][0]
    if change == "reason":
        browser["action_reason"] = "replace_because_cannot_update"
    elif change == "identity":
        browser["change"]["before"]["id"] = "foreign/other"
    elif change == "replace_paths":
        browser["change"]["replace_paths"] = [["metadata", 0, "name"]]
    elif change == "another_delete":
        case["plan"]["resource_changes"].append(resource("aws_sqs_queue.browser[0]", ["delete"]))
    elif change == "import":
        browser["change"]["importing"] = {"id": "foreign"}
    else:
        browser["change"]["after"]["spec"][0]["template"][0]["spec"][0]["container"][0]["security_context"][0]["allow_privilege_escalation"] = True
    with pytest.raises(Refused):
        inspect(case)


@pytest.mark.parametrize("non_root", [False, None, "missing"])
def test_container_override_cannot_bypass_pod_non_root_requirement(case, non_root):
    desired = case["plan"]["resource_changes"][0]["change"]["after"]["spec"][0]["template"][0]["spec"][0]
    assert desired["security_context"][0]["run_as_non_root"] is True
    container_security = desired["container"][0]["security_context"][0]
    if non_root == "missing":
        container_security.pop("run_as_non_root")
    else:
        container_security["run_as_non_root"] = non_root
    with pytest.raises(Refused, match="fixed Browser PodSecurity"):
        inspect(case)


@pytest.mark.parametrize("change", [None, "lineage", "serial", "retained", "identity"])
def test_state_transition_allows_only_native_untaint_and_one_serial(case, change):
    after = deepcopy(case["current"])
    after["serial"] += 1
    instances(after)[BROWSER].pop("status")
    if change == "lineage":
        after["lineage"] = "other"
    elif change == "serial":
        after["serial"] += 1
    elif change == "retained":
        after["resources"][1]["instances"][0]["attributes"]["id"] = "changed"
    elif change == "identity":
        instances(after)[BROWSER]["attributes"]["metadata"][0]["uid"] = "changed"
    if change:
        with pytest.raises(Refused):
            state_only(case["current"], after, comparable=installer.comparable_state)
    else:
        state_only(case["current"], after, comparable=installer.comparable_state)


@pytest.mark.parametrize("status", ["state_recovered", "untaint_started"])
def test_resume_retains_recovered_uid_or_refuses_uncertain_state_write(case, tmp_path, status):
    work = tmp_path / "resume"
    owner = installer.Installer(case["config"], work)
    installer.write(work / "failed-browser-state-recovery.private.json", {
        "status": status, "source_revision": case["config"]["source_revision"],
        "backend": case["config"]["backends"]["shared"], "deployment_uid": "original-uid"})
    owner.lock.close()
    if status == "state_recovered":
        resumed = installer.Installer(case["config"], work)
        assert resumed.recovered_browser_uid == "original-uid" and resumed.recovery is None
        resumed.lock.close()
    else:
        with pytest.raises(Refused, match="uncertain"):
            installer.Installer(case["config"], work)


@pytest.mark.parametrize("scenario", ["success", "live_changed", "already_attempted", "fresh_delete",
                                     "replacement_during_plan", "replacement_after_plan"])
def test_canonical_recovery_never_applies_tainted_preview_or_replays_uncertain_untaint(case, tmp_path, scenario):
    path = tmp_path / "recovery.json"
    installer.write(path, case["request"])
    owner = installer.Installer(case["config"], tmp_path / "new-operation", recovery=path)
    installer.write(owner.attempt / "deployment-verifier.private.json", case["verifier"])
    if scenario == "already_attempted":
        installer.write(owner.work / "failed-browser-state-recovery.private.json", {"status": "untaint_started"})
    current = deepcopy(case["current"])
    calls, plan_paths = [], []
    fresh = deepcopy(case["plan"])
    fresh["resource_changes"][0]["change"]["actions"] = ["update"]
    fresh["resource_changes"][0].pop("action_reason")
    fresh_change = fresh["resource_changes"][0]["change"]
    fresh_change["before"]["metadata"][0]["uid"] = "original-uid"
    fresh_change["after"]["metadata"] = deepcopy(fresh_change["before"]["metadata"])
    if scenario == "fresh_delete":
        fresh["resource_changes"].append(resource("aws_sqs_queue.browser[0]", ["delete"]))
    if scenario == "replacement_during_plan":
        for side in ("before", "after"):
            fresh_change[side]["metadata"][0]["uid"] = "replacement-uid"
    def initialize(stage, directory):
        directory.mkdir()
        return {}
    def tf(stage, env, *args):
        calls.append(args)
        if args[0] == "plan":
            dest = Path(next(arg.removeprefix("-out=") for arg in args if arg.startswith("-out=")))
            dest.write_bytes(b"tainted-preview" if len(plan_paths) == 0 else b"fresh-plan")
            plan_paths.append(str(dest))
        elif args[0] == "show":
            return json.dumps(case["plan"] if len(plan_paths) == 1 else fresh).encode()
        elif args[0] == "untaint":
            current["serial"] += 1
            instances(current)[BROWSER].pop("status")
        return b""
    def aws(*args):
        return {"Role": operator_role()} if args[0] == "iam" else operator_identity()
    observations = [deepcopy(case["observed"]) for _ in range(3)]
    live_before_apply = deepcopy(case["observed"]["deployment"])
    if scenario == "replacement_after_plan":
        live_before_apply["metadata"]["uid"] = "replacement-uid"
    if scenario == "live_changed":
        observations[1]["pods"]["items"] = [{"metadata": {"name": "consumer"}}]
    with patch.object(owner, "source"), patch.object(owner, "aws", side_effect=aws), \
         patch.object(owner, "initialize", side_effect=initialize), patch.object(owner, "state", side_effect=lambda *a: deepcopy(current)), \
         patch.object(owner, "tf", side_effect=tf), patch.object(owner, "browser_observation", side_effect=observations), \
         patch.object(owner, "run", return_value=json.dumps(live_before_apply).encode()):
        if scenario == "success":
            assert owner.stage("shared", VARIABLES, apply=True)["status"] == "applied"
        else:
            with pytest.raises(Refused):
                owner.stage("shared", VARIABLES, apply=True)
    untaints = [call for call in calls if call[0] == "untaint"]
    applies = [call for call in calls if call[0] == "apply"]
    assert len(untaints) == (0 if scenario in {"live_changed", "already_attempted"} else 1)
    assert len(applies) == (1 if scenario == "success" else 0)
    if applies:
        assert applies[0][-1] == plan_paths[1] and plan_paths[1] != plan_paths[0]
    owner.lock.close()
