"""The issue form's Depends on field: choosing the open issues a new one waits for, and what filing it sends.
The real index.html, styles.css, app.js and factory.js in a headless Chromium with the Python side stubbed.
Skipped where Playwright has no browser to run."""

import json
from pathlib import Path

import pytest

pytest.importorskip("playwright.sync_api")

UI = Path(__file__).parent.parent / "desktop" / "ui"
FIELD, INPUT, LIST = "#f-issue-deps", "#f-issue-deps-input", "#f-issue-deps-list"

# What app.js and factory.js ask the Python side for (window.pywebview.api); anything else answers {}.
# The board has three open items (#1, #2, #3), a finished one (#4) and a cancelled one (#5); the backlog has #10 and #11.
# window.filed is every factory_create_issue call, window.answer what the next one returns, window.draft what the
# model drafts from the board's box, window.backlogs the `force` of every read of the backlog.
BRIDGE = """
const item = (id, status, title) => ({ item_id: id, title, status, kind: "task", blocked_by: [], plan_issues: [], labels: [],
                                       priority: 3, attempts: 0, created_at: 1700000000, updated_at: 1700000000, events: [] });
const items = [item("1", "READY", "Add the users table"), item("2", "RUNNING", "Add sessions"), item("3", "IN_REVIEW", "Login page"),
               item("4", "DONE", "Add the schema"), item("5", "CANCELLED", "Add the old login")];
const backlog = [{ id: "10", title: "Add password reset" }, { id: "11", title: "Audit log" }];
const project = { id: "demo", repo_url: "https://github.com/acme/demo", tracker_type: "github", trigger_label: "agent", max_agents: 2,
                  busy: 1, paused: false, has_backlog: HAS_BACKLOG, can_depend: CAN_DEPEND, counts: { READY: 1, IN_REVIEW: 1, FAILED: 0 } };
window.filed = []; window.answer = null; window.draft = null; window.backlogs = [];
const backend = {
  get_settings: async () => ({ arn: "arn:aws:bedrock-agentcore:us-east-1:1:runtime/demo", region: "us-east-1", ui: {} }),
  list_sessions: async () => [], recent_repos: async () => [],
  check_connection: async () => ({ account: "1", runtime: { status: "READY" } }),
  factory_overview: async () => ({ connected: true, paused: false, projects: [project], working: [], needs: [] }),
  factory_board: async () => ({ items, hidden_done: 0 }),
  factory_backlog: async (pid, force) => { window.backlogs.push(!!force); return HAS_BACKLOG ? { supported: true, issues: backlog } : { supported: false, issues: [] }; },
  assistant_draft_issue: async (pid, text) => ({ title: "Drafted", body: text, kind: "task", model_id: "a-model", ...window.draft }),
  factory_create_issue: async (...args) => {
    window.filed.push(args);
    return window.answer || { item_id: "20", url: "https://github.com/acme/demo/issues/20", queued: !!args[4], linked: args[5] || [], unlinked: [], refused: "" };
  },
};
window.pywebview = { api: new Proxy(backend, { get: (target, name) => target[name] || (async () => ({})) }) };
"""


def open_board(browser, can_depend=True, has_backlog=True):
    """The app on its one project's Board tab, with the board and (where the tracker lists one) the backlog loaded."""
    page = browser.new_page(viewport={"width": 1300, "height": 800})
    page.errors = []
    page.on("pageerror", lambda e: page.errors.append(str(e)))
    page.add_init_script(f"const CAN_DEPEND = {json.dumps(can_depend)}, HAS_BACKLOG = {json.dumps(has_backlog)};{BRIDGE}")
    page.goto((UI / "index.html").as_uri())
    page.wait_for_selector('.board .f-card[data-item="1"]')
    if has_backlog:
        page.wait_for_selector('.board [data-backlog-card="10"]')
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


def offered(page, typed):
    """The issues the field lists when `typed` is typed into it, in the order listed. With nothing typed, the ones
    it lists when it is clicked."""
    page.fill(INPUT, typed)
    if not typed:
        page.click(INPUT)
    return page.locator(f"{LIST}:not([hidden]) [data-dep-pick]").evaluate_all("rows => rows.map((r) => r.dataset.depPick)")


def chips(page):
    return page.locator(f"{FIELD} .f-dep").evaluate_all("chips => chips.map((c) => c.innerText.replace(/\\s+/g, ' ').trim())")


