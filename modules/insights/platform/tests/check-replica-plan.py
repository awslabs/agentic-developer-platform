#!/usr/bin/env python3
"""Exercise the workload's replica lifecycle against synthetic, already-scaled state."""

import copy
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile



PLATFORM = Path(__file__).resolve().parents[1]


def check():
    source = (PLATFORM / "workloads.tf").read_text()
    deployment = source.split('resource "kubernetes_deployment_v1" "service" {', 1)[1].split("\nresource ", 1)[0]
    replicas = re.search(r"(?m)^\s*replicas = (.+)$", deployment).group(1)
    ignore_block = re.search(r"ignore_changes\s*=\s*\[(.*?)\n\s*\]", deployment, re.S)
    assert ignore_block, "workload lifecycle must preserve controller-owned fields"
    ignored = [line.strip().rstrip(",") for line in ignore_block.group(1).splitlines() if line.strip()]
    providers = Path(os.environ.get("TF_DATA_DIR", PLATFORM / ".terraform")).resolve() / "providers"
    images = {service: f"example.invalid/{service}@sha256:" + "a" * 64 for service in ("emitter", "worker", "distiller")}
    config = {
        "terraform": {"required_providers": {"kubernetes": {"source": "hashicorp/kubernetes", "version": "~> 2.23"}}},
        "provider": {"kubernetes": {"host": "http://127.0.0.1:9"}},
        "variable": {"images": {"type": "map(string)"}},
        "resource": {"kubernetes_deployment_v1": {"service": {
            "for_each": "${var.images}",
            "metadata": {"name": "insights-${each.key}", "namespace": "adp-insights"},
            "spec": {
                "replicas": "${" + replicas + "}",
                "selector": {"match_labels": {"app": "insights-${each.key}"}},
                "template": {
                    "metadata": {"labels": {"app": "insights-${each.key}"}},
                    "spec": {"container": {"name": "${each.key}", "image": "${each.value}"}},
                },
            },
            "lifecycle": {"ignore_changes": ignored},
        }}},
    }
    with tempfile.TemporaryDirectory() as directory:
        workspace = Path(directory)
        environment = os.environ | {"TF_DATA_DIR": str(workspace / ".terraform")}

        def terraform(*args):
            result = subprocess.run(["terraform", *args], cwd=workspace, env=environment, capture_output=True, text=True)
            if result.returncode:
                raise RuntimeError(result.stdout + result.stderr)
            return result.stdout

        def plan(selected_images):
            (workspace / "terraform.tfvars.json").write_text(json.dumps({"images": selected_images}))
            terraform("plan", "-refresh=false", "-input=false", "-out=plan")
            return json.loads(terraform("show", "-json", "plan"))

        (workspace / "main.tf.json").write_text(json.dumps(config))
        terraform("init", "-input=false", f"-plugin-dir={providers}")
        schema = json.loads(terraform("providers", "schema", "-json"))
        version = schema["provider_schemas"]["registry.terraform.io/hashicorp/kubernetes"]["resource_schemas"]["kubernetes_deployment_v1"]["version"]
        resources = plan(images)["planned_values"]["root_module"]["resources"]
        instances = []
        for resource in resources:
            attributes = copy.deepcopy(resource["values"])
            service = resource["index"]
            assert int(attributes["spec"][0]["replicas"]) == (0 if service == "distiller" else 1)
            attributes["id"] = f"adp-insights/insights-{service}"
            if service == "distiller":
                attributes["spec"][0]["replicas"] = "2"
            instances.append({"index_key": service, "schema_version": version, "attributes": attributes})
        (workspace / "terraform.tfstate").write_text(json.dumps({
            "version": 4, "serial": 1, "lineage": "00000000-0000-4000-8000-000000000001", "outputs": {},
            "resources": [{"mode": "managed", "type": "kubernetes_deployment_v1", "name": "service",
                           "provider": 'provider["registry.terraform.io/hashicorp/kubernetes"]', "instances": instances}],
        }))
        for stage in ("infra", "emitter", "worker"):
            selected = images | ({stage: images[stage].replace("a" * 64, "b" * 64)} if stage != "infra" else {})
            changes = {change["index"]: change["change"] for change in plan(selected)["resource_changes"]}
            distiller = changes["distiller"]
            assert int(distiller["before"]["spec"][0]["replicas"]) == 2
            assert int(distiller["after"]["spec"][0]["replicas"]) == 2, stage
            assert distiller["after"]["spec"][0]["template"][0]["spec"][0]["container"][0]["image"] == images["distiller"]
            print(f"{stage} plan preserves enabled distiller replicas and image")
        del config["resource"]["kubernetes_deployment_v1"]["service"]["lifecycle"]
        (workspace / "main.tf.json").write_text(json.dumps(config))
        distiller = next(change["change"] for change in plan(images)["resource_changes"] if change["index"] == "distiller")
        assert int(distiller["after"]["spec"][0]["replicas"]) == 0
        print("negative control reproduces distiller scale-to-zero without the lifecycle rule")


if __name__ == "__main__":
    check()
