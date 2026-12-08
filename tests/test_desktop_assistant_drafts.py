"""The dialog of the chat's "Turn conversation into issues": what each draft waits for, shown as chips that can be
removed, and what filing sends. The real index.html, styles.css, app.js, factory.js and assistant.js in a headless
Chromium with the Python side stubbed. Skipped where Playwright has no browser to run."""

import json
from pathlib import Path

import pytest

pytest.importorskip("playwright.sync_api")

UI = Path(__file__).parent.parent / "desktop" / "ui"

# Three drafts, as assistant_draft_issues returns them: the second waits for an open issue (#2) and for the first,
# the third for the second, and the first for nothing.
DRAFTS = {"model_id": "a-model", "open_issues": {"2": "Add sessions"}, "issues": [
    {"key": "button", "title": "Add a pause button", "body": "A button.", "kind": "task", "depends_on": [], "depends_on_drafts": []},
    {"key": "blur", "title": "Pause on blur", "body": "Pause.", "kind": "task", "depends_on": ["2"], "depends_on_drafts": ["button"]},
    {"key": "sound", "title": "Mute while paused", "body": "Mute.", "kind": "prd", "depends_on": [], "depends_on_drafts": ["blur"]},
]}

# What app.js, factory.js and assistant.js ask the Python side for (window.pywebview.api); anything else answers {}.
# window.sent is every assistant_file_issues call. window.refuse are the keys of drafts that cannot be filed and
# window.held the keys of those filed without being handed over; a draft that waits for a refused one fails as well.
# The first call files its drafts as #30, #31, ..., the second as #40, #41, ...
BRIDGE = """
const project = { id: "demo", repo_url: "https://github.com/acme/demo", tracker_type: "github", trigger_label: "agent", max_agents: 2,
                  busy: 0, paused: false, has_backlog: false, can_depend: true, counts: { READY: 0, IN_REVIEW: 0, FAILED: 0 } };
const chat = { events: [{ id: 1, type: "user", text: "add a pause button" }, { id: 2, type: "text", text: "Both make sense." }], v: 2, running: false };
window.sent = []; window.refuse = []; window.held = [];
const backend = {
  get_settings: async () => ({ arn: "arn:aws:bedrock-agentcore:us-east-1:1:runtime/demo", region: "us-east-1", ui: {} }),
  list_sessions: async () => [], recent_repos: async () => [],
  check_connection: async () => ({ account: "1", runtime: { status: "READY" } }),
  factory_overview: async () => ({ connected: true, paused: false, projects: [project], working: [], needs: [] }),
  factory_board: async () => ({ items: [], hidden_done: 0 }),
  assistant_open: async () => ({ ...chat, workspace: "~/demo", checked_out: false, assistant_model_id: "", default_model_id: "a-model" }),
  assistant_poll: async () => chat,
  assistant_models: async () => ({ models: [] }),
  assistant_draft_issues: async () => DRAFTS,
  assistant_file_issues: async (pid, issues, item, queue) => {
    window.sent.push({ issues, queue });
    const filed = [], failed = [], lost = new Map();
    for (const i of issues) {
      const waits = (i.depends_on_drafts || []).find((k) => lost.has(k));
      if (window.refuse.includes(i.key) || waits) {
        lost.set(i.key, i.title);
        failed.push({ key: i.key, title: i.title, error: waits ? `Not filed, because it waits for "${lost.get(waits)}", which could not be filed.` : "GitHub said no" });
      } else {
        filed.push({ key: i.key, item_id: String(20 + window.sent.length * 10 + filed.length), title: i.title, url: "",
                     queued: queue && !window.held.includes(i.key), linked: [], unlinked: [], refused: "" });
      }
    }
    return { filed, failed };
  },
};
window.pywebview = { api: new Proxy(backend, { get: (target, name) => target[name] || (async () => ({})) }) };
"""


def open_drafts(browser, drafts=DRAFTS):
    """The app on its one project's Assistant tab, with "Turn conversation into issues" clicked and the drafts on screen."""
    page = browser.new_page(viewport={"width": 1300, "height": 800})
    page.errors = []
    page.on("pageerror", lambda e: page.errors.append(str(e)))
    page.add_init_script(f"const DRAFTS = {json.dumps(drafts)};{BRIDGE}")
    page.goto((UI / "index.html").as_uri())
    page.click('[data-ftab="assistant"]')
    page.wait_for_selector("#as-convo .msg-user")
    page.click("#as-issues")
    page.wait_for_selector("#as-issues-modal:not([hidden]) .as-draft")
    return page


def waits_for(page):
    """What the dialog shows each draft waits for, by the draft's key: the text of each chip. A draft whose row
    is not shown has None."""
    return page.evaluate("""() => Object.fromEntries([...document.querySelectorAll("#as-issues-list .as-draft")].map((d) => {
      const row = d.querySelector(".as-draft-deps");
      return [d.dataset.key, row.offsetParent === null ? null : [...row.querySelectorAll(".f-dep")].map((c) => c.innerText.replace(/\\s+/g, " ").trim())];
    }))""")


def submit(page):
    """File what the dialog holds; the drafts assistant_file_issues was sent."""
    before = page.evaluate("window.sent.length")
    page.click("#as-issues-submit")
    page.wait_for_function("n => window.sent.length > n", arg=before)
    page.wait_for_selector("#toasts .toast")
    return page.evaluate("window.sent[window.sent.length - 1].issues")


def toast(page):
    return page.locator("#toasts .toast").last.inner_text().strip()


