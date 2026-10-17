packer {
  required_plugins {
    amazon = {
      version = "~> 1.3"
      source  = "github.com/hashicorp/amazon"
    }
  }
}

variable "source_ami" {
  type = string
  validation {
    condition     = can(regex("^ami-[0-9a-f]{8,17}$", var.source_ami))
    error_message = "Pin the approved private Dev Box base image."
  }
}

variable "source_revision" {
  type = string
  validation {
    condition     = can(regex("^[0-9a-f]{40}$", var.source_revision))
    error_message = "Pin the full source commit."
  }
}

variable "image_revision" {
  type = string
  validation {
    condition     = can(regex("^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$", var.image_revision))
    error_message = "Pin a versioned Crew image revision."
  }
}

variable "profile_revision" {
  type = string
  validation {
    condition     = can(regex("^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$", var.profile_revision))
    error_message = "Pin the approved Crew profile."
  }
}

variable "crew_bundle_path" { type = string }
variable "crew_manifest_path" { type = string }
variable "region" { type = string }
variable "subnet_id" { type = string }
variable "build_instance_profile" { type = string }
variable "kms_key_id" { type = string }
variable "security_group_id" {
  description = "Security group for the temporary build instance; empty lets Packer create one. The self-managed build passes the module's SSM-only builder group."
  type        = string
  default     = ""
}

source "amazon-ebs" "crew" {
  source_ami                  = var.source_ami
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
  security_group_ids          = var.security_group_id == "" ? null : [var.security_group_id]
  encrypt_boot                = true
  kms_key_id                  = var.kms_key_id
  ami_name                    = "adp-crew-${var.image_revision}-${var.source_revision}"
  ami_description             = "Pinned Crew profile on approved private Dev Box base"
  tags = {
    "adp:component"        = "dev-box"
    "adp:source-revision"  = var.source_revision
    "adp:image-revision"   = var.image_revision
    "adp:profile-revision" = var.profile_revision
  }
}

build {
  sources = ["source.amazon-ebs.crew"]

  provisioner "file" {
    source      = "${path.root}/install_crew.py"
    destination = "/tmp/adp-install-crew.py"
  }

  provisioner "file" {
    source      = "${path.root}/write_enrollment.py"
    destination = "/tmp/adp-write-enrollment.py"
  }

  provisioner "file" {
    source      = "${path.root}/write_host_certificate.py"
    destination = "/tmp/adp-write-host-certificate.py"
  }

  provisioner "file" {
    source      = "${path.root}/verify_crew_ready.py"
    destination = "/tmp/adp-verify-crew-ready.py"
  }

  provisioner "file" {
    source      = "${path.root}/renew_crew_host.py"
    destination = "/tmp/adp-renew-crew-host.py"
  }

  provisioner "file" {
    source      = "${path.root}/restore_crew_host.py"
    destination = "/tmp/adp-restore-crew-host.py"
  }

  provisioner "file" {
    source      = "${path.root}/../../../agent-factory/agent/scripts/crew_checkpoint.py"
    destination = "/tmp/adp-crew-checkpoint.py"
  }

  provisioner "file" {
    source      = var.crew_manifest_path
    destination = "/tmp/adp-crew-profile.json"
  }

  provisioner "file" {
    source      = var.crew_bundle_path
    destination = "/tmp/adp-crew.tar.gz"
  }

  provisioner "shell" {
    inline = [
      "sudo python3 /tmp/adp-install-crew.py --manifest /tmp/adp-crew-profile.json --bundle /tmp/adp-crew.tar.gz --expected-source-revision ${var.source_revision} --expected-profile-revision ${var.profile_revision}",
      "openssl version >/dev/null",
      "sudo install -m 0700 -o root -g root /tmp/adp-write-enrollment.py /opt/adp/crew/write_enrollment.py",
      "sudo install -m 0700 -o root -g root /tmp/adp-write-host-certificate.py /opt/adp/crew/write_host_certificate.py",
      "sudo install -m 0700 -o root -g root /tmp/adp-verify-crew-ready.py /opt/adp/crew/verify_crew_ready.py",
      "sudo install -m 0700 -o root -g root /tmp/adp-restore-crew-host.py /opt/adp/crew/restore_crew_host.py",
      "sudo install -m 0700 -o root -g root /tmp/adp-renew-crew-host.py /opt/adp/crew/renew_crew_host.py",
      "sudo install -m 0600 -o root -g root /tmp/adp-crew-checkpoint.py /opt/adp/crew/crew_checkpoint.py",
      "sudo unlink /tmp/adp-install-crew.py",
      "sudo unlink /tmp/adp-write-enrollment.py",
      "sudo unlink /tmp/adp-write-host-certificate.py",
      "sudo unlink /tmp/adp-verify-crew-ready.py",
      "sudo unlink /tmp/adp-restore-crew-host.py",
      "sudo unlink /tmp/adp-renew-crew-host.py",
      "sudo unlink /tmp/adp-crew-checkpoint.py",
      "sudo unlink /tmp/adp-crew-profile.json",
      "sudo unlink /tmp/adp-crew.tar.gz"
    ]
  }

  post-processor "manifest" {
    output = "crew-image-manifest.json"
  }
}
