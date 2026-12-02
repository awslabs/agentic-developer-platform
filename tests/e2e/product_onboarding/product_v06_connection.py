"""Observe and temporarily withdraw one explicitly configured test connection.

The account owner provisions the role once using the connection's generated
trust. Regression never creates/deletes a connection, writes IAM, or copies a
verification verdict. Its ordinary owner uses the existing metadata/verify APIs;
the existing fixture lease retains restoration intent across interruptions.
"""

from copy import deepcopy
from datetime import datetime, timezone
import re
from urllib.parse import parse_qs, quote, urlsplit

from tests.e2e.product_onboarding.product_v06_live import api_json

CONFIG_KEYS = {"connection_id", "account_id", "role_arn", "region", "label", "owner_id"}
STABLE_KEYS = ("id", "service", "credential_type", "label", "scope", "strict", "agent_consent", "expires_at", "created_at")
VERDICT_KEYS = {"status", "verified_at", "routing_capable", "routing_reason"}


def configuration(provider):
    value = getattr(provider, "source_status_connection", None)
    if not isinstance(value, dict) or set(value) != CONFIG_KEYS:
        raise ValueError("V06 requires a dedicated source_status_connection in protected fixture configuration")
    if (not all(isinstance(item, str) and item for item in value.values())
            or not re.fullmatch(r"[A-Za-z0-9_-]{1,36}", value["connection_id"])
            or not re.fullmatch(r"[0-9]{12}", value["account_id"])
            or not re.fullmatch(r"[a-z]{2}(?:-[a-z]+)+-[0-9]", value["region"])
            or not re.fullmatch(r"eval-product-v06-[A-Za-z0-9-]{1,44}", value["label"])
            or value["owner_id"] != provider.binding["actor_id"]
            or value["role_arn"] != f"arn:aws:iam::{value['account_id']}:role/ADP-Agent-{value['label']}"):
        raise ValueError("V06 connection must name the dedicated owner's exact account, role and fixture label")
    return deepcopy(value)


def stable(value):
    return {**{key: value.get(key) for key in STABLE_KEYS},
            "scopes": {key: item for key, item in (value.get("scopes") or {}).items() if key not in VERDICT_KEYS}}


