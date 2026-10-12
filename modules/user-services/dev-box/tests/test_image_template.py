"""Offline checks for an explicitly admitted, immutable Dev Box image."""

import importlib.util
from pathlib import Path

import pytest

IMAGE_DIR = Path(__file__).resolve().parents[1] / "image"
SPEC = importlib.util.spec_from_file_location("dev_box_image_template", IMAGE_DIR / "render_template.py")
MODULE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MODULE)


@pytest.fixture
def inputs():
    template = {"name": "assistant", "profile": "crew", "revision": "r1", "approved": True,
                "instance_size": "t3.small", "disk_gb": 40, "image_ref": "ami-1234567890abcdef0"}
    policy = {"allowed_sizes": ["t3.small"], "max_disk_gb": 64}
    image = {"image_id": "ami-1234567890abcdef0", "image_revision": "base-v1", "source_revision": "a" * 40}
    return template, policy, image


def test_renders_approved_versioned_template(inputs):
    template, policy, image = inputs
    assert MODULE.render_template(template, policy, image) == {
        "name": "assistant", "profile": "crew", "template_revision": "r1",
        "instance_size": "t3.small", "disk_gb": 40, **image,
    }


@pytest.mark.parametrize("changes", [
    {"approved": False}, {"instance_size": "m7i.48xlarge"}, {"disk_gb": 65},
    {"image_ref": "ami-11111111111111111"}, {"image_ref": None}, {"revision": "../../bad"},
])
def test_rejects_unapproved_or_unbounded_template(inputs, changes):
    template, policy, image = inputs
    template.update(changes)
    with pytest.raises(ValueError):
        MODULE.render_template(template, policy, image)


def test_base_image_is_pinned_private_encrypted_and_has_no_provisioner():
    source = (IMAGE_DIR / "base.pkr.hcl").read_text()
    for required in ("source_ami", '"session_manager"',
                     "associate_public_ip_address = false", "encrypt_boot", "kms_key_id",
                     "source_revision", 'post-processor "manifest"'):
        assert required in source
    assert 'provisioner "shell"' not in source
    assert "user_data" not in source


@pytest.mark.parametrize("injected", [
    {"user_data": "owner token"},
    {"credentials": {"secret_access_key": "example"}},
    {"owner_workspace": "/home/owner"},
])
def test_rejects_secret_or_owner_data_in_image_metadata(inputs, injected):
    template, policy, image = inputs
    image.update(injected)
    with pytest.raises(ValueError, match="user data or credentials"):
        MODULE.render_template(template, policy, image)


def test_guest_does_not_receive_broad_cloud_or_network_grants():
    infrastructure = (IMAGE_DIR.parent / "infra" / "main.tf").read_text()
    base_image = (IMAGE_DIR / "base.pkr.hcl").read_text()
    for forbidden in ('"0.0.0.0/0"', '"::/0"', '"bedrock:', '"ec2:*"', '"ssm:*"', 'user_data'):
        assert forbidden not in infrastructure
        assert forbidden not in base_image
    assert 'role       = aws_iam_role.guest.name' in infrastructure
    assert 'policy_arn = "arn:aws:iam::aws:policy/AmazonSSMManagedInstanceCore"' in infrastructure
