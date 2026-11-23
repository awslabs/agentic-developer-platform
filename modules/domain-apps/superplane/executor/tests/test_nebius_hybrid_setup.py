"""Parse the generated NVIDIA source alongside the Ubuntu GPU image's source."""

from pathlib import Path
import shlex
import shutil
import subprocess

import pytest

from superplane_executor.nebius_hybrid_plan import setup


def pinned_setup():
    return setup(
        {
            "nodeadm_version": "v1.0.0",
            "nodeadm_sha256": "a" * 64,
            "kubernetes_version": "1.33",
            "wireguard_version": "1.0.20210914-1ubuntu4",
            "nvidia_toolkit_version": "1.20.2-1",
        }
    )


@pytest.mark.parametrize("legacy_duplicate", [False, True])
def test_generated_repository_reuses_existing_image_source(tmp_path, legacy_duplicate):
    apt = shutil.which("apt-get")
    if apt is None:
        pytest.skip("APT parser is required for the Ubuntu repository regression")
    sources = tmp_path / "sources.list.d"
    sources.mkdir()
    lists = tmp_path / "lists"
    lists.mkdir()
    canonical = sources / "nvidia-container-toolkit.list"
    canonical.write_text(
        "deb [signed-by=/usr/share/keyrings/nvidia-container-toolkit-keyring.gpg] "
        "https://nvidia.github.io/libnvidia-container/stable/deb/$(ARCH) /\n"
        "#deb [signed-by=/usr/share/keyrings/nvidia-container-toolkit-keyring.gpg] "
        "https://nvidia.github.io/libnvidia-container/experimental/deb/$(ARCH) /\n"
    )
    repository_commands = [
        line
        for line in pinned_setup().splitlines()
        if "tee /etc/apt/sources.list.d/" in line
    ]
    assert len(repository_commands) == 1
    command = repository_commands[0]
    if legacy_duplicate:
        # A real APT parser must reject the prior parallel source/keyring, even
        # though $(ARCH) and amd64 look different in the two source files.
        command = command.replace(
            "nvidia-container-toolkit-keyring.gpg", "adp-nvidia-container.gpg"
        )
        command = command.replace(
            "nvidia-container-toolkit.list", "adp-nvidia-container.list"
        )
    target = Path(shlex.split(command)[-2])
    assert target.parent == Path("/etc/apt/sources.list.d")
    # Execute only the public source-list write. No sudo, downloads, package
    # installation, system configuration or provider calls run in this test.
    command = command.replace(
        "sudo tee " + str(target), "tee " + shlex.quote(str(sources / target.name))
    )
    subprocess.run(
        ["bash", "-eu", "-c", command], check=True, capture_output=True, timeout=5
    )
    result = subprocess.run(
        [
            apt,
            "indextargets",
            "-o",
            "Dir::Etc::sourcelist=/dev/null",
            "-o",
            "Dir::Etc::sourceparts=" + str(sources),
            "-o",
            "Dir::State::lists=" + str(lists),
        ],
        capture_output=True,
        text=True,
        timeout=10,
    )
    if legacy_duplicate:
        assert result.returncode == 100
        assert "Conflicting values set for option Signed-By" in result.stderr
    else:
        assert result.returncode == 0, result.stderr
        assert list(sources.iterdir()) == [canonical]
        assert (
            canonical.read_text().count(
                "https://nvidia.github.io/libnvidia-container/stable/deb/amd64"
            )
            == 1
        )


def test_setup_keeps_verified_key_and_exact_package_versions():
    script = pinned_setup()
    key_check = "c880576d6cf75a48e5027a871bac70fd0421ab07d2b55f30877b21f1c87959c9 /tmp/adp-nvidia-key.asc | sha256sum -c -"
    install_key = "sudo gpg --batch --yes --dearmor -o /usr/share/keyrings/nvidia-container-toolkit-keyring.gpg /tmp/adp-nvidia-key.asc"
    assert (
        script.index(key_check)
        < script.index(install_key)
        < script.index("sudo apt-get update")
    )
    assert "adp-nvidia-container" not in script
    assert "wireguard-tools=1.0.20210914-1ubuntu4" in script
    for package in (
        "nvidia-container-toolkit",
        "nvidia-container-toolkit-base",
        "libnvidia-container1",
        "libnvidia-container-tools",
    ):
        assert package + "=1.20.2-1" in script
    assert "a" * 64 + " /tmp/adp-nodeadm | sha256sum -c -" in script
    assert (
        "sudo /usr/local/bin/nodeadm install 1.33 --credential-provider ssm" in script
    )
