"""Native deterministic onboarding check for an operator-owned install fixture.

The caller supplies a real authenticated Playwright page, independent authorized
GET client, installed-CLI runner, and private evidence recorder. This adapter does
not acquire credentials, create a tenant/Product, grant authority, or retire the
fixture. See docs/product-onboarding/delivery/optional-install.md.
"""

from urllib.parse import quote, urlsplit


def require(condition, message):
    if not condition:
        raise ValueError(message)


def qualify(page, *, origin, fixture, api_read, cli_resume, record):
    """Exercise served UI writes and installed CLI reads of a fresh owned Product.

    api_read accepts an API-relative path and returns its checked JSON object.
    cli_resume takes (product_id, project_id, session_id), executes the installed
    `adp onboard resume --session ... --json`, checks exit zero, and returns its
    session detail. record takes (evidence_name, JSON-safe value), saving privately.
    The caller must validate fixture ownership and release/client hashes first.
    """
    parsed = urlsplit(origin)
    require(parsed.scheme == "https" and parsed.hostname and parsed.netloc == parsed.hostname
            and not parsed.path and not parsed.query and not parsed.fragment,
            "An exact HTTPS frontend origin is required")
    require(all(isinstance(fixture.get(key), str) and fixture[key] for key in
                ("tenant_id", "product_id", "project_id", "run_id")), "The owned fixture binding is incomplete")
    scope = "/products/" + quote(fixture["product_id"], safe="") + "/projects/" + quote(fixture["project_id"], safe="")
    api_scope = "/v1" + scope
    flags = api_read("/features")["features"]
    require(flags.get("product_profile") is True and flags.get("product_onboarding") is True,
            "Both selected Product capabilities must be active")
    baseline = api_read(api_scope)
    require(all(baseline.get(key) == fixture[key] for key in ("tenant_id", "product_id", "project_id")),
            "Product readback differs from the owned fixture")
    require(baseline.get("revision") == 1 and not baseline.get("configuration", {}).get("financials"),
            "Native install proof requires an unused, fresh run-owned Product")
    record("onboarding-before", baseline)
    page.goto(origin + scope, wait_until="domcontentloaded", timeout=60000)
    page.get_by_role("button", name="Start or resume guided onboarding", exact=True).click(timeout=30000)
    onboarding = page.get_by_role("region", name="Product onboarding", exact=True)
    onboarding.get_by_role("button", name="Start or resume onboarding", exact=True).wait_for(state="visible", timeout=30000)
    with page.expect_response(lambda response: response.url == origin + "/api" + api_scope + "/onboarding-sessions"
                              and response.request.method == "POST", timeout=30000) as pending:
        onboarding.get_by_role("button", name="Start or resume onboarding", exact=True).click()
    started = pending.value
    require(started.status == 201 and started.request.post_data_json.get("mode") == "guided",
            "The fresh browser guided session was not created exactly once")
    session = started.json()
    require(all(session.get(key) == fixture[key] for key in ("tenant_id", "product_id", "project_id")),
            "The browser returned a different onboarding scope")
    session_path = api_scope + "/onboarding-sessions/" + quote(session["id"], safe="")
    require(api_read(session_path) == session, "Independent session readback differs from the browser")
    record("onboarding-browser-start", session)

    onboarding.get_by_label("Ask for guidance", exact=True).fill("Which information should I complete next?")
    require(not onboarding.get_by_role("checkbox", name="Use metered model assistance", exact=False).is_checked(),
            "Model assistance must remain unselected for deterministic install proof")
    with page.expect_response(lambda response: response.url == origin + "/api" + session_path + "/guidance"
                              and response.request.method == "POST", timeout=30000) as pending:
        onboarding.get_by_role("button", name="Suggest next steps", exact=True).click()
    guidance = pending.value
    require(guidance.status == 200 and guidance.request.post_data_json.get("mode") == "deterministic",
            "The served UI did not request deterministic guidance")
    answer = guidance.json()
    require(answer.get("mode") == "deterministic" and answer.get("proposals") == []
            and answer.get("revision") == baseline["revision"] and isinstance(answer.get("message"), str)
            and answer["message"].strip(), "Deterministic guidance returned an invalid result")
    require(api_read(api_scope) == baseline, "Guidance changed the saved Product")
    record("onboarding-browser-guidance", answer)

    onboarding.get_by_role("button", name="Plan financials when ready", exact=True).click()
    onboarding = page.get_by_role("region", name="Product onboarding", exact=True)
    with page.expect_response(lambda response: response.url == origin + "/api" + session_path + "/steps/financials"
                              and response.request.method == "PUT", timeout=30000) as pending:
        onboarding.get_by_role("button", name="Financials Later", exact=True).click()
    deferred = pending.value
    require(deferred.status == 200, "The served UI could not save optional financial deferral")
    saved = deferred.json()
    require(saved.get("id") == session["id"] and saved.get("revision") == baseline["revision"] + 1,
            "The financial deferral did not advance the same session exactly once")
    require(api_read(session_path) == saved, "Independent saved-session readback differs from the browser")
    record("onboarding-browser-save", saved)
    page.reload(wait_until="domcontentloaded", timeout=60000)
    onboarding = page.get_by_role("region", name="Product onboarding", exact=True)
    onboarding.get_by_text("Saved session details", exact=True).click()
    onboarding.get_by_text("Session " + session["id"] + " · Revision " + str(saved["revision"]) + " · " + saved["state"], exact=True).wait_for(timeout=30000)
    require(api_read(session_path) == saved, "Reload changed the saved session")
    cli = cli_resume(fixture["product_id"], fixture["project_id"], session["id"])
    require(cli == saved, "The installed CLI did not resume the browser's saved session")
    record("onboarding-installed-cli-resume", cli)
    page.goto(origin + scope + "#product-onboarding", wait_until="domcontentloaded", timeout=60000)
    page.get_by_role("region", name="Product onboarding", exact=True).get_by_text(
        "Session " + session["id"] + " · Revision " + str(saved["revision"]) + " · " + saved["state"], exact=True).wait_for(timeout=30000)
    result = {"status": "passed", "run_id": fixture["run_id"], "session_id": session["id"],
              "revision": saved["revision"], "checks": ["product_entrypoint", "served_browser_session", "deterministic_guidance",
                  "optional_financial_deferral", "browser_reload", "installed_cli_resume", "independent_readback"]}
    record("onboarding-result", result)
    return result
