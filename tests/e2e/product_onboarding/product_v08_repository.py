"""Durable recovery of a repository created by the served Product UI.

The browser records its preview and confirmation intent before dispatch. A lost
confirmation is resolved through the saved preview's operation link, never by
starting another creation. Cleanup requires a terminal operation and matches
both GitHub's native ID and the operation marker before deleting the owned repo.
Provider access and Product retirement remain separate fixture responsibilities.
"""

from copy import deepcopy
import hashlib
import json
import re
from urllib.parse import quote

from tests.e2e.cli_uplift.operation_keys import project_operation_key
from tests.e2e.product_onboarding.product_v06_live import api_json
from tests.e2e.product_onboarding.product_v07_live import scope_url


def fingerprint(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def durable_observer(provider, case):
    def record(name, value):
        document = deepcopy(provider.state.document)
        observations = document["cases"][case].setdefault("repository_observations", [])
        if len(observations) >= 100:
            raise ValueError("Repository fixture observations exceeded their bound")
        observations.append({"kind": name, "observed": deepcopy(value)})
        provider.state.save(document)
        return f"s3://{provider.state.bucket}/{provider.state.key}#cases/{case}/repository_observations/{len(observations) - 1}"

    return record


def recover_owned_repository(provider, case):
    from tests.e2e.product_onboarding.product_v08_github import configured_transport

    journal = provider.state.document["cases"][case]["repository_recovery"]
    github, installation, template, connection_id = configured_transport()
    if (str(installation["id"]) != journal["installation_id"] or template != journal["template"]
            or connection_id != journal["plan"]["connection_ref"]["id"]):
        raise ValueError("Repository recovery configuration differs from the original owned intent")
    fixture = {**provider.binding, "product_id": journal["product_id"], "project_id": journal["project_id"], "owner": provider.owner}
    return RepositoryRecovery(provider, case, fixture, github, durable_observer(provider, case))


class RepositoryRecovery:
    """Own only the provider effect of one persisted Product confirmation.

    ``github`` performs authenticated GitHub requests and returns (status, JSON).
    It must not follow redirects or record credentials. ``artifact`` persists
    observations in the fixture's private evidence directory.
    """

    def __init__(self, provider, case, fixture, github, artifact):
        self.provider, self.case, self.fixture = provider, case, fixture
        self.github, self.artifact = github, artifact

    def load(self):
        value = deepcopy(self.provider.state.document["cases"][self.case]["repository_recovery"])
        if any(value.get(key) != self.fixture.get(key) for key in
               ("run_id", "tenant_id", "actor_id", "product_id", "project_id")):
            raise ValueError("Repository journal differs from its Product ownership")
        manifest = self.provider.state.document["cases"][self.case].get("manifest") or {}
        if any(manifest.get(key) != value[key] for key in ("product_id", "project_id", "actor_id", "run_id")):
            raise ValueError("Repository journal differs from the durable create receipt")
        return value

    def save(self, journal):
        value = deepcopy(self.provider.state.document)
        value["cases"][self.case]["repository_recovery"] = deepcopy(journal)
        self.provider.state.save(value)

    def provider_read(self, path, *, absent=False):
        status, payload = self.github("GET", path)
        if status == 404 and absent:
            return None
        if status != 200 or not isinstance(payload, dict):
            raise RuntimeError(f"Independent repository observation returned HTTP {status}")
        return payload

    @staticmethod
    def target(journal):
        return "/repos/" + quote(journal["owner_login"], safe="") + "/" + quote(journal["plan"]["name"], safe="")

    def prepare(self, session, plan, *, owner_login, installation_id, template_snapshot, expected_protections):
        if self.provider.state.document["cases"][self.case].get("repository_recovery"):
            raise ValueError("Recover the existing repository intent before preparing another")
        if (session.get("tenant_id") != self.fixture["tenant_id"] or session.get("state") != "open"
                or not session.get("id") or not isinstance(session.get("revision"), int)
                or not re.fullmatch(r"[A-Za-z0-9-]{1,39}", owner_login)
                or not re.fullmatch(r"[1-9][0-9]*", installation_id)
                or not re.fullmatch(r"eval-product-[a-z0-9-]+", plan.get("name", ""))
                or self.fixture["run_id"] not in plan["name"]
                or plan.get("visibility") != "private" or plan.get("confirmed") is not False
                or plan.get("connection_ref", {}).get("kind") != "github_installation"
                or not plan["connection_ref"].get("id")
                or not isinstance(expected_protections, dict) or not expected_protections):
            raise ValueError("Repository fixture needs its own private plan and open Product session")
        for name, record_type in (("template_ref", "repository"), ("protections_ref", "repository_protections")):
            reference = plan.get(name, {})
            if (any(reference.get(key) != self.fixture[key] for key in ("tenant_id", "project_id"))
                    or reference.get("source_connection_id") != plan["connection_ref"]["id"]
                    or reference.get("record_type") != record_type
                    or str(template_snapshot.get("id")) != reference.get("record_id")
                    or not reference.get("record_revision")):
                raise ValueError("Repository plan does not name the observed scoped template")
        if (template_snapshot.get("is_template") is not True
                or str(template_snapshot.get("owner", {}).get("id")) != plan.get("owner_native_id")
                or template_snapshot.get("owner", {}).get("login") != owner_login
                or fingerprint(expected_protections) != plan["protections_ref"]["record_revision"]):
            raise ValueError("Repository template or protections differ from the pinned plan")
        journal = {
            **{key: self.fixture[key] for key in ("run_id", "tenant_id", "actor_id", "product_id", "project_id")},
            "session_id": session["id"], "revision": session["revision"], "plan": deepcopy(plan),
            "owner_login": owner_login, "installation_id": installation_id, "template": deepcopy(template_snapshot),
            "expected_protections": deepcopy(expected_protections), "confirmation_requested": False,
            "delete_requested": False, "cleanup_pending": True,
        }
        # A denied/not-found read of an existing template cannot prove that an
        # owned name is unused. Recheck known access around every absence read.
        self.check_template(journal)
        if self.provider_read(self.target(journal), absent=True) is not None:
            raise ValueError("Repository name already exists; no fixture intent was recorded")
        self.check_template(journal)
        self.save(journal)
        return journal

    def check_template(self, journal):
        installation = self.provider_read("/app/installations/" + journal["installation_id"])
        if (str(installation.get("id")) != journal["installation_id"]
                or str(installation.get("account", {}).get("id")) != journal["plan"]["owner_native_id"]
                or installation.get("repository_selection") != "all"
                or installation.get("permissions", {}).get("administration") != "write"
                or installation.get("permissions", {}).get("contents") != "write"):
            raise ValueError("Repository installation authority changed; absence cannot be verified")
        observed = self.provider_read("/repositories/" + str(journal["template"]["id"]))
        if observed != journal["template"]:
            raise ValueError("Shared template or provider access changed during repository verification")

    def record(self, stage, value):
        journal = self.load()
        if journal.get("cleanup_pending") is not True:
            raise ValueError("Repository intent is already retired")
        if stage == "preview":
            preview, key = value.get("preview", {}), value.get("key")
            if (not preview.get("id") or preview.get("revision") != journal["revision"]
                    or preview.get("repository_plan") != journal["plan"]
                    or not isinstance(key, str) or not re.fullmatch(r"[A-Za-z0-9_-]{16,128}", key)
                    or journal.get("preview") not in (None, value)):
                raise ValueError("Browser preview differs from the owned repository intent")
            journal["preview"] = deepcopy(value)
        elif stage == "confirmation_requested":
            expected = {"target": "repository_create", "action": "create_repository",
                        "preview_id": journal.get("preview", {}).get("preview", {}).get("id"),
                        "repository_plan": {**journal["plan"], "confirmed": True}}
            key = value.get("key")
            if (not expected["preview_id"] or value.get("request") != expected
                    or not isinstance(key, str) or not re.fullmatch(r"[A-Za-z0-9_-]{16,128}", key)
                    or key == journal["preview"]["key"]
                    or journal.get("confirmation") not in (None, value)):
                raise ValueError("Browser confirmation differs from its saved preview")
            journal.update(confirmation_requested=True, confirmation=deepcopy(value))
        elif stage == "confirmation_observed":
            if not journal["confirmation_requested"]:
                raise ValueError("Repository confirmation has no saved request intent")
            self.check_operation(journal, value)
            if journal.get("operation_id") not in (None, value["id"]):
                raise ValueError("Browser returned a different repository operation")
            journal["operation_id"] = value["id"]
        else:
            raise ValueError("Unknown repository journal stage")
        self.save(journal)

    @staticmethod
    def check_operation(journal, value):
        if (not value.get("id") or value.get("kind") != "startHandoff"
                or any(value.get(key) != journal[key] for key in ("tenant_id", "product_id", "project_id"))):
            raise ValueError("Repository operation differs from its owned scope")

    def operation(self, identifier):
        return api_json(self.provider.request, self.fixture["owner"], "get",
                        scope_url(self.provider.base_url, self.fixture, "/operations/" + quote(identifier, safe="")))

    def resolve(self):
        journal = self.load()
        if not journal["confirmation_requested"]:
            return None
        preview = self.operation(journal["preview"]["preview"]["id"])
        if (preview.get("id") != journal["preview"]["preview"]["id"]
                or preview.get("kind") != "repositoryPreview"
                or preview.get("repository_plan") != journal["plan"]
                or any(preview.get(key) != journal[key] for key in ("tenant_id", "product_id", "project_id"))
                or not preview.get("handoff_operation_id")):
            raise RuntimeError("Repository confirmation is unresolved; retain its cleanup journal")
        operation_id = preview["handoff_operation_id"]
        if journal.get("operation_id") not in (None, operation_id):
            raise ValueError("Preview refers to a different confirmed operation")
        journal["operation_id"] = operation_id
        self.save(journal)
        operation = self.operation(operation_id)
        self.check_operation(journal, operation)
        if operation.get("id") != operation_id:
            raise ValueError("Repository operation readback changed identity")
        if operation.get("state") == "outcome_unknown":
            # Existing-operation reconciliation may finish protections, but
            # never confirms or generates another repository.
            api_json(self.provider.request, self.fixture["owner"], "post",
                     scope_url(self.provider.base_url, self.fixture, "/operations/" + quote(operation_id, safe="") + "/reconcile"),
                     body={}, headers={"If-Profile-Revision": str(journal["revision"]),
                                       "Idempotency-Key": project_operation_key(journal["run_id"], journal["project_id"], "repository_cleanup_reconcile")})
            operation = self.operation(operation_id)
            self.check_operation(journal, operation)
            if operation.get("id") != operation_id:
                raise ValueError("Repository reconciliation changed operation identity")
        if operation.get("state") != "succeeded":
            raise RuntimeError("Repository operation is not settled; provider cleanup cannot race it")
        receipt = operation.get("repository") or {}
        if (receipt.get("applied_plan") != {**journal["plan"], "confirmed": True}
                or receipt.get("owner_native_id") != journal["plan"]["owner_native_id"]
                or not re.fullmatch(r"[1-9][0-9]*", receipt.get("native_id", ""))):
            raise ValueError("Repository receipt differs from the confirmed provider effect")
        if journal.get("native_id") not in (None, receipt["native_id"]):
            raise ValueError("Repository receipt changed native identity")
        journal["native_id"] = receipt["native_id"]
        self.save(journal)
        return operation

    def owned(self, journal):
        self.check_template(journal)
        observed = self.provider_read(self.target(journal), absent=True)
        self.check_template(journal)
        if observed is None:
            return None
        expected = {"name": journal["plan"]["name"], "visibility": "private",
                    "description": "ADP repository creation: " + str(journal.get("operation_id", ""))}
        if (any(observed.get(key) != value for key, value in expected.items())
                or str(observed.get("id")) != journal.get("native_id")
                or str(observed.get("owner", {}).get("id")) != journal["plan"]["owner_native_id"]):
            raise ValueError("Refusing to alter a repository that differs from the owned receipt")
        exact = self.provider_read("/repositories/" + journal["native_id"])
        if exact != observed:
            raise ValueError("Repository name and native identity observations disagree")
        return observed

    def observe(self):
        journal = self.load()
        if journal["confirmation_requested"]:
            self.resolve()
            journal = self.load()
        repository = self.owned(journal)
        rows = []
        if repository is not None:
            branch = repository.get("default_branch")
            if not isinstance(branch, str) or not branch:
                raise ValueError("Provider repository has no default branch")
            observed = self.provider_read(self.target(journal) + "/branches/" + quote(branch, safe="") + "/protection")
            checks, reviews = observed.get("required_status_checks"), observed.get("required_pull_request_reviews")
            if not isinstance(checks, dict) or not isinstance(reviews, dict):
                raise ValueError("Independent provider observation has no required branch protections")
            policy = {
                "required_status_checks": {key: checks.get(key) for key in ("strict", "contexts")},
                "enforce_admins": observed.get("enforce_admins", {}).get("enabled"),
                "required_pull_request_reviews": {key: reviews.get(key) for key in
                                                  ("dismiss_stale_reviews", "require_code_owner_reviews", "required_approving_review_count")},
                "restrictions": observed.get("restrictions"),
            }
            if policy != journal["expected_protections"]:
                raise ValueError("Independent branch protections differ from the pinned plan")
            rows.append({"native_id": str(repository["id"]), "owner_native_id": str(repository["owner"]["id"]),
                         "name": repository["name"], "visibility": repository["visibility"], "protections": policy})
        result = {"repositories": rows}
        reference = self.artifact("repository-observation", result)
        if not isinstance(reference, str) or not reference:
            raise ValueError("Independent repository observation has no durable reference")
        return {**result, "observation_ref": reference}

    def cleanup(self):
        journal = self.load()
        if journal["cleanup_pending"]:
            self.resolve()
            journal = self.load()
        repository = self.owned(journal)
        if repository is not None:
            if not journal["cleanup_pending"] or not journal.get("native_id"):
                raise ValueError("Retired repository name has been reused")
            journal["delete_requested"] = True
            self.save(journal)
            status, _ = self.github("DELETE", self.target(journal))
            if status != 204:
                raise RuntimeError(f"Owned repository deletion returned HTTP {status}; cleanup remains pending")
        elif journal["confirmation_requested"] and not journal["delete_requested"]:
            raise RuntimeError("Created repository is inaccessible before deletion; absence is unproven")
        if self.owned(journal) is not None:
            raise RuntimeError("Owned repository is still present after deletion")
        # A rename must not turn a missing name into a successful deletion.
        if journal.get("native_id") and self.provider_read("/repositories/" + journal["native_id"], absent=True) is not None:
            raise RuntimeError("Owned repository native identity still exists after deletion")
        self.check_template(journal)
        receipt = {"run_id": journal["run_id"], "operation_id": journal.get("operation_id"),
                   "native_id": journal.get("native_id"), "owned_absent": True, "existing_unchanged": True,
                   "delete_requested": journal["delete_requested"]}
        if journal["cleanup_pending"] is False:
            retained = journal.get("cleanup") or {}
            if any(retained.get(key) != value for key, value in receipt.items()) or not retained.get("receipt_ref"):
                raise ValueError("Retained repository cleanup receipt differs from independent readback")
            return retained
        reference = self.artifact("repository-cleanup", receipt)
        if not isinstance(reference, str) or not reference:
            raise ValueError("Repository cleanup has no durable observation reference")
        journal.update(cleanup_pending=False, cleanup={**receipt, "receipt_ref": reference})
        self.save(journal)
        return journal["cleanup"]
