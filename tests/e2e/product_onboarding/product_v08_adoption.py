"""Live read-only repository adoption plus independently verified owned cleanup."""

from contextlib import contextmanager
from copy import deepcopy
from urllib.parse import quote

from tests.e2e.cli_uplift.operation_keys import project_operation_key
from tests.e2e.product_onboarding.product_v06_live import api_json
from tests.e2e.product_onboarding.product_v07_live import scope_url, session_url


def create_owned_repository(run):
    """Prepare this scenario's disposable repo through the existing Product API."""
    recovery, fixture, provider = run["repository_recovery"], run["fixture"], run["provider"]
    journal = recovery.load()
    if journal.get("preview") or journal["confirmation_requested"]:
        raise ValueError("Recover the existing repository intent instead of creating another")
    keys = {name: project_operation_key(fixture["run_id"], fixture["project_id"], "adoption_" + name)
            for name in ("preview", "confirm")}
    root = session_url(provider.base_url, fixture, run["session_id"])
    preview = api_json(provider.request, fixture["owner"], "post", root + "/repository-plans",
                       body={"repository_plan": run["plan"]}, headers={"If-Profile-Revision": str(journal["revision"]),
                                                                     "Idempotency-Key": keys["preview"]})
    recovery.record("preview", {"preview": preview, "key": keys["preview"]})
    request = {"target": "repository_create", "action": "create_repository", "preview_id": preview["id"],
               "repository_plan": {**run["plan"], "confirmed": True}}
    recovery.record("confirmation_requested", {"request": request, "key": keys["confirm"]})
    operation = api_json(provider.request, fixture["owner"], "post", root + "/handoffs", body=request,
                         headers={"If-Profile-Revision": str(journal["revision"]), "Idempotency-Key": keys["confirm"]})
    recovery.record("confirmation_observed", operation)
    settled = recovery.resolve()
    observation = recovery.observe()
    if len(observation["repositories"]) != 1 or observation["repositories"][0]["native_id"] != settled["repository"]["native_id"]:
        raise ValueError("Adoption fixture repository was not independently verified")
    observed = api_json(provider.request, fixture["observer"], "get",
                        scope_url(provider.base_url, fixture, "/operations/" + quote(settled["id"], safe="")))
    if observed != settled:
        raise ValueError("Independent Product observer disagrees with the owned creation receipt")
    receipt = {"operation_id": settled["id"], "native_id": settled["repository"]["native_id"], "operation": observed,
               "provider_observation_ref": observation["observation_ref"]}
    reference = recovery.artifact("repository-creation-receipt", receipt)
    return {**receipt, "receipt_ref": reference}


