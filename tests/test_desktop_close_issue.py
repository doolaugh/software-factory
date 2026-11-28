"""Closing an issue takes the tracker a few seconds: meanwhile the panel's "Close issue" button is a
disabled "Closing…" with a spinner, and nothing else can be started on the issue. The real index.html,
styles.css, app.js and factory.js in a headless Chromium with the Python side stubbed, the tracker's
answer held back until the test gives it. Skipped where Playwright has no browser to run."""

from pathlib import Path

import pytest

pytest.importorskip("playwright.sync_api")

UI = Path(__file__).parent.parent / "desktop" / "ui"

# What app.js and factory.js ask the Python side for (window.pywebview.api); anything else answers {}.
# Each read of an item or of the backlog comes back with a new title, so every refresh draws the panel again.
# factory_close_issue doesn't answer until window.answerClose() says how.
BRIDGE = """
const item = (id, status, more = {}) => ({ item_id: id, title: `Item ${id}`, status, kind: "task", blocked_by: [], plan_issues: [],
                                           priority: 3, attempts: 0, created_at: 1700000000, updated_at: 1700000000, events: [], ...more });
const items = [item("1", "READY"), item("3", "IN_REVIEW", { pr_number: 9 }), item("5", "FAILED", { error: "The checks never passed." })];
const project = { id: "demo", repo_url: "https://github.com/acme/demo", tracker_type: "github", trigger_label: "agent", max_agents: 2,
                  busy: 0, paused: false, has_backlog: true, counts: { READY: 1, IN_REVIEW: 1, FAILED: 1 } };
window.gone = []; window.asked = []; window.handed = []; window.reads = 0;
const backend = {
  get_settings: async () => ({ arn: "arn:aws:bedrock-agentcore:us-east-1:1:runtime/demo", region: "us-east-1", ui: {} }),
  list_sessions: async () => [], recent_repos: async () => [],
  check_connection: async () => ({ account: "1", runtime: { status: "READY" } }),
  factory_overview: async () => ({ connected: true, paused: false, projects: [project], working: [], needs: [] }),
  factory_board: async () => ({ items: items.filter((i) => !window.gone.includes(i.item_id)), hidden_done: 0 }),
  factory_backlog: async () => ({ supported: true, issues: window.gone.includes("7") ? [] : [{ id: "7", title: `For later, read ${++window.reads}`, labels: [], body: "", url: "" }] }),
  factory_item: async (pid, id) => ({ ...items.find((i) => i.item_id === id), title: `Item ${id}, read ${++window.reads}`, deps: [], deps_detail: [], plan_detail: [], plan: [], artifacts: [] }),
  factory_hand_off: async (pid, id) => { window.handed.push(id); return {}; },
  factory_close_issue: (pid, id, closePr) => new Promise((resolve, reject) => {
    window.asked.push([pid, id, closePr]);
    window.answerClose = (error) => {
      if (error) return reject(new Error(error));
      window.gone.push(id);
      resolve({ closed: true, pr_closed: closePr });
    };
  }),
};
window.pywebview = { api: new Proxy(backend, { get: (target, name) => target[name] || (async () => ({})) }) };
"""

# The panel's buttons as the person finds them: the title, the quiet "Close issue" (or "Closing…"), and which others can be pressed.
BUTTONS = """() => {
  const drawer = document.querySelector("#f-drawer"), head = drawer.querySelector(".dr-head");
  const close = [...head.querySelectorAll(".dr-quiet")].find((b) => /^Clos/.test(b.textContent));
  const box = close.getBoundingClientRect(), spinner = close.querySelector(".spinner"), style = getComputedStyle(close);
  const text = document.createRange();
  text.selectNodeContents(close.lastChild);
  const others = [...head.querySelectorAll(".dr-actions .btn, .dr-quiet")].filter((b) => b !== close);
  return {
    title: head.querySelector("h3").textContent,
    close: { label: close.textContent, disabled: close.disabled, height: box.height, cursor: style.cursor, background: style.backgroundColor,
             spinner: spinner && { width: spinner.getBoundingClientRect().width, height: spinner.getBoundingClientRect().height,
                                   gap: text.getBoundingClientRect().left - spinner.getBoundingClientRect().right,
                                   inside: spinner.getBoundingClientRect().top >= box.top && spinner.getBoundingClientRect().bottom <= box.bottom } },
    enabled: others.filter((b) => !b.disabled).map((b) => b.textContent.trim()),
    disabled: others.filter((b) => b.disabled).map((b) => b.textContent.trim()),
    leave: !head.querySelector('[data-item-action="close"]').disabled,   // the panel's own ✕
  };
}"""

# Each panel: the card that opens it, the issue, the buttons beside "Close issue", and whether the dialog offers to close a pull request.
PANELS = {
    "item": ('.f-card[data-item="3"]', "3", ["Review and merge", "Request changes", "Try it locally", "Move to backlog"], True),
    "failed item": ('.f-card[data-item="5"]', "5", ["Retry", "Retry with instructions", "Move to backlog"], False),
    "backlog": ('.f-card[data-backlog-card="7"]', "7", ["Hand to agents", "Plan as PRD"], False),
}


