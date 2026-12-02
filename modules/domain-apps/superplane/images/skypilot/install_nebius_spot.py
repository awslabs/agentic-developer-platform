"""Backport SkyPilot 0.14.3's new-instance Spot pricing to qualified 0.12.3."""

import hashlib
from importlib.metadata import distribution, version
from pathlib import Path

# utils.py after the separately maintained 0.12.3 cleanup backport.
SOURCE_SHA256 = "380dee91fd746de589e1eabc3e73648878e9a0240b18489bee71e0a1e6ce9129"
SDK_VERSION = "0.6.12"
OLD = """                    preemptible=nebius.compute().PreemptibleSpec(
                        priority=1,
                        on_preemption=nebius.compute().PreemptibleSpec.
                        PreemptionPolicy.STOP) if use_spot else None,
"""
NEW = """                    preemptible=nebius.compute().PreemptibleSpec(
                        on_preemption=nebius.compute().PreemptibleSpec.
                        PreemptionPolicy.STOP) if use_spot else None,
                    follows_spot_price=nebius.compute().FollowsSpotPriceSpec()
                    if use_spot else None,
"""


def install(package, sky_version, sdk_version):
    if sky_version != "0.12.3" or sdk_version != SDK_VERSION:
        raise RuntimeError("Spot backport requires SkyPilot 0.12.3 / Nebius 0.6.12")
    path = package / "provision/nebius/utils.py"
    content = path.read_bytes()
    if hashlib.sha256(content).hexdigest() != SOURCE_SHA256:
        raise RuntimeError("Unknown Nebius provider source; refusing Spot backport")
    source = content.decode()
    if source.count(OLD) != 1:
        raise RuntimeError("Unknown Nebius launch shape; refusing Spot backport")
    patched = source.replace(OLD, NEW)
    compile(patched, str(path), "exec")
    path.write_text(patched)


if __name__ == "__main__":
    install(
        Path(distribution("skypilot").locate_file("sky")),
        version("skypilot"),
        version("nebius"),
    )
