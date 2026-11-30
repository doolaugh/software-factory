"""Removing a project (Configuration tab) keeps its chat conversations on this Mac unless the person ticks the
dialog's box: unticked, only factory_remove_project is called; ticked, assistant_forget_project follows once the
removal has worked, and never when it failed. The real index.html, styles.css, app.js and factory.js in a
headless Chromium with the Python side stubbed. Skipped where Playwright has no browser to run."""

from pathlib import Path

import pytest

pytest.importorskip("playwright.sync_api")

UI = Path(__file__).parent.parent / "desktop" / "ui"
BOX = "Also delete this project's chat conversations from this Mac"

# What app.js and factory.js ask the Python side for (window.pywebview.api); anything else answers {}.
# window.asked is every call that removes something, in order; window.refuse makes that call fail with what it says.
BRIDGE = """
const project = { id: "demo", repo_url: "https://github.com/acme/demo", tracker_type: "github", trigger_label: "agent", max_agents: 2,
                  busy: 0, paused: false, has_backlog: true, counts: {} };
window.asked = []; window.refuse = {}; window.removed = false;
const removes = (name, change) => async (...args) => {
  window.asked.push([name, ...args]);
  if (window.refuse[name]) throw new Error(window.refuse[name]);
  return change();
};
const backend = {
  get_settings: async () => ({ arn: "arn:aws:bedrock-agentcore:us-east-1:1:runtime/demo", region: "us-east-1", ui: {} }),
  list_sessions: async () => [], recent_repos: async () => [],
  check_connection: async () => ({ account: "1", runtime: { status: "READY" } }),
  factory_overview: async () => ({ connected: true, paused: false, projects: window.removed ? [] : [project], working: [], needs: [] }),
  factory_board: async () => ({ items: [], hidden_done: 0 }),
  factory_backlog: async () => ({ supported: true, issues: [] }),
  factory_webhook_info: async () => ({ url: "https://hooks.example/webhook/", events: ["issues"], secret_id: "s" }),
  factory_github_accounts: async () => ({ accounts: [], default: "" }),
  factory_related_repos: async () => ({ candidates: [], suggested: [] }),
  factory_remove_project: removes("factory_remove_project", () => { window.removed = true; }),
  assistant_forget_project: removes("assistant_forget_project", () => ({ deleted: 3 })),
};
window.pywebview = { api: new Proxy(backend, { get: (target, name) => target[name] || (async () => ({})) }) };
"""

# The confirmation as the person finds it.
DIALOG = """() => ({
  title: document.querySelector("#confirm-title").textContent,
  body: document.querySelector("#confirm-body").textContent,
  ok: document.querySelector("#confirm-ok").textContent,
  box: !document.querySelector("#confirm-option-row").hidden && document.querySelector("#confirm-option-row").offsetHeight > 0,
  label: document.querySelector("#confirm-option-label").textContent,
  ticked: document.querySelector("#confirm-option").checked,
})"""


def ask_to_remove(browser):
    """The project's Configuration tab, and its "Remove demo" pressed: the dialog is open."""
    page = browser.new_page(viewport={"width": 1500, "height": 900})
    page.errors = []
    page.on("pageerror", lambda e: page.errors.append(str(e)))
    page.add_init_script(BRIDGE)
    page.goto((UI / "index.html").as_uri())
    page.wait_for_selector('[data-ftab="settings"]')
    page.click('[data-ftab="settings"]')
    page.click('[data-f="remove-project"]')
    page.wait_for_selector("#confirm-modal:not([hidden])")
    return page


def asked(page):
    return page.evaluate("window.asked")


def gone(page):
    """The removal is over: the project has left the app."""
    page.wait_for_selector('[data-f="remove-project"]', state="hidden")


def test_the_dialog_offers_to_delete_the_conversations_and_left_unticked_only_the_project_is_removed(browser):
    page = ask_to_remove(browser)
    dialog = page.evaluate(DIALOG)
    assert dialog == {"title": "Remove demo?", "ok": "Remove project", "box": True, "label": BOX, "ticked": False, "body": dialog["body"]}
    assert "Nothing in the repo or tracker is deleted" in dialog["body"]
    assert "the chat's conversations stay on this Mac unless you tick the box below" in dialog["body"]

    # Turned down, with the box ticked or not: nothing is asked of the factory or of the chat.
    page.check("#confirm-option")
    page.click("#confirm-no")
    assert asked(page) == [] and page.is_visible('[data-f="remove-project"]')

    # Asked again the box is unticked again, and confirmed like that only the project is removed.
    page.click('[data-f="remove-project"]')
    page.wait_for_selector("#confirm-modal:not([hidden])")
    assert page.evaluate(DIALOG) == dialog
    page.click("#confirm-ok")
    gone(page)
    assert asked(page) == [["factory_remove_project", "demo", False]]
    assert page.inner_text("#toasts").strip() == "Removed demo"
    assert page.errors == []
    page.close()


def test_with_the_box_ticked_the_conversations_are_deleted_once_the_project_is_removed(browser):
    page = ask_to_remove(browser)
    page.check("#confirm-option")
    page.click("#confirm-ok")
    gone(page)
    assert asked(page) == [["factory_remove_project", "demo", False], ["assistant_forget_project", "demo"]]
    assert page.inner_text("#toasts").strip() == "Removed demo and its chat conversations from this Mac"
    assert page.errors == []
    page.close()


def test_nothing_is_deleted_when_the_removal_fails(browser):
    page = ask_to_remove(browser)
    page.evaluate("window.refuse.factory_remove_project = '1 agent(s) are working on this project. Pause it and let them finish first.'")
    page.check("#confirm-option")
    page.click("#confirm-ok")
    page.wait_for_selector(".toast.error")
    assert page.inner_text("#toasts").strip() == "1 agent(s) are working on this project. Pause it and let them finish first."
    assert asked(page) == [["factory_remove_project", "demo", False]]
    assert page.is_visible('[data-f="remove-project"]')                 # the project is still there
    assert page.errors == []
    page.close()


def test_the_project_is_removed_all_the_same_when_its_conversations_cannot_be_deleted(browser):
    page = ask_to_remove(browser)
    page.evaluate("window.refuse.assistant_forget_project = 'Permission denied'")
    page.check("#confirm-option")
    page.click("#confirm-ok")
    gone(page)
    assert asked(page) == [["factory_remove_project", "demo", False], ["assistant_forget_project", "demo"]]
    assert [t.strip() for t in page.locator("#toasts .toast").all_inner_texts()] == ["Permission denied", "Removed demo"]
    assert page.errors == []
    page.close()
