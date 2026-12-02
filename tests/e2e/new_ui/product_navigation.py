"""Navigate the served Product workspace through its visible controls."""

import re


def open_product_section(page, section="Product information"):
    workspace = page.get_by_role("navigation", name="Product workspace", exact=True)
    workspace.wait_for(state="visible")
    if section == "Product information":
        workspace.get_by_role("button", name="Profile", exact=True).click()
        editor = page.get_by_role("button", name=re.compile(r"^(Edit information|Close details editor)$"))
        editor.wait_for(state="visible")
        if editor.get_attribute("aria-expanded") == "false":
            editor.click()
        page.get_by_role("textbox", name="Purpose", exact=True).wait_for(state="visible")
        return
    if section == "Financials":
        workspace.get_by_role("button", name="Budget & spend", exact=True).click()
        details = page.get_by_text("Financial planning", exact=True)
        details.wait_for(state="visible")
        if details.locator("..").get_attribute("open") is None:
            details.click()
        page.get_by_role("region", name="Product onboarding", exact=True).wait_for(state="visible")
        return
    page.get_by_role("button", name="Profile setup", exact=True).click()
    page.get_by_role("navigation", name="Profile setup sections").get_by_role("button", name=re.compile(section)).click()


def product_session_status(page):
    open_product_section(page, "Financials")
    details = page.get_by_text("Saved session details", exact=True)
    details.wait_for(timeout=30_000)
    if details.locator("..").get_attribute("open") is None:
        details.click()
    return page.get_by_role("region", name="Product onboarding").get_by_role("status")
