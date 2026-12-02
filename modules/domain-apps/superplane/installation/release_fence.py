"""Retain a monotonic dev promotion and its checked stage receipts under the installer lock."""

import copy
import re
import subprocess

from .config import MODULE, Refusal, digest, require


class ReleaseFence:
    def __init__(self, installer):
        self.installer = installer
        self.key = f"{installer.env['environment']}/modules/superplane/dev-release.json"

    def exclusive(self):
        installer = self.installer
        retained = installer.receipt.get("remote_lock")
        require(
            isinstance(retained, dict)
            and retained.get("bucket") == installer.bucket
            and retained.get("key") == installer.lock_key
            and isinstance(retained.get("etag"), str),
            "Promotion requires the retained exclusive installation lock",
        )
        current, etag = installer.read_s3_json(installer.lock_key)
        require(
            etag == retained["etag"]
            and isinstance(current, dict)
            and current.get("installation_id") == installer.owner
            and current.get("run_id") == installer.run_id
            and current.get("nonce")
            == installer.receipt.get("lock_attempt", {}).get("value", {}).get("nonce"),
            "Promotion lock differs from the retained installation attempt",
        )

    def read(self):
        value, etag = self.installer.read_s3_json(self.key)
        if value is not None:
            require(
                isinstance(value, dict)
                and value.get("version") == 1
                and value.get("environment") == self.installer.env["environment"]
                and value.get("account_id") == self.installer.env["account_id"]
                and value.get("installation_id") == self.installer.owner
                and re.fullmatch(r"[a-f0-9]{40}", str(value.get("source_revision")))
                and re.fullmatch(r"[a-f0-9]{64}", str(value.get("release_id")))
                and isinstance(value.get("run_id"), str)
                and isinstance(value.get("images"), dict)
                and isinstance(value.get("completed"), list)
                and isinstance(etag, str)
                and etag,
                "Protected release fence is invalid or belongs to another target",
            )
        return value, etag

    def claim(self, selected):
        installer = self.installer
        self.exclusive()
        versioning = installer.json(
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
            versioning.get("Status") == "Enabled",
            "Promotion receipts require the protected bucket's enabled version history",
        )
        require(
            isinstance(selected, list)
            and selected
            and all(isinstance(item, str) and item for item in selected)
            and len(selected) == len(set(selected)),
            "Promotion selection is invalid",
        )
        source = installer.lock["source_revision"]
        require(
            isinstance(source, str) and re.fullmatch(r"[a-f0-9]{40}", source),
            "Promotion source revision is invalid",
        )
        current, etag = self.read()
        if current is not None:
            previous = current["source_revision"]
            require(
                previous != source
                or current["release_id"] == installer.release
                and current["run_id"] == installer.run_id,
                "Release already claimed; recover its original receipt, not a new run",
            )
            if previous != source:
                require(
                    current["run_id"] != installer.run_id,
                    "A promotion attempt cannot change its requested source",
                )
                require(
                    current.get("status") == "verified",
                    "Partial or failed promotion requires recovery before a newer release",
                )
                try:
                    ancestry = subprocess.run(
                        ["git", "merge-base", "--is-ancestor", previous, source],
                        cwd=MODULE.parents[2],
                        capture_output=True,
                        check=False,
                        timeout=30,
                    )
                except (OSError, subprocess.TimeoutExpired):
                    raise Refusal(
                        "Cannot establish promotion source ancestry"
                    ) from None
                require(
                    ancestry.returncode == 0,
                    "Older or unrelated release cannot replace the protected fence",
                )
                self.require_target_readiness(current)
        value = {
            "version": 1,
            "environment": installer.env["environment"],
            "account_id": installer.env["account_id"],
            "installation_id": installer.owner,
            "source_revision": source,
            "release_id": installer.release,
            "run_id": installer.run_id,
            "images": installer.lock["images"],
            "selected": selected,
            "completed": [],
            "status": "claimed",
        }
        if current is not None and current["run_id"] == installer.run_id:
            require(
                current["release_id"] == installer.release
                and current["selected"] == selected
                and current["images"] == value["images"],
                "Original promotion claim differs from the retained release",
            )
            installer.receipt["promotion"] = {
                "key": self.key,
                "etag": etag,
                "value": current,
            }
            installer.save()
            return current
        attempt = installer.receipt.get("promotion_attempt")
        require(
            attempt is None or attempt == {"key": self.key, "value": value},
            "Recover the original promotion attempt before changing the release",
        )
        installer.receipt["promotion_attempt"] = {"key": self.key, "value": value}
        installer.save()
        self.write(value, etag)
        return value

    def write(self, value, prior_etag):
        installer = self.installer
        from .runner import atomic

        path = installer.directory / "promotion.json"
        atomic(path, value)
        try:
            response = installer.aws(
                "s3api",
                "put-object",
                "--bucket",
                installer.bucket,
                "--key",
                self.key,
                "--expected-bucket-owner",
                installer.env["account_id"],
                "--body",
                str(path),
                *(
                    ["--if-match", prior_etag]
                    if prior_etag
                    else ["--if-none-match", "*"]
                ),
            )
            written = installer.json(response)
            written_etag = written.get("ETag")
            require(
                isinstance(written_etag, str)
                and written_etag
                and isinstance(written.get("VersionId"), str)
                and written["VersionId"],
                "Promotion versioned write unconfirmed",
            )
        except Exception:
            current, written_etag = self.read()
            require(
                current is not None and digest(current) == digest(value),
                "Promotion write outcome unknown; reconcile the original receipt",
            )
        current, etag = self.read()
        require(
            current is not None
            and digest(current) == digest(value)
            and etag == written_etag,
            "Promotion write was replaced before confirmation",
        )
        installer.receipt["promotion"] = {
            "key": self.key,
            "etag": etag,
            "value": copy.deepcopy(value),
        }
        installer.receipt.pop("promotion_attempt", None)
        installer.save()

    def guard(self):
        self.exclusive()
        recorded = self.installer.receipt.get("promotion")
        current, etag = self.read()
        require(
            isinstance(recorded, dict)
            and recorded.get("key") == self.key
            and recorded.get("etag") == etag
            and current == recorded.get("value")
            and current.get("run_id") == self.installer.run_id
            and current.get("source_revision") == self.installer.lock["source_revision"]
            and current.get("release_id") == self.installer.release
            and current.get("images") == self.installer.lock["images"],
            "Protected promotion changed; no release mutation is permitted",
        )

    def record(self):
        self.guard()
        installer = self.installer
        previous = installer.receipt["promotion"]
        value = copy.deepcopy(previous["value"])
        value["status"] = (
            "failed"
            if installer.receipt["status"] == "failed"
            else "domain-checked"
            if "verification" in installer.receipt["completed"]
            else "partial"
        )
        value["completed"] = [
            stage
            for stage in installer.receipt["completed"]
            if stage
            in {
                "migration",
                "skypilot-migration",
                "rollout",
                "private-verification",
                "verification",
            }
        ]
        for field in (
            "backup_evidence",
            "migration",
            "skypilot_migration",
            "schema_readback",
            "rollout_images",
            "private_verification",
            "verification",
            "delivery_receipt",
        ):
            if field in installer.receipt:
                value[field] = copy.deepcopy(installer.receipt[field])
        self.write(value, previous["etag"])

    def require_target_readiness(self, value):
        verification = value.get("verification")
        private = value.get("private_verification")
        require(
            isinstance(verification, dict)
            and verification.get("authenticated") is True
            and verification.get("release_id") == value["release_id"]
            and isinstance(verification.get("workspace_id"), str)
            and bool(verification["workspace_id"])
            and verification["workspace_id"] == self.installer.env.get("workspace_id")
            and verification.get("workspace_execution_ready") is True
            and isinstance(private, dict)
            and private.get("workspace_execution_ready") is True,
            "Release target/runtime readiness is incomplete; recover the original attempt",
        )
        from .runtime_readiness import require_evidence

        require_evidence(value, self.installer.env)

    def finalize(self, selected):
        self.guard()
        installer = self.installer
        current = installer.receipt["promotion"]["value"]
        required = ["rollout", "private-verification", "verification"]
        if "skypilot" in selected:
            required.insert(0, "skypilot-migration")
        if "api" in selected:
            required.insert(0, "migration")
        require(
            current.get("status") == "domain-checked"
            and current.get("selected") == selected
            and current.get("completed") == required
            and current.get("delivery_receipt")
            == installer.receipt.get("delivery_receipt")
            and isinstance(current.get("verification"), dict)
            and current["verification"].get("authenticated") is True
            and isinstance(current.get("private_verification"), dict)
            and (
                "skypilot" not in selected
                or current.get("skypilot_migration")
                == installer.receipt.get("skypilot_migration")
                and current.get("skypilot_migration", {}).get("version") == "0.14.3"
            )
            and (
                isinstance(current.get("migration"), dict)
                and current["migration"].get("schema")
                == installer.lock["schema"]["observed"]["head"]
                if "api" in selected
                else current.get("schema_readback")
                == installer.receipt.get("schema_readback")
            ),
            "Protected release has not completed compatible authenticated checks",
        )
        self.require_target_readiness(current)
        self.write(
            {**current, "status": "verified"}, installer.receipt["promotion"]["etag"]
        )
        installer.receipt["status"] = "installed-and-verified"
        installer.save()

    def replay_verified(self, selected, delivery):
        installer = self.installer
        versioning = installer.json(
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
            versioning.get("Status") == "Enabled",
            "Promotion replay requires protected version history",
        )
        current, etag = self.read()
        require(
            current is not None
            and current.get("status") == "verified"
            and current.get("source_revision") == installer.lock["source_revision"]
            and current.get("release_id") == installer.release
            and current.get("images") == installer.lock["images"]
            and current.get("selected") == selected
            and current.get("delivery_receipt") == delivery
            and isinstance(current.get("verification"), dict)
            and current["verification"].get("authenticated") is True
            and isinstance(current.get("private_verification"), dict)
            and current.get("completed")
            == (["migration"] if "api" in selected else [])
            + (["skypilot-migration"] if "skypilot" in selected else [])
            + ["rollout", "private-verification", "verification"]
            and (
                "skypilot" not in selected
                or isinstance(current.get("skypilot_migration"), dict)
                and current["skypilot_migration"].get("version") == "0.14.3"
                and current["skypilot_migration"].get("candidate")
                == self.installer.lock["image_sources"]["skypilot-api"]["registry"]
                + "/"
                + self.installer.lock["image_sources"]["skypilot-api"]["repository"]
                + "@"
                + self.installer.lock["images"]["skypilot-api"]
            )
            and (
                isinstance(current.get("migration"), dict)
                and current["migration"].get("schema")
                == installer.lock["schema"]["observed"]["head"]
                if "api" in selected
                else current.get("schema_readback")
                == {
                    "revision": installer.lock["schema"]["observed"]["head"],
                    "schema": installer.env["database"]["schema"],
                    "database": installer.env["database"]["database"],
                }
            ),
            "No matching finalized release exists; recover the original attempt",
        )
        self.require_target_readiness(current)
        lock, _ = installer.read_s3_json(installer.lock_key)
        require(
            lock is None,
            "Finalized release retains an installation lock; recover the original attempt",
        )
        latest, latest_etag = self.read()
        require(
            latest == current and latest_etag == etag,
            "Protected promotion changed during replay",
        )
        return current