def done(page):
    assert page.errors == []
    page.close()


def test_each_draft_shows_what_it_waits_for_and_sends_it_back(browser):
    page = open_drafts(browser)
    # An open issue by number and title, another draft by its title, and no row for a draft that waits for nothing.
    assert waits_for(page) == {"button": None, "blur": ["#2 Add sessions", "Add a pause button"], "sound": ["Pause on blur"]}
    assert page.locator('.as-draft[data-key="blur"] .as-draft-deps-label').inner_text() == "Waits for"
    # A chip names its draft as the draft is called now.
    page.fill('.as-draft[data-key="button"] .as-draft-title', "Add a pause key")
    assert waits_for(page)["blur"] == ["#2 Add sessions", "Add a pause key"]
    assert page.get_attribute('.as-draft[data-key="blur"] [data-dep-draft] button', "aria-label") == "Remove Add a pause key"

    sent = submit(page)
    assert [(i["key"], i["title"], i["kind"], i["depends_on"], i["depends_on_drafts"]) for i in sent] == [
        ("button", "Add a pause key", "task", [], []), ("blur", "Pause on blur", "task", ["2"], ["button"]),
        ("sound", "Mute while paused", "prd", [], ["blur"])]
    assert toast(page) == "Handed 3 issues to the agents" and page.locator("#as-issues-modal").is_hidden()
    done(page)


def test_a_removed_dependency_is_not_sent(browser):
    page = open_drafts(browser)
    page.click('.as-draft[data-key="blur"] [data-dep-issue="2"] button')
    assert waits_for(page)["blur"] == ["Add a pause button"]
    page.click('.as-draft[data-key="sound"] [data-dep-draft="blur"] button[aria-label="Remove Pause on blur"]')
    assert waits_for(page) == {"button": None, "blur": ["Add a pause button"], "sound": None}       # the last one gone, the row goes
    sent = submit(page)
    assert [(i["key"], i["depends_on"], i["depends_on_drafts"]) for i in sent] == [("button", [], []), ("blur", [], ["button"]), ("sound", [], [])]
    done(page)


def test_a_dependency_on_an_unticked_draft_is_crossed_out_and_not_sent(browser):
    page = open_drafts(browser)
    chip = page.locator('.as-draft[data-key="blur"] [data-dep-draft="button"]')
    assert "off" not in chip.get_attribute("class") and "filed first" in chip.get_attribute("title")
    page.uncheck('.as-draft[data-key="button"] input[type=checkbox]')
    assert "off" in chip.get_attribute("class") and "will not wait for it" in chip.get_attribute("title")
    assert chip.locator(".t").evaluate("t => getComputedStyle(t).textDecorationLine") == "line-through"
    # Ticked again, it counts again.
    page.check('.as-draft[data-key="button"] input[type=checkbox]')
    assert "off" not in chip.get_attribute("class")
    page.uncheck('.as-draft[data-key="button"] input[type=checkbox]')

    sent = submit(page)
    assert [(i["key"], i["depends_on"], i["depends_on_drafts"]) for i in sent] == [("blur", ["2"], []), ("sound", [], ["blur"])]
    assert toast(page) == "Handed 2 issues to the agents"
    done(page)


def test_trying_again_keeps_what_the_remaining_drafts_wait_for(browser):
    page = open_drafts(browser)
    page.evaluate("window.refuse = ['blur']")
    submit(page)
    assert toast(page) == "Filed 1; 2 couldn't be filed"
    # What was filed has gone. What was not stays with the reason, and now waits for the issue the first draft became.
    assert waits_for(page) == {"blur": ["#2 Add sessions", "#30 Add a pause button"], "sound": ["Pause on blur"]}
    notes = page.locator("#as-issues-list .dr-note.bad").all_inner_texts()
    assert notes == ["GitHub said no", 'Not filed, because it waits for "Pause on blur", which could not be filed.']
    assert page.locator("#as-issues-submit").inner_text() == "Try the rest again"

    # The same again: one reason each, not two.
    submit(page)
    assert page.locator("#as-issues-list .dr-note.bad").all_inner_texts() == notes
    page.evaluate("window.refuse = []")
    sent = submit(page)
    assert [(i["key"], i["depends_on"], i["depends_on_drafts"]) for i in sent] == [("blur", ["2", "30"], []), ("sound", [], ["blur"])]
    assert page.locator("#as-issues-modal").is_hidden()
    done(page)


def test_the_person_is_told_when_a_filed_issue_was_not_handed_over(browser):
    page = open_drafts(browser)
    page.evaluate("window.held = ['blur']")
    submit(page)
    assert toast(page) == "Handed 2 issues to the agents; 1 was filed but not handed to the agents: the chat says why"
    assert page.locator("#as-issues-modal").is_hidden()
    done(page)


def test_drafts_without_dependencies_look_and_file_as_before(browser):
    plain = {"model_id": "a-model", "issues": [{"title": "Add a dark theme", "body": "Dark.", "kind": "task"},
                                               {"title": "Persist the score", "body": "Keep it.", "kind": "prd"}]}
    page = open_drafts(browser, plain)
    assert list(waits_for(page).values()) == [None, None]
    sent = submit(page)
    assert [(i["title"], i["body"], i["kind"], i["depends_on"], i["depends_on_drafts"]) for i in sent] == [
        ("Add a dark theme", "Dark.", "task", [], []), ("Persist the score", "Keep it.", "prd", [], [])]
    assert toast(page) == "Handed 2 issues to the agents"
    done(page)
