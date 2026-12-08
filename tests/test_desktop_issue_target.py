"""The issue form's Target branch field: the branch a new issue is worked against, and what filing it sends.
The real index.html, styles.css, app.js and factory.js in a headless Chromium with the Python side stubbed.
Skipped where Playwright has no browser to run."""

import json
from pathlib import Path

import pytest

pytest.importorskip("playwright.sync_api")

UI = Path(__file__).parent.parent / "desktop" / "ui"
TARGET = "#f-issue-target"

# What app.js and factory.js ask the Python side for (window.pywebview.api); anything else answers {}.
# window.filed is every factory_create_issue call, window.refuse the error the next one raises instead of filing,
# window.draft what the model drafts from the board's box.
BRIDGE = """
const item = (id, status, title) => ({ item_id: id, title, status, kind: "task", blocked_by: [], plan_issues: [], labels: [],
                                       priority: 3, attempts: 0, created_at: 1700000000, updated_at: 1700000000, events: [] });
const items = [item("1", "READY", "Add the users table")];
const project = { id: "demo", repo_url: "https://github.com/acme/demo", tracker_type: TRACKER, trigger_label: "agent", max_agents: 2,
                  base_branch: BASE, busy: 1, paused: false, has_backlog: true, can_depend: CAN_DEPEND,
                  counts: { READY: 1, IN_REVIEW: 0, FAILED: 0 } };
window.filed = []; window.refuse = ""; window.draft = null;
const backend = {
  get_settings: async () => ({ arn: "arn:aws:bedrock-agentcore:us-east-1:1:runtime/demo", region: "us-east-1", ui: {} }),
  list_sessions: async () => [], recent_repos: async () => [],
  check_connection: async () => ({ account: "1", runtime: { status: "READY" } }),
  factory_overview: async () => ({ connected: true, paused: false, projects: [project], working: [], needs: [] }),
  factory_board: async () => ({ items, hidden_done: 0 }),
  factory_backlog: async () => ({ supported: true, issues: [] }),
  assistant_draft_issue: async (pid, text) => ({ title: "Drafted", body: text, kind: "task", model_id: "a-model", ...window.draft }),
  factory_create_issue: async (...args) => {
    window.filed.push(args);
    if (window.refuse) throw new Error(window.refuse);
    return { item_id: "20", url: "https://github.com/acme/demo/issues/20", queued: !!args[4], linked: args[5] || [], unlinked: [], refused: "" };
  },
};
window.pywebview = { api: new Proxy(backend, { get: (target, name) => target[name] || (async () => ({})) }) };
"""


def open_board(browser, tracker="github", can_depend=True, base="main"):
    """The app on its one project's Board tab, with the board loaded."""
    page = browser.new_page(viewport={"width": 1300, "height": 800})
    page.errors = []
    page.on("pageerror", lambda e: page.errors.append(str(e)))
    page.add_init_script(f"const TRACKER = {json.dumps(tracker)}, CAN_DEPEND = {json.dumps(can_depend)}, BASE = {json.dumps(base)};{BRIDGE}")
    page.goto((UI / "index.html").as_uri())
    page.wait_for_selector('.board .f-card[data-item="1"]')
    return page


def open_form(page, title="Add login", body="Sign people in."):
    """The form as "Write it myself" opens it, with a title and a description typed."""
    page.click('[data-f="new-issue"]')
    page.wait_for_selector("#f-issue-modal:not([hidden])")
    page.fill("#f-issue-name", title)
    page.fill("#f-issue-body", body)


def open_draft(page, text="Sign people in.", **draft):
    """The form as the board's box opens it, with what the model drafted from `text`."""
    page.evaluate("draft => { window.draft = draft; }", draft)
    page.fill("#f-describe-input", text)
    page.click("#f-describe-go")
    page.wait_for_selector("#f-issue-modal:not([hidden])")


def filed(page, act=lambda page: page.click("#f-issue-submit")):
    """File what the form holds; the arguments factory_create_issue was called with."""
    before = page.evaluate("window.filed.length")
    act(page)
    page.wait_for_function("n => window.filed.length > n", arg=before)
    page.wait_for_selector("#toasts .toast")
    return page.evaluate("window.filed[window.filed.length - 1]")


def done(page):
    assert page.errors == []
    page.close()


def test_the_field_is_optional_empty_and_between_depends_on_and_the_switch(browser):
    page = open_board(browser, base="develop")
    open_form(page)
    assert page.is_visible(TARGET) and page.input_value(TARGET) == ""
    field = page.locator(f"label.field:has({TARGET})")
    assert field.locator("span").inner_text() == "Target branch"
    assert field.locator("small").inner_text() == ("Leave empty to work against the base branch. "
                                                   "A branch that doesn't exist yet is created from it.")
    assert page.get_attribute(TARGET, "placeholder") == "develop (the project's base branch)"
    assert page.get_attribute(TARGET, "spellcheck") == "false" and page.get_attribute(TARGET, "required") is None
    # It is below the dependencies and above the switch that hands the issue over.
    tops = [page.locator(s).bounding_box()["y"] for s in ("#f-issue-deps", TARGET, "#f-issue-queue")]
    assert tops == sorted(tops)
    done(page)


