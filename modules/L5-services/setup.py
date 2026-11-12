"""Map the canonical rules for development; staged distributions are standalone."""

from pathlib import Path
import runpy

from setuptools import find_namespace_packages, setup
from setuptools.command.sdist import sdist

root = Path(__file__).parent
canonical = Path("../../libs/python/adp-provider-metadata/adp_provider_metadata")
private = "l5_services._provider_metadata"
packages = find_namespace_packages("src", include=["l5_services", "l5_services.*"])
package_dir = {"": "src"}
if (root / canonical).is_dir():
    # Standard setuptools mapping: no source links or runtime import fallback.
    package_dir[private] = str(canonical)
    packages.append(private)
elif not (root / "src" / private.replace(".", "/")).is_dir():
    raise RuntimeError(
        "provider metadata source is missing; use the maintained build staging"
    )


class SourceDistribution(sdist):
    def make_release_tree(self, base_dir, files):
        if (root / canonical).is_dir():
            stage = runpy.run_path(str(root / canonical.parent / "stage.py"))[
                "stage_sdist"
            ]
            stage(
                super().make_release_tree,
                base_dir,
                files,
                root=root,
                package_path=Path("src") / private.replace(".", "/"),
            )
        else:
            super().make_release_tree(base_dir, files)


setup(
    packages=sorted(set(packages)),
    package_dir=package_dir,
    cmdclass={"sdist": SourceDistribution},
)