def open_panel(browser, card):
    page = browser.new_page(viewport={"width": 1500, "height": 700})
    page.errors = []
    page.on("pageerror", lambda e: page.errors.append(str(e)))
    page.add_init_script(BRIDGE)
    page.goto((UI / "index.html").as_uri())
    page.wait_for_selector(".board .f-card[data-backlog-card]")   # the board and the backlog have both loaded
    page.click(card)
    page.wait_for_selector("#f-drawer:not([hidden]) .dr-quiet")
    return page


def buttons(page):
    return page.evaluate(BUTTONS)


def ask_to_close(page, confirm=True):
    """Press the panel's Close issue, then the dialog's Close issue or its Keep it."""
    page.click('#f-drawer .dr-quiet:text-is("Close issue")')
    page.wait_for_selector("#confirm-modal:not([hidden])")
    page.click("#confirm-ok" if confirm else "#confirm-no")


def refresh(page):
    """What the board's periodic refresh does, without waiting for it: every read again, and the panel drawn from them."""
    before = buttons(page)["title"]
    page.evaluate("document.dispatchEvent(new Event('visibilitychange'))")
    page.wait_for_function("(before) => document.querySelector('#f-drawer .dr-head h3')?.textContent !== before", arg=before)
    return buttons(page)


@pytest.mark.parametrize("which", list(PANELS))
def test_the_button_says_closing_and_nothing_else_can_be_started_until_the_tracker_answers(browser, which):
    card, issue, others, has_pr = PANELS[which]
    page = open_panel(browser, card)
    idle = buttons(page)
    assert idle["close"] | {"height": 0} == {"label": "Close issue", "disabled": False, "height": 0, "cursor": "pointer",
                                              "background": "rgba(0, 0, 0, 0)", "spinner": None}
    assert (idle["enabled"], idle["disabled"]) == (others, [])

    # Keep it: nothing is asked of the tracker and the button never changes.
    ask_to_close(page, confirm=False)
    assert buttons(page) == idle and page.evaluate("window.asked") == []

    # Confirmed: at once the button is a disabled "Closing…" with a spinner, and the other actions can't be pressed.
    ask_to_close(page)
    page.wait_for_function("window.asked.length === 1")
    busy = buttons(page)
    assert page.evaluate("window.asked") == [["demo", issue, has_pr]]
    assert (busy["close"]["label"], busy["close"]["disabled"], busy["close"]["cursor"]) == ("Closing…", True, "default")
    assert (busy["enabled"], busy["disabled"], busy["leave"]) == ([], others, True)
    # The spinner is 12px beside the 12.5px label, a small gap between them, and the button is no taller for it.
    spinner = busy["close"]["spinner"]
    assert (spinner["width"], spinner["height"], spinner["inside"]) == (12, 12, True) and 4 <= spinner["gap"] <= 8
    assert busy["close"]["height"] == idle["close"]["height"]
    # Disabled, it doesn't light up under the pointer as the idle button does.
    page.hover("#f-drawer .dr-quiet:has(.spinner)", force=True)
    assert buttons(page)["close"]["background"] == "rgba(0, 0, 0, 0)"

    # The board's refresh draws the panel again from what it read: still closing. Pressing does nothing.
    again = refresh(page)
    assert again["title"] != busy["title"] and again | {"title": ""} == busy | {"title": ""}
    page.click("#f-drawer .dr-quiet:has(.spinner)", force=True)
    page.click(f'#f-drawer :text-is("{others[0]}")', force=True)
    if which == "backlog":   # its card on the board has a "Hand to agents" of its own
        page.click('.f-card[data-backlog-card="7"] [data-backlog="hand"]')
    assert page.evaluate("[window.asked.length, window.handed.length]") == [1, 0]
    assert page.locator("#confirm-modal:not([hidden]), .modal:not([hidden])").count() == 0

    # The tracker refuses: the error shows as it always did, and the button is an ordinary "Close issue" again.
    page.evaluate("window.answerClose('GitHub said no')")
    page.wait_for_selector('#f-drawer .dr-quiet:text-is("Close issue")')
    assert page.inner_text(".toast.error") == "GitHub said no"
    failed = buttons(page)
    assert failed | {"title": ""} == idle | {"title": ""}

    # Asked again, the tracker closes it: a toast, the panel closes and the issue leaves the board.
    ask_to_close(page)
    page.wait_for_function("window.asked.length === 2")
    assert buttons(page)["close"]["label"] == "Closing…"
    page.evaluate("window.answerClose()")
    page.wait_for_selector("#f-drawer", state="hidden")
    page.wait_for_selector(card, state="detached")
    assert f"Closed #{issue}" in page.inner_text("#toasts")
    assert page.errors == []
    page.close()


def test_closing_one_issue_leaves_another_issues_panel_alone(browser):
    page = open_panel(browser, PANELS["item"][0])
    ask_to_close(page)
    page.wait_for_function("window.asked.length === 1")
    # On to another item while the tracker is still at it: that one's buttons are its own.
    page.click('.f-card[data-item="5"]')
    page.wait_for_selector('#f-drawer .dr-actions :text-is("Retry")')
    other = buttons(page)
    assert (other["close"]["label"], other["close"]["disabled"], other["disabled"]) == ("Close issue", False, [])
    # Back on the one being closed, it still says so.
    page.click('.f-card[data-item="3"]')
    page.wait_for_selector("#f-drawer .dr-quiet .spinner")
    assert buttons(page)["close"]["label"] == "Closing…"
    assert page.errors == []
    page.close()
