"""Install the narrow cleanup fix only into the reviewed 0.12.3 provider source."""

import ast
import hashlib
from importlib.metadata import distribution, version
from pathlib import Path
import shutil

VERSION = "0.12.3"
SOURCE_HASHES = {
    "instance.py": "c5681088de524dc5444ef26336ba8e23e84c34c44ffc61a631d0146517af883d",
    "utils.py": "eefd3055dbe0702eba3da11b7469e24d601cde71ef10b9a08965561e6ba7a595",
}


def replace_once(source, old, new):
    if source.count(old) != 1:
        raise RuntimeError("Unrecognized Nebius cleanup source; refusing to patch")
    return source.replace(old, new)


def patched_sources(sources):
    original = sources["instance.py"]
    nodes = [
        node
        for node in ast.parse(original).body
        if isinstance(node, ast.FunctionDef) and node.name == "terminate_instances"
    ]
    if len(nodes) != 1:
        raise RuntimeError("Unrecognized Nebius termination; refusing to patch")
    termination = nodes[0]
    original_lines = original.splitlines(keepends=True)
    instance = "".join(original_lines[termination.lineno - 1 : termination.end_lineno])
    instance = replace_once(
        instance,
        "    for inst_id, inst in instances.items():\n        logger.debug(f'Terminating instance",
        "    terminated_ids = []\n    for inst_id, inst in instances.items():\n        logger.debug(f'Terminating instance",
    )
    instance = replace_once(
        instance,
        "        try:\n            utils.remove(inst_id)",
        "        terminated_ids.append(inst_id)\n        try:\n            utils.remove(inst_id)",
    )
    instance = replace_once(
        instance,
        "        except Exception as e:  # pylint: disable=broad-except\n            with ux_utils.print_exception_no_traceback():\n                raise RuntimeError(\n                    f'Failed to terminate instance",
        "        except Exception as e:  # pylint: disable=broad-except\n            if isinstance(e, utils.nebius.request_error()) and _adp_cleanup.is_not_found(e):\n                continue\n            with ux_utils.print_exception_no_traceback():\n                raise RuntimeError(\n                    f'Failed to terminate instance",
    )
    instance = replace_once(
        instance,
        "    if not worker_only:\n        utils.delete_cluster(",
        "    _adp_cleanup.wait_instances(terminated_ids)\n    if not worker_only:\n        utils.delete_cluster(",
    )
    start = instance.index(
        "    # Delete the cluster's SkyPilot-managed security group."
    )
    end = instance.index("    if not worker_only:\n        sg_block", start)
    instance = (
        instance[:start]
        + "    # Original VMs are absent. Preserve BYO groups and worker-only teardown.\n"
        + instance[end:]
    )
    instance = replace_once(
        instance,
        "sg_id = utils.get_security_group_by_name(project_id, sg_name)",
        "sg_id = _adp_cleanup.managed_security_group_id(project_id, sg_name)",
    )
    instance = (
        "".join(original_lines[: termination.lineno - 1])
        + instance
        + "".join(original_lines[termination.end_lineno :])
    )
    instance = replace_once(
        instance,
        "import time\n",
        "import time\nfrom sky.provision.nebius import adp_nebius_cleanup as _adp_cleanup\n",
    )
    utils = sources["utils.py"]
    nodes = [
        node
        for node in ast.parse(utils).body
        if isinstance(node, ast.FunctionDef) and node.name == "delete_security_group"
    ]
    if len(nodes) != 1:
        raise RuntimeError("Unrecognized Nebius SG deletion; refusing to patch")
    node = nodes[0]
    lines = utils.splitlines(keepends=True)
    utils = (
        "".join(lines[: node.lineno - 1])
        + '''def delete_security_group(sg_id: str) -> None:
    """Delete through the qualified cleanup helper; propagate incomplete cleanup."""
    from sky.provision.nebius.adp_nebius_cleanup import delete_security_group as delete
    delete(sg_id)
'''
        + "".join(lines[node.end_lineno :])
    )
    result = {"instance.py": instance, "utils.py": utils}
    for name, source in result.items():
        compile(source, name, "exec")
    return result


def install(package, installed_version):
    if installed_version != VERSION:
        raise RuntimeError("Only the qualified SkyPilot 0.12.3 source is supported")
    directory = package / "provision/nebius"
    sources = {}
    for name, expected in SOURCE_HASHES.items():
        content = (directory / name).read_bytes()
        if hashlib.sha256(content).hexdigest() != expected:
            raise RuntimeError(
                f"Unrecognized SkyPilot Nebius {name}; refusing to patch"
            )
        sources[name] = content.decode()
    # Validate every input and replacement before changing any file.
    patched = patched_sources(sources)
    helper = Path(__file__).with_name("nebius_cleanup.py")
    compile(helper.read_text(), str(helper), "exec")
    # SkyPilot builds its remote runtime wheel from the sky package tree. A
    # sibling in site-packages works on the API server but is absent on nodes.
    shutil.copyfile(helper, directory / "adp_nebius_cleanup.py")
    for name, source in patched.items():
        (directory / name).write_text(source)


if __name__ == "__main__":
    # Locate files through metadata without importing SkyPilot as root during
    # the build: importing it creates user state/locks under the runtime HOME.
    install(Path(distribution("skypilot").locate_file("sky")), version("skypilot"))
