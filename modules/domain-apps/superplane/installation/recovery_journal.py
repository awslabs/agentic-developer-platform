"""Conditionally retain the original installer receipt outside the runner."""

import re
import uuid

from .config import digest, require


class RecoveryJournal:
    def __init__(self, installer, run_id):
        require(re.fullmatch(r"[a-f0-9]{16}", run_id), "Invalid recovery run identity")
        self.installer = installer
        self.key = (
            f"{installer.env['environment']}/modules/superplane/recovery/"
            f"{installer.release}/{run_id}.json"
        )
        self.etag = None

    def versioning(self):
        installer = self.installer
        installer.verify_deployment_identity()
        result = installer.json(
            installer.aws(
                "s3api",
                "get-bucket-versioning",
                "--bucket",
                installer.bucket,
                "--expected-bucket-owner",
                installer.env["account_id"],
            )
        )
        require(
            result.get("Status") == "Enabled",
            "Recovery requires protected version history",
        )

    def save(self):
        installer = self.installer
        try:
            response = installer.json(
                installer.aws(
                    "s3api",
                    "put-object",
                    "--bucket",
                    installer.bucket,
                    "--key",
                    self.key,
                    "--expected-bucket-owner",
                    installer.env["account_id"],
                    "--body",
                    str(installer.receipt_path),
                    *(
                        ["--if-match", self.etag]
                        if self.etag
                        else ["--if-none-match", "*"]
                    ),
                )
            )
            require(
                response.get("VersionId") and response.get("ETag"),
                "Recovery write is not versioned",
            )
            written_etag = response["ETag"]
        except Exception:
            current, written_etag = installer.read_s3_json(self.key)
            require(
                current is not None and digest(current) == digest(installer.receipt),
                "Recovery write outcome unknown; retain the original attempt",
            )
        current, etag = installer.read_s3_json(self.key)
        require(
            etag == written_etag and current == installer.receipt,
            "Recovery journal changed before confirmation",
        )
        self.etag = etag

    def restore(self, confirmed_stopped):
        installer = self.installer
        self.versioning()
        previous, self.etag = installer.read_s3_json(self.key)
        require(
            isinstance(previous, dict)
            and previous.get("run_id") == confirmed_stopped
            and self.key.endswith(f"/{confirmed_stopped}.json"),
            "Recovery requires the exact original run confirmed stopped",
        )
        installer.resume(previous)
        installer.recovery_journal = self
        installer.receipt["recovery_attempt"] = uuid.uuid4().hex
        installer.save()


def retain(installer):
    journal = RecoveryJournal(installer, installer.run_id)
    journal.versioning()
    installer.recovery_journal = journal
    installer.save()
