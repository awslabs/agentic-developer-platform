packer {
  required_plugins {
    amazon = {
      version = "= 1.3.10"
      source  = "github.com/hashicorp/amazon"
    }
  }
}

variable "source_ami" {
  type = string
  validation {
    condition     = can(regex("^ami-[0-9a-f]{8,17}$", var.source_ami))
    error_message = "Pin an approved Linux base AMI ID."
  }
}

variable "source_revision" {
  type = string
  validation {
    condition     = can(regex("^[0-9a-f]{40}$", var.source_revision))
    error_message = "Pin a full source commit."
  }
}

variable "image_revision" { type = string }
variable "guest_source_sha256" {
  type = string
  validation {
    condition     = can(regex("^[0-9a-f]{64}$", var.guest_source_sha256))
    error_message = "Supply the verified complete guest source fingerprint."
  }
}
variable "region" { type = string }
variable "subnet_id" { type = string }
variable "build_instance_profile" { type = string }
variable "kms_key_id" { type = string }
variable "security_group_id" {
  description = "Exact platform builder security group; the image build does not create network rules."
  type        = string
  validation {
    condition     = can(regex("^sg-[0-9a-f]{8,17}$", var.security_group_id))
    error_message = "Supply the platform image builder security group."
  }
}
variable "environment" {
  type = string
  validation {
    condition     = can(regex("^[a-z][a-z0-9-]{0,31}$", var.environment))
    error_message = "Supply the platform environment name."
  }
}
variable "build_caller" {
  description = "STS UserId of the current build role session; IAM compares it to aws:userid."
  type        = string
}
variable "source_root_device_name" {
  description = "RootDeviceName read from the exact source AMI before this build."
  type        = string
  validation {
    condition     = can(regex("^/dev/[A-Za-z0-9]+$", var.source_root_device_name))
    error_message = "Supply the root device name from the selected source AMI."
  }
}

locals {
  builder_tags = {
    "adp:component"      = "dev-box"
    "adp:environment"    = var.environment
    "adp:image-builder"  = "adp-${var.environment}-dev-box-image"
    "adp:builder-caller" = var.build_caller
  }
}

source "amazon-ebs" "dev_box" {
  source_ami                   = var.source_ami
  instance_type               = "t3.small"
  region                      = var.region
  subnet_id                   = var.subnet_id
  associate_public_ip_address = false
  # The platform account enforces IMDSv2 (httpTokensEnforced); the build instance and
  # the resulting AMI both require session tokens, which the guest controller expects.
  imds_support = "v2.0"
  metadata_options {
    http_endpoint               = "enabled"
    http_tokens                 = "required"
    http_put_response_hop_limit = 1
  }
  ssh_interface               = "session_manager"
  ssh_username                = "ec2-user"
  iam_instance_profile        = var.build_instance_profile
  security_group_ids          = [var.security_group_id]
  # Encrypt at launch and preserve it in CreateImage. Top-level encrypt_boot
  # forces CopyImage in Amazon plugin 1.3.10, without atomic snapshot tags.
  launch_block_device_mappings {
    device_name           = var.source_root_device_name
    encrypted             = true
    kms_key_id            = var.kms_key_id
    delete_on_termination = true
  }
  # Packer applies these in CreateKeyPair, RunInstances (including ENI/volume),
  # and CreateImage (including snapshots), before any cleanup can be required.
  run_tags        = local.builder_tags
  run_volume_tags = local.builder_tags
  snapshot_tags   = local.builder_tags
  ami_name                    = "adp-dev-box-${var.image_revision}-${var.source_revision}"
  ami_description             = "Clean Dev Box Linux base, source ${var.source_revision}"
  tags = merge(local.builder_tags, {
    "adp:component"       = "dev-box"
    "adp:source-revision" = var.source_revision
    "adp:image-revision"  = var.image_revision
    "adp:guest-source-sha256" = var.guest_source_sha256
  })
}

build {
  sources = ["source.amazon-ebs.dev_box"]
  provisioner "file" {
    source      = "${path.root}/prepare_ssh.sh"
    destination = "/tmp/adp-prepare-ssh.sh"
  }
  provisioner "file" {
    source      = "${path.root}/prepare_shell.sh"
    destination = "/tmp/adp-prepare-shell.sh"
  }
  provisioner "file" {
    source      = "${path.root}/publish_shell_model.py"
    destination = "/tmp/adp-publish-shell-model.py"
  }
  provisioner "shell" {
    inline = [
      "sudo cloud-init status --wait",
      "sudo bash /tmp/adp-prepare-ssh.sh",
      "sudo install -d -m 0755 -o root -g root /opt/adp/crew",
      "sudo install -m 0700 -o root -g root /tmp/adp-publish-shell-model.py /opt/adp/crew/publish_shell_model.py",
      "sudo bash /tmp/adp-prepare-shell.sh",
      "rm -f /tmp/adp-prepare-ssh.sh /tmp/adp-prepare-shell.sh /tmp/adp-publish-shell-model.py",
    ]
  }
  # The initial Packer connection used the distribution's running sshd. Prove
  # the baked loopback/auth configuration through a new connection after boot,
  # using Packer's same EC2 launch key and Session Manager transport.
  provisioner "shell" {
    expect_disconnect = true
    inline = [
      "umask 077; cat /proc/sys/kernel/random/boot_id > /var/tmp/adp-image-pre-reboot-id",
      "sudo reboot",
    ]
  }
  provisioner "shell" {
    pause_before   = "10s"
    inline_shebang = "/bin/sh -eu"
    inline = [
      "image_boot_id=$(cat /proc/sys/kernel/random/boot_id)",
      "image_previous_boot_id=$(cat /var/tmp/adp-image-pre-reboot-id)",
      "test -n \"$image_boot_id\"",
      "test -n \"$image_previous_boot_id\"",
      "test \"$image_boot_id\" != \"$image_previous_boot_id\"",
      "rm -f /var/tmp/adp-image-pre-reboot-id",
      "sudo cloud-init status --wait",
      "sudo /usr/sbin/sshd -t",
      "echo 'Hardened SSH reboot and reconnect verified'",
    ]
  }
  # AL2023 /tmp is tmpfs: upload the finalizer only after the reboot.
  provisioner "file" {
    source      = "${path.root}/seal_image.py"
    destination = "/tmp/adp-seal-image.py"
  }
  provisioner "shell" {
    inline = [
      # This is the last guest work; do not reboot after clearing launch keys.
      "sudo python3 /tmp/adp-seal-image.py",
      "sudo rm -f /tmp/adp-seal-image.py",
    ]
  }
  post-processor "manifest" {
    output = "image-manifest.json"
  }
}