class SourceConnection:
    def __init__(self, provider, *, aws=None):
        import boto3

        self.provider = provider
        self.config = configuration(provider)
        self.aws = aws or boto3.Session(region_name=self.config["region"])
        self.assumed = None
        self.expires_at = 0
        self.credentials_url = provider.base_url + "/api/auth/credentials"
        self.identifier = quote(self.config["connection_id"], safe="")

    def metadata(self, *, verified=False):
        items = api_json(self.provider.request, self.provider.owner, "get", self.credentials_url + "?scope=user")
        if (not isinstance(items, list) or len(items) > 200
                or len({item.get("id") for item in items if isinstance(item, dict)}) != len(items)):
            raise ValueError("V06 personal connection inventory is incomplete")
        matches = [item for item in items if item.get("id") == self.config["connection_id"]]
        if len(matches) != 1:
            raise ValueError("V06 dedicated connection is absent from its ordinary owner's inventory")
        value = matches[0]
        if (any(value.get(key) != expected for key, expected in {
                "scope": "user", "service": "aws", "credential_type": "aws_role", "label": self.config["label"],
            }.items()) or not isinstance(value.get("strict"), bool)
                or value.get("scopes", {}).get("account_id") != self.config["account_id"]
                or value.get("scopes", {}).get("role_arn") != self.config["role_arn"]
                or value.get("scopes", {}).get("source") == "imported_role"
                or value.get("expires_at") is not None):
            raise ValueError("V06 cannot withdraw a shared, expired or differently bound connection")
        if verified and (value.get("scopes", {}).get("status") != "verified" or not value["scopes"].get("verified_at")):
            raise ValueError("V06 connection has no current verified trust; complete its real setup first")
        return value

    def journal(self):
        value = self.provider.state.document.get("source_connection")
        if value is not None and (value.get("config") != self.config
                or value.get("run_id") != self.provider.run_id
                or value.get("tenant_id") != self.provider.binding["tenant_id"]):
            raise ValueError("V06 restoration belongs to a different connection or fixture")
        return deepcopy(value)

    def save(self, value):
        self.provider.state.save({**self.provider.state.document, "source_connection": deepcopy(value)})

    def prepare(self):
        if self.journal() is not None:
            raise ValueError("Recover the existing V06 source connection intent before another status run")
        value = self.metadata(verified=True)
        self.save({"config": self.config, "run_id": self.provider.run_id,
                   "tenant_id": self.provider.binding["tenant_id"], "baseline": stable(value),
                   "restore_required": False, "observations": []})

    def restrict(self, phase):
        if phase not in ("unavailable", "revoked"):
            raise ValueError("Unknown source verification withdrawal phase")
        journal = self.journal()
        if journal is None:
            raise ValueError("V06 withdrawal has no durable fixture intent")
        before = self.metadata()
        if stable(before) != journal["baseline"]:
            raise ValueError("V06 connection changed outside the fixture; refusing metadata write")
        revision = before.get("updated_at") or before.get("created_at")
        if not isinstance(revision, str) or not revision:
            raise ValueError("V06 metadata cannot be conditionally updated")
        journal["restore_required"] = True
        self.save(journal)
        # Even an unchanged strict value invalidates the saved AWS verification.
        # Visibility, connection material and the provider role remain intact.
        api_json(self.provider.request, self.provider.owner, "patch",
                 self.credentials_url + "/" + self.identifier,
                 body={"strict": before["strict"], "expected_revision": revision})
        after = self.metadata()
        if (stable(after) != journal["baseline"] or after["scopes"].get("status") != "pending"
                or after["scopes"].get("verified_at") is not None):
            raise AssertionError("V06 did not withdraw verification without changing the source")
        journal["observations"].append({"phase": phase, "metadata": after})
        self.save(journal)
        return after

    def restore(self):
        journal = self.journal()
        if journal is None or not journal["restore_required"]:
            return None
        if stable(self.metadata()) != journal["baseline"]:
            raise ValueError("V06 connection changed outside the fixture; restoration requires reconciliation")
        result = api_json(self.provider.request, self.provider.owner, "post",
                          self.credentials_url + "/aws/verify",
                          body={"credential_id": self.config["connection_id"], "fresh": True})
        if result.get("status") != "verified":
            raise AssertionError("V06 real AWS trust verification did not restore the connection")
        restored = self.metadata(verified=True)
        if stable(restored) != journal["baseline"]:
            raise AssertionError("V06 restoration changed the dedicated connection")
        journal["observations"].append({"phase": "restored", "metadata": restored, "verification": result})
        journal["restore_required"] = False
        self.save(journal)
        return restored

    def identity(self):
        """Read STS directly under the selected role, independently of ADP's verdict."""
        import boto3

        if self.assumed is None or datetime.now(timezone.utc).timestamp() >= self.expires_at - 60:
            # Setup carries only this owner's generated ExternalId; no provider
            # credentials or signed setup URL are copied into evidence/state.
            setup = api_json(self.provider.request, self.provider.owner, "get",
                             self.credentials_url + "/aws/" + self.identifier + "/setup")
            if any(setup.get(key) != self.config[key] for key in ("account_id", "role_arn", "region")) or setup.get("credential_id") != self.config["connection_id"]:
                raise ValueError("V06 setup differs from the selected source")
            fragment = urlsplit(setup.get("launch_url", "")).fragment
            parameters = parse_qs(fragment.partition("?")[2])
            external_id = parameters.get("param_ExternalId", [])
            if (len(external_id) != 1 or not re.fullmatch(r"[a-f0-9-]{36}", external_id[0])
                    or parameters.get("param_UserSessionTag") != [self.config["owner_id"]]):
                raise ValueError("V06 setup has no owner-bound generated trust identifier")
            role = self.aws.client("sts").assume_role(
                RoleArn=self.config["role_arn"], RoleSessionName=self.provider.run_id,
                ExternalId=external_id[0], DurationSeconds=3600,
                Tags=[{"Key": "adp:user_id", "Value": self.config["owner_id"]}],
            )
            credentials = role["Credentials"]
            self.expires_at = credentials["Expiration"].timestamp()
            self.assumed = boto3.Session(
                aws_access_key_id=credentials["AccessKeyId"], aws_secret_access_key=credentials["SecretAccessKey"],
                aws_session_token=credentials["SessionToken"], region_name=self.config["region"],
            )
        result = self.assumed.client("sts").get_caller_identity()
        expected = f"arn:aws:sts::{self.config['account_id']}:assumed-role/{self.config['role_arn'].rsplit('/', 1)[-1]}/{self.provider.run_id}"
        if result.get("Account") != self.config["account_id"] or result.get("Arn") != expected:
            raise ValueError("V06 independent STS identity differs from the selected source")
        return result

    def environment(self, environ):
        return {**environ, "PRODUCT_V06_ENVIRONMENT_ACCOUNT_ID": self.config["account_id"],
                "PRODUCT_V06_ENVIRONMENT_REGION": self.config["region"],
                "PRODUCT_V06_ENVIRONMENT_ROLE_REF": self.config["role_arn"],
                "PRODUCT_V06_STATUS_WAIT_SECONDS": environ.get("PRODUCT_V06_STATUS_WAIT_SECONDS", "1200")}


def restore_pending(provider):
    if provider.state.document.get("source_connection", {}).get("restore_required"):
        return SourceConnection(provider).restore()
    return None