def submit(page):
    """File what the form holds; the arguments factory_create_issue was called with."""
    before = page.evaluate("window.filed.length")
    page.click("#f-issue-submit")
    page.wait_for_function("n => window.filed.length > n", arg=before)
    page.wait_for_selector("#toasts .toast")
    return page.evaluate("window.filed[window.filed.length - 1]")


def done(page):
    assert page.errors == []
    page.close()


def test_the_field_offers_the_open_issues_of_the_board_and_the_backlog_by_number_or_title(browser):
    page = open_board(browser)
    open_form(page)
    assert page.is_visible(FIELD) and page.inner_text("#f-issue-deps-label") == "Depends on"
    # It is below the description and above the switch that hands the issue over.
    tops = [page.locator(s).bounding_box()["y"] for s in ("#f-issue-body", FIELD, "#f-issue-queue")]
    assert tops == sorted(tops)
    assert chips(page) == [] and page.is_hidden(LIST)

    assert offered(page, "1") == ["1", "10", "11"]            # the number itself first, then the numbers that start with it
    assert offered(page, "#10") == ["10"]
    assert offered(page, "add") == ["1", "2", "10"]           # part of a title, in any case: the finished #4 and the cancelled #5 are not offered
    assert offered(page, "LOG") == ["3", "11"]
    assert offered(page, "4") == [] and offered(page, "5") == [] and offered(page, "schema") == []
    assert page.inner_text(LIST) == "No open issue matches."
    assert offered(page, "") == ["1", "2", "3", "10", "11"]   # every open issue: the board's, then the backlog's
    assert page.inner_text(f'{LIST} [data-dep-pick="10"]').split() == ["#10", "Add", "password", "reset"]
    done(page)


def test_without_a_backlog_listing_the_board_alone_is_offered(browser):
    page = open_board(browser, has_backlog=False)
    open_form(page)
    assert offered(page, "") == ["1", "2", "3"] and offered(page, "1") == ["1"]
    done(page)


def test_a_tracker_without_dependencies_has_no_field_and_files_without_any(browser):
    page = open_board(browser, can_depend=False)
    open_draft(page, depends_on=["10"])
    assert page.is_hidden(FIELD) and page.is_hidden(INPUT)
    assert submit(page) == ["demo", "Drafted", "Sign people in.", False, True, []]
    assert page.inner_text("#toasts .toast.success") == "Filed #20 and queued it"
    done(page)


def test_two_chosen_issues_are_sent_as_depends_on_and_the_description_goes_as_typed(browser):
    page = open_board(browser)
    body = "Sign people in.\n\nSee #10 and #2 for the tables."
    open_form(page, body=body)
    assert offered(page, "reset") == ["10"]
    page.click(f'{LIST} [data-dep-pick="10"]')                # with the mouse
    assert chips(page) == ["#10 Add password reset"] and page.input_value(INPUT) == "" and page.is_hidden(LIST)
    assert page.evaluate("document.activeElement.id") == INPUT.lstrip("#")
    page.keyboard.type("2")                                   # and from the keyboard: Enter chooses, and does not file the issue
    page.keyboard.press("Enter")
    assert chips(page) == ["#10 Add password reset", "#2 Add sessions"]
    assert page.evaluate("window.filed.length") == 0 and page.is_visible("#f-issue-modal")
    assert offered(page, "") == ["1", "3", "11"]              # what is chosen is not offered again
    page.keyboard.press("Escape")                             # closes the list, which is over the buttons, and not the form

    assert submit(page) == ["demo", "Add login", body, False, True, ["10", "2"]]
    assert page.inner_text("#toasts .toast.success") == "Filed #20 and queued it"
    assert page.is_hidden("#f-issue-modal")
    done(page)


def test_the_keyboard_moves_through_the_matches_and_escape_closes_the_list_not_the_form(browser):
    page = open_board(browser)
    open_form(page)
    assert offered(page, "a") == ["1", "2", "3", "10", "11"]
    active = f"document.querySelector('{LIST} [aria-selected=true]').dataset.depPick"
    assert page.evaluate(active) == "1" and page.get_attribute(INPUT, "aria-expanded") == "true"
    page.keyboard.press("ArrowDown")
    page.keyboard.press("ArrowDown")
    assert page.evaluate(active) == "3"
    assert page.get_attribute(INPUT, "aria-activedescendant") == page.get_attribute(f'{LIST} [data-dep-pick="3"]', "id")
    page.keyboard.press("ArrowUp")
    page.keyboard.press("Enter")
    assert chips(page) == ["#2 Add sessions"]
    page.keyboard.type("log")
    assert page.is_visible(LIST)
    page.keyboard.press("Escape")
    assert page.is_hidden(LIST) and page.is_visible("#f-issue-modal") and page.get_attribute(INPUT, "aria-expanded") == "false"
    page.keyboard.press("Enter")                              # nothing is listed: nothing is chosen, nothing is filed
    assert chips(page) == ["#2 Add sessions"] and page.evaluate("window.filed.length") == 0
    page.fill(INPUT, "")
    page.keyboard.press("Backspace")                          # in the empty input, it takes the last chip off
    assert chips(page) == []
    done(page)


