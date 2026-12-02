"""Await exact ADP-owned AWS termination before native SkyPilot region failover."""

import ast
import hashlib
from importlib.metadata import distribution, version
from pathlib import Path
import shutil

SOURCE_SHA256 = "5e1ac69b05c9171a3e3a5aa6eb1c4d4ee6ddae646c16d6179b6cc87d70f49492"


def install(package, installed_version):
    if installed_version != "0.12.3":
        raise RuntimeError("Only the qualified SkyPilot 0.12.3 source is supported")
    path = package / "provision/aws/instance.py"
    content = path.read_bytes()
    if hashlib.sha256(content).hexdigest() != SOURCE_SHA256:
        raise RuntimeError("Unrecognized AWS termination source; refusing to patch")
    source = content.decode()
    nodes = [
        node
        for node in ast.parse(source).body
        if isinstance(node, ast.FunctionDef) and node.name == "terminate_instances"
    ]
    if len(nodes) != 1:
        raise RuntimeError("Unrecognized AWS termination function")
    node = nodes[0]
    lines = source.splitlines(keepends=True)
    function = "".join(lines[node.lineno - 1 : node.end_lineno])
    anchor = "    ec2 = _default_ec2_resource(region)\n"
    if function.count(anchor) != 1:
        raise RuntimeError("Unrecognized AWS teardown client")
    function = function.replace(
        anchor,
        anchor + "    if not worker_only:\n"
        "        from sky.provision.aws import adp_fallback_cleanup\n"
        "        if adp_fallback_cleanup.terminate_owned_cluster(\n"
        "                ec2, cluster_name_on_cloud,\n"
        "                _cluster_name_filter(cluster_name_on_cloud)):\n"
        "            return\n",
    )
    patched = (
        "".join(lines[: node.lineno - 1]) + function + "".join(lines[node.end_lineno :])
    )
    compile(patched, str(path), "exec")
    helper = Path(__file__).with_name("aws_fallback_cleanup.py")
    compile(helper.read_text(), str(helper), "exec")
    shutil.copyfile(helper, package / "provision/aws/adp_fallback_cleanup.py")
    path.write_text(patched)


if __name__ == "__main__":
    install(Path(distribution("skypilot").locate_file("sky")), version("skypilot"))