def adoption_ports(run, creation):
    """Wire existing-source readback, owned deletion and retained actual receipts."""
    provider, fixture, recovery = run["provider"], run["fixture"], run["repository_recovery"]
    journal = recovery.load()
    manifest = {**{key: fixture[key] for key in ("run_id", "tenant_id", "product_id", "project_id")},
                "native_id": journal["native_id"], "name": journal["plan"]["name"],
                "creation_operation_id": journal["operation_id"], "status": "recorded", "manifest_ref": creation["receipt_ref"]}
    fixture.update(ownership_manifest=manifest,
                   existing_selection={"kind": "repository", "provider": "github", "namespace": journal["plan"]["owner_native_id"],
                                       "native_id": str(journal["template"]["id"]), "connection_ref": journal["plan"]["connection_ref"]},
                   adoption_keys={action: project_operation_key(fixture["run_id"], fixture["project_id"], "adoption_" + action)
                                  for action in ("bind", "unlink")})

    def existing_observer():
        recovery.check_template(recovery.load())
        observed = recovery.provider_read("/repositories/" + str(journal["template"]["id"]))
        result = {"repository": {"native_id": str(observed["id"]), "name": observed["name"], "provider": observed}}
        return {**result, "observation_ref": recovery.artifact("adopted-existing-repository", result)}

    def owned_observer():
        observed = recovery.owned(recovery.load())
        result = {"repository": None if observed is None else {"native_id": str(observed["id"]), "name": observed["name"], "provider": observed}}
        return {**result, "observation_ref": recovery.artifact("adopted-owned-repository", result)}

    def delete_owned(requested):
        if requested != manifest:
            raise ValueError("Owned deletion request differs from its retained creation receipt")
        receipt = recovery.cleanup()
        return {**receipt, "status": "verified"}

    def history_reader():
        # Read the encrypted journal independently of this process's cached
        # copy. Both rows below originate in actual API/provider observations.
        document, _ = provider.state.read(provider.state.key)
        if document.get("binding") != provider.state.binding:
            raise ValueError("Retained repository history belongs to another fixture")
        stored = document["cases"][run["case"]]
        retained = stored.get("repository_recovery", {})
        if any(retained.get(key) != fixture[key] for key in ("run_id", "tenant_id", "product_id", "project_id")):
            raise ValueError("Retained repository history changed scope")
        entries = stored.get("repository_observations", [])
        creates = [item["observed"] for item in entries if item.get("kind") == "repository-creation-receipt"]
        deleted = retained.get("cleanup")
        if (len(creates) != 1 or creates[0] != {key: value for key, value in creation.items() if key != "receipt_ref"}
                or not isinstance(deleted, dict) or deleted.get("native_id") != manifest["native_id"]
                or deleted.get("owned_absent") is not True or not deleted.get("receipt_ref")):
            raise ValueError("Creation or cleanup receipt is absent from independent durable history")
        return [deepcopy(creation), deepcopy(deleted)]

    return {"existing_observer": existing_observer, "owned_observer": owned_observer, "delete_owned": delete_owned,
            "history_reader": history_reader}


def provider_cleanup_fixture(request):
    from tests.e2e.new_ui.test_product_resume import installed_cli, read_profile
    from tests.e2e.product_onboarding.product_v08_live import repository_fixture

    with contextmanager(repository_fixture)(request, case="repository_cleanup") as run:
        provider, fixture, recovery = run["provider"], run["fixture"], run["repository_recovery"]
        original_cleanup = run["cleanup"]
        final_cleanup = None
        creation = create_owned_repository(run)
        ports = adoption_ports(run, creation)
        before = ports["existing_observer"]()
        profile = read_profile(provider, provider.base_url, fixture)
        if profile.get("product", {}).get("starting_point") != "running_product":
            raise ValueError("Adoption fixture must be an existing running Product before selecting sources")

        def cli_read_product():
            return installed_cli(run["binary"], run["checksums"], fixture["owner"], provider.base_url,
                                 ["show", "--product", fixture["product_id"], "--project", fixture["project_id"]],
                                 command="product", record=run["record"])

        def recover_cleanup():
            nonlocal final_cleanup
            if final_cleanup is None:
                deletion = ports["delete_owned"](fixture["ownership_manifest"])
                history = ports["history_reader"]()
                if ports["existing_observer"]()["repository"] != before["repository"]:
                    raise ValueError("Adoption changed the existing provider baseline")
                local = original_cleanup()
                retained = ports["history_reader"]()
                if retained != history or ports["existing_observer"]()["repository"] != before["repository"]:
                    raise ValueError("Existing source or repository receipt history changed during Product retirement")
                final_cleanup = {"run_id": fixture["run_id"], "source_revision": fixture["source_revision"],
                                 "owned_absent": deletion["owned_absent"] and local["owned_absent"],
                                 "existing_unchanged": True, "history_retained": True,
                                 "receipt_ref": recovery.artifact("provider-cleanup-complete", {"provider": deletion, "product": local, "history": history})}
            return final_cleanup

        try:
            yield {**run, **ports, "existing_product_name": profile["product"]["name"],
                   "cli_read_product": cli_read_product, "recover_cleanup": recover_cleanup}
        finally:
            recover_cleanup()