def test_in_the_smallest_window_the_list_stays_inside_the_form_and_the_form_scrolls_to_its_buttons(browser):
    page = open_board(browser)
    page.set_viewport_size({"width": 900, "height": 600})     # the app's window is never smaller
    open_form(page)
    assert offered(page, "") == ["1", "2", "3", "10", "11"]
    box = lambda selector: page.locator(selector).bounding_box()   # noqa: E731
    card, shown = box("#f-issue-modal .modal-card"), box(LIST)
    assert card["y"] >= 0 and card["y"] + card["height"] <= 600
    assert card["y"] <= shown["y"] and shown["y"] + shown["height"] <= card["y"] + card["height"]
    assert shown["y"] + shown["height"] <= box(INPUT)["y"]    # no room under the input: it opened above it
    page.keyboard.press("Enter")
    assert submit(page)[5] == ["1"]                           # the button is below the fold of the form, and can be scrolled to
    done(page)


def test_a_draft_preselects_its_dependencies_among_the_choices_and_one_can_be_removed(browser):
    page = open_board(browser)
    open_draft(page, depends_on=["10", "11"])
    assert chips(page) == ["#10 Add password reset", "#11 Audit log"]
    page.click(f'{FIELD} [data-dep-remove="10"]')
    assert chips(page) == ["#11 Audit log"] and offered(page, "10") == ["10"]
    assert submit(page) == ["demo", "Drafted", "Sign people in.", False, True, ["11"]]
    done(page)


def test_a_draft_cannot_preselect_what_is_not_offered_and_the_field_is_reset_each_time(browser):
    page = open_board(browser)
    open_draft(page, depends_on=["2", "4", "5", "99"])        # one open item; a finished one, a cancelled one and no such issue
    assert chips(page) == ["#2 Add sessions"]
    page.fill(INPUT, "users")
    page.click("#f-issue-form [data-close]")
    page.wait_for_selector("#f-issue-modal", state="hidden")
    open_form(page)
    assert chips(page) == [] and page.input_value(INPUT) == "" and page.is_hidden(LIST)
    assert submit(page) == ["demo", "Add login", "Sign people in.", False, True, []]
    done(page)


def test_a_link_that_could_not_be_set_is_named_with_its_reason_and_the_backlog_is_read_again(browser):
    page = open_board(browser)
    open_form(page)
    for issue in ("10", "11"):
        assert offered(page, issue) == [issue]
        page.keyboard.press("Enter")
    page.evaluate("""() => { window.backlogs = []; window.answer = { item_id: "20", url: "", queued: false, linked: ["10"],
                             unlinked: [{ id: "11", reason: "the token may not link issues" }], refused: "" }; }""")
    assert submit(page)[5] == ["10", "11"]
    said = page.inner_text("#toasts .toast.error")
    assert said == "Filed #20, but it was not handed to the agents: it could not be set to depend on #11 (the token may not link issues). It is in the backlog."
    assert page.locator("#toasts .toast.success").count() == 0 and page.is_hidden("#f-issue-modal")
    page.wait_for_function("window.backlogs.includes(true)")  # the backlog, where the issue now is, was read from the tracker again
    done(page)


def test_an_issue_the_tracker_would_not_label_once_linked_is_not_said_to_be_queued(browser):
    page = open_board(browser)
    open_form(page)
    page.evaluate("""() => { window.answer = { item_id: "20", url: "", queued: false, linked: [], unlinked: [], refused: "HTTPError: 403" }; }""")
    submit(page)
    said = page.inner_text("#toasts .toast.error")
    assert "Filed #20, but it was not handed to the agents" in said and "HTTPError: 403" in said
    assert page.locator("#toasts .toast.success").count() == 0
    done(page)