@pytest.mark.parametrize("tracker, can_depend", [("github", True), ("jira", False), ("linear", False)])
def test_every_kind_of_tracker_has_the_field(browser, tracker, can_depend):
    page = open_board(browser, tracker=tracker, can_depend=can_depend)
    open_form(page)
    assert page.is_visible(TARGET) and page.is_visible("#f-issue-deps") == can_depend
    assert page.get_attribute(TARGET, "placeholder") == "main (the project's base branch)"
    page.fill(TARGET, "try-x")
    assert filed(page) == ["demo", "Add login", "Sign people in.", False, True, [], "try-x"]
    done(page)


def test_an_untouched_field_files_with_the_six_arguments_there_always_were(browser):
    page = open_board(browser)
    open_form(page)
    assert filed(page) == ["demo", "Add login", "Sign people in.", False, True, []]
    assert page.inner_text("#toasts .toast.success") == "Filed #20 and queued it"
    assert page.is_hidden("#f-issue-modal")

    open_form(page, body="Sign people in, again.")            # and from the description, with the keyboard alone
    page.focus("#f-issue-body")
    assert filed(page, lambda page: page.keyboard.press("Control+Enter")) == ["demo", "Add login", "Sign people in, again.", False, True, []]

    open_form(page)
    page.fill(TARGET, "   ")                                  # nothing but spaces is nothing typed
    page.uncheck("#f-issue-queue")
    assert filed(page) == ["demo", "Add login", "Sign people in.", False, False, []]
    done(page)


def test_a_typed_branch_is_the_seventh_argument_without_the_spaces_around_it(browser):
    page = open_board(browser)
    open_form(page)
    page.fill(TARGET, "try-x")
    assert filed(page) == ["demo", "Add login", "Sign people in.", False, True, [], "try-x"]
    assert page.inner_text("#toasts .toast.success") == "Filed #20 and queued it"
    assert page.is_hidden("#f-issue-modal")

    open_form(page, title="Plan logins", body="Everything about signing in.")
    page.click('#f-issue-kind [data-kind="prd"]')
    page.uncheck("#f-issue-queue")
    page.fill(TARGET, "  release/2.0\t ")
    assert filed(page) == ["demo", "Plan logins", "Everything about signing in.", True, False, [], "release/2.0"]
    done(page)


def test_the_field_is_empty_each_time_the_form_opens_after_filing_cancelling_or_from_a_draft(browser):
    page = open_board(browser)
    open_form(page)
    page.fill(TARGET, "try-x")
    assert filed(page)[6] == "try-x"                          # after an issue filed with a branch
    page.wait_for_selector("#f-issue-modal", state="hidden")
    open_form(page)
    assert page.input_value(TARGET) == ""

    page.fill(TARGET, "try-y")                                # after a branch typed and the form cancelled
    page.click("#f-issue-form [data-close]")
    page.wait_for_selector("#f-issue-modal", state="hidden")
    open_draft(page)                                          # also when what opens it is a draft
    assert page.input_value(TARGET) == "" and page.input_value("#f-issue-name") == "Drafted"
    assert filed(page) == ["demo", "Drafted", "Sign people in.", False, True, []]
    done(page)


def test_a_branch_name_the_api_refuses_is_said_and_the_form_stays_open_with_what_was_typed(browser):
    page = open_board(browser)
    open_form(page)
    page.fill(TARGET, "no such..branch")
    page.evaluate("""() => { window.refuse = "ValueError: 'no such..branch' is not a valid branch name."; }""")
    assert filed(page) == ["demo", "Add login", "Sign people in.", False, True, [], "no such..branch"]
    assert page.inner_text("#toasts .toast.error") == "'no such..branch' is not a valid branch name."
    assert page.locator("#toasts .toast.success").count() == 0
    assert page.is_visible("#f-issue-modal") and page.is_enabled("#f-issue-submit")
    assert [page.input_value(s) for s in ("#f-issue-name", "#f-issue-body", TARGET)] == ["Add login", "Sign people in.", "no such..branch"]

    page.evaluate("() => { window.refuse = ''; }")            # the name put right, the same form files it
    page.fill(TARGET, "try-x")
    assert filed(page)[6] == "try-x"
    page.wait_for_selector("#f-issue-modal", state="hidden")
    done(page)


def test_in_the_smallest_window_the_form_still_scrolls_to_its_buttons(browser):
    page = open_board(browser)
    page.set_viewport_size({"width": 900, "height": 600})     # the app's window is never smaller
    open_form(page)
    box = lambda selector: page.locator(selector).bounding_box()   # noqa: E731
    card = box("#f-issue-modal .modal-card")
    assert card["y"] >= 0 and card["y"] + card["height"] <= 600
    page.fill(TARGET, "try-x")
    assert filed(page)[6] == "try-x"                          # the button is below the fold of the form, and can be scrolled to
    done(page)
