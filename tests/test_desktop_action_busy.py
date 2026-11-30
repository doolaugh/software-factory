"""Every button that calls the factory says so while its call runs: it is disabled and shows a spinner with a
short word for what is happening, from the click until the call returns, whether that worked or failed. The
state is read from F.busy each time a view is drawn (actionBtn in factory.js), so it is still there after the
board's periodic refresh has painted everything again, and after a panel was closed and reopened. The real
index.html, styles.css, app.js and factory.js in a headless Chromium with the Python side stubbed, each
answer of the factory held back until the test gives it. Skipped where Playwright has no browser to run."""

from pathlib import Path

import pytest

pytest.importorskip("playwright.sync_api")

UI = Path(__file__).parent.parent / "desktop" / "ui"

# What app.js and factory.js ask the Python side for (window.pywebview.api); anything else answers {}.
# Each read of an item or of the backlog comes back with a new title, so every refresh draws the views again.
# The calls that change something don't answer until window.answer() says how: with an error, or with nothing
# for "it worked", and then the pretend factory changes the way the real one would.
BRIDGE = """
const item = (id, status, more = {}) => ({ item_id: id, title: `Item ${id}`, status, kind: "task", blocked_by: [], plan_issues: [],
                                           priority: 3, attempts: 0, created_at: 1700000000, updated_at: 1700000000, events: [], ...more });
const state = {
  items: [item("1", "READY"), item("2", "RUNNING", { phase: "coding", claimed_at: 1700000000 }),
          item("3", "IN_REVIEW", { awaiting_approval: true, branch: "factory/3-item" }), item("4", "IN_REVIEW", { pr_number: 9, automerge: true }),
          item("5", "FAILED", { error: "The checks never passed." })],
  backlog: [{ id: "7", title: "For later", labels: [], body: "", url: "" }, { id: "8", title: "A big one", labels: [], body: "", url: "", prd: true }],
};
const find = (id) => state.items.find((i) => i.item_id === id);
const drop = (id) => { state.items = state.items.filter((i) => i.item_id !== id); };
const project = { id: "demo", repo_url: "https://github.com/acme/demo", tracker_type: "github", trigger_label: "agent", max_agents: 2,
                  busy: 1, paused: false, has_backlog: true, counts: { READY: 1, CLAIMED: 0, RUNNING: 1, IN_REVIEW: 1, FAILED: 1 } };
window.asked = []; window.reads = 0;
const held = (name, change) => (...args) => new Promise((resolve, reject) => {
  window.asked.push([name, ...args]);
  window.answer = (error) => (error ? reject(new Error(error)) : resolve(change(...args)));
});
const backend = {
  get_settings: async () => ({ arn: "arn:aws:bedrock-agentcore:us-east-1:1:runtime/demo", region: "us-east-1", ui: {} }),
  list_sessions: async () => [], recent_repos: async () => [],
  check_connection: async () => ({ account: "1", runtime: { status: "READY" } }),
  factory_overview: async () => ({ connected: true, paused: false, projects: [project], working: [], needs: [] }),
  factory_board: async () => ({ items: state.items.map((i) => ({ ...i })), hidden_done: 0 }),
  factory_backlog: async () => ({ supported: true, issues: state.backlog.map((i) => ({ ...i, title: `${i.title}, read ${++window.reads}` })) }),
  factory_item: async (pid, id) => ({ ...find(id), title: `Item ${id}, read ${++window.reads}`, deps: [], deps_detail: [], plan_detail: [], plan: [], artifacts: [] }),
  factory_live: async () => ({ entries: [] }),
  factory_review: async () => ({ diff: "", base: "main", checks: [], state: "branch", pr_number: null }),
  factory_hand_off: held("hand_off", (pid, id, prd) => {
    const issue = state.backlog.find((i) => i.id === id);
    state.backlog = state.backlog.filter((i) => i.id !== id);
    state.items.push(item(id, "READY", { kind: prd || issue.prd ? "prd" : "task" }));
    return {};
  }),
  factory_retry: held("retry", (pid, id) => { Object.assign(find(id), { status: "READY", error: "" }); return {}; }),
  factory_cancel: held("cancel", (pid, id) => {
    const was = find(id).status;
    drop(id);
    state.backlog.push({ id, title: `Item ${id}`, labels: [], body: "", url: "" });
    return { was: was === "RUNNING" ? "working" : "queued", sandbox_stopped: true };
  }),
  factory_merge_queue: async () => ({ stopped: [] }),
  factory_stop_merge_all: held("stop_merge_all", () => { find("4").automerge = false; return {}; }),
  factory_sync: held("sync", () => ({ synced: 1, started: 0 })),
  factory_pause: held("pause", (pid, on) => { project.paused = on; return {}; }),
  factory_open_pr: held("open_pr", (pid, id) => { Object.assign(find(id), { awaiting_approval: false, pr_number: 12 }); return { pr_number: 12 }; }),
};
window.pywebview = { api: new Proxy(backend, { get: (target, name) => target[name] || (async () => ({})) }) };
"""

# A control as the person finds it: what it says, whether it spins, whether it can be pressed. A pill on a
# backlog card is not a button (it sits inside the card's), so "can't be pressed" is aria-disabled there.
LOOK = """(selector) => {
  const el = document.querySelector(selector);
  return el && { label: el.textContent.trim(), spinner: !!el.querySelector(".spinner"), busy: el.getAttribute("aria-busy") === "true",
                 disabled: el.matches(":disabled, [aria-disabled='true']") };
}"""
IDLE = {"spinner": False, "busy": False, "disabled": False}
BUSY = {"spinner": True, "busy": True, "disabled": True}


def open_board(browser):
    page = browser.new_page(viewport={"width": 1500, "height": 700})
    page.errors = []
    page.on("pageerror", lambda e: page.errors.append(str(e)))
    page.add_init_script(BRIDGE)
    page.goto((UI / "index.html").as_uri())
    page.wait_for_selector(".board .f-card[data-backlog-card]")   # the board and the backlog have both loaded
    return page


def look(page, selector):
    return page.evaluate(LOOK, selector)


def asked(page):
    return page.evaluate("window.asked")


def refresh(page, changes):
    """What the board's periodic refresh does, without waiting for it: every read again, and every view drawn
    from them. `changes` is something whose text a new read changes."""
    before = page.inner_text(changes)
    page.evaluate("document.dispatchEvent(new Event('visibilitychange'))")
    page.wait_for_function("([selector, before]) => { const el = document.querySelector(selector); return el && el.innerText !== before; }",
                           arg=[changes, before])


def open_panel(page, card):
    """Open a card's panel by its title: a backlog card's pill is an action of its own."""
    page.click(f"{card} .f-card-title")
    page.wait_for_selector("#f-drawer:not([hidden]) .dr-actions")


def close_panel(page):
    page.click('#f-drawer [data-item-action="close"]')
    page.wait_for_selector("#f-drawer", state="hidden")


CARD_7, ROW_7 = '.f-card[data-backlog-card="7"]', '.f-all-row[data-backlog-card="7"]'
PILL_7, PILL_8 = f"{CARD_7} .f-hand", '.f-card[data-backlog-card="8"] .f-hand'
PANEL_HAND, PANEL_PRD = '#f-drawer [data-backlog="hand"]', '#f-drawer [data-backlog="prd"]'


def test_a_backlog_cards_pill_spins_until_the_hand_off_returns_and_is_usable_again_when_it_failed(browser):
    page = open_board(browser)
    assert look(page, PILL_7) == IDLE | {"label": "Hand to agents"} and look(page, PILL_8) == IDLE | {"label": "Plan it"}

    # Pressed: at once the pill is a spinner beside "Handing over…" and can't be pressed. The other issue's is its own.
    page.click(PILL_8)
    page.wait_for_function("window.asked.length === 1")
    assert asked(page) == [["hand_off", "demo", "8", False]]
    assert look(page, PILL_8) == BUSY | {"label": "Handing over…"} and look(page, PILL_7) == IDLE | {"label": "Hand to agents"}
    box = page.evaluate("""(selector) => {
      const pill = document.querySelector(selector).getBoundingClientRect(), spinner = document.querySelector(`${selector} .spinner`).getBoundingClientRect();
      const card = document.querySelector(selector).closest(".f-card").getBoundingClientRect();
      return { spinner: [spinner.width, spinner.height], inside: spinner.left >= pill.left && spinner.right <= pill.right, fits: pill.right <= card.right };
    }""", PILL_8)
    assert box == {"spinner": [10, 10], "inside": True, "fits": True}

    # The board's refresh paints every card again from what it read: still handing over. A second press starts
    # nothing, and doesn't open the issue's panel either.
    refresh(page, f"{CARD_7} .f-card-title")
    assert look(page, PILL_8) == BUSY | {"label": "Handing over…"}
    page.click(PILL_8)
    assert len(asked(page)) == 1 and page.is_hidden("#f-drawer")
    # Its panel, opened meanwhile, says the same: the state is the action's, not one button's.
    open_panel(page, '.f-card[data-backlog-card="8"]')
    assert look(page, PANEL_HAND) == BUSY | {"label": "Handing over…"}
    close_panel(page)

    # The tracker refuses: the error shows as it always did, and the pill is an ordinary "Plan it" again.
    page.evaluate("window.answer('The tracker said no')")
    page.wait_for_selector(f"{PILL_8}:not([aria-busy])")
    assert page.inner_text(".toast.error") == "The tracker said no"
    assert look(page, PILL_8) == IDLE | {"label": "Plan it"}

    # Pressed again, it goes through: the card leaves the backlog for the Queued column.
    page.click(PILL_8)
    page.wait_for_function("window.asked.length === 2")
    assert look(page, PILL_8) == BUSY | {"label": "Handing over…"}
    page.evaluate("window.answer()")
    page.wait_for_selector('.f-card[data-backlog-card="8"]', state="detached")
    page.wait_for_selector('.c-queued .f-card[data-item="8"]')
    assert "#8 is queued for planning" in page.inner_text("#toasts")
    assert page.errors == []
    page.close()


def test_a_row_of_the_backlogs_see_all_list_does_the_same(browser):
    page = open_board(browser)
    page.click('.c-backlog [data-see-all="backlog"]')
    page.wait_for_selector(f"{ROW_7} .f-hand")
    assert look(page, f"{ROW_7} .f-hand") == IDLE | {"label": "Hand to agents"}
    page.click(f"{ROW_7} .f-hand")
    page.wait_for_function("window.asked.length === 1")
    assert look(page, f"{ROW_7} .f-hand") == BUSY | {"label": "Handing over…"}
    refresh(page, f"{ROW_7} .t")
    assert look(page, f"{ROW_7} .f-hand") == BUSY | {"label": "Handing over…"}
    page.click(f"{ROW_7} .f-hand")
    assert len(asked(page)) == 1 and page.is_hidden("#f-drawer")

    page.evaluate("window.answer('The tracker said no')")
    page.wait_for_selector(f"{ROW_7} .f-hand:not([aria-busy])")
    assert page.inner_text(".toast.error") == "The tracker said no"
    assert look(page, f"{ROW_7} .f-hand") == IDLE | {"label": "Hand to agents"}

    page.click(f"{ROW_7} .f-hand")
    page.wait_for_function("window.asked.length === 2")
    page.evaluate("window.answer()")
    page.wait_for_selector(ROW_7, state="detached")
    assert "#7 handed to the agents" in page.inner_text("#toasts")
    assert page.errors == []
    page.close()


@pytest.mark.parametrize("pressed, other, prd", [(PANEL_HAND, PANEL_PRD, False), (PANEL_PRD, PANEL_HAND, True)])
def test_the_backlog_panels_button_spins_and_still_does_after_the_panel_was_closed_and_reopened(browser, pressed, other, prd):
    page = open_board(browser)
    open_panel(page, CARD_7)
    labels = {PANEL_HAND: "Hand to agents", PANEL_PRD: "Plan as PRD"}
    assert look(page, pressed) == IDLE | {"label": labels[pressed]} and look(page, other) == IDLE | {"label": labels[other]}

    # The button pressed is the one that spins. The other way of handing the issue over waits, as it always
    # did (a press on it was ignored); the issue's card on the board says it is being handed over too.
    page.click(pressed)
    page.wait_for_function("window.asked.length === 1")
    assert asked(page) == [["hand_off", "demo", "7", prd]]
    busy = BUSY | {"label": "Handing over…"}
    waits = IDLE | {"label": labels[other], "disabled": True}
    assert look(page, pressed) == busy and look(page, other) == waits and look(page, PILL_7) == busy

    refresh(page, "#f-drawer .dr-head h3")
    assert look(page, pressed) == busy and look(page, other) == waits
    for selector in (pressed, other, PILL_7):
        page.click(selector, force=True)
    assert len(asked(page)) == 1

    # Closed and opened again while the tracker is still at it: the button is drawn busy from the start.
    close_panel(page)
    assert look(page, PILL_7) == busy
    open_panel(page, CARD_7)
    assert look(page, pressed) == busy and look(page, other) == waits

    page.evaluate("window.answer('The tracker said no')")
    page.wait_for_selector(f"{pressed}:not([disabled])")
    assert page.inner_text(".toast.error") == "The tracker said no"
    assert look(page, pressed) == IDLE | {"label": labels[pressed]} and look(page, other) == IDLE | {"label": labels[other]}
    assert look(page, PILL_7) == IDLE | {"label": "Hand to agents"}

    page.click(pressed)
    page.wait_for_function("window.asked.length === 2")
    page.evaluate("window.answer()")
    page.wait_for_selector("#f-drawer", state="hidden")
    page.wait_for_selector(CARD_7, state="detached")
    assert ("#7 is queued for planning" if prd else "#7 handed to the agents") in page.inner_text("#toasts")
    assert page.errors == []
    page.close()


RETRY = '#f-drawer [data-item-action="retry"]'
OTHERS = """() => [...document.querySelectorAll("#f-drawer .dr-actions .btn, #f-drawer .dr-quiet")].filter((b) => !b.querySelector(".spinner"))
                 .map((b) => [b.textContent.trim(), b.disabled])"""


def test_retry_spins_until_the_item_is_read_back_and_is_usable_again_when_it_failed(browser):
    page = open_board(browser)
    open_panel(page, '.f-card[data-item="5"]')
    assert look(page, RETRY) == IDLE | {"label": "Retry"}
    others = page.evaluate(OTHERS)
    assert others == [["Retry", False], ["Retry with instructions", False], ["Move to backlog", False], ["Close issue", False]]

    # Pressed from the keyboard: a disabled "Retrying…" with a spinner, and the buttons beside it are as they were.
    page.focus(RETRY)
    page.keyboard.press("Enter")
    page.wait_for_function("window.asked.length === 1")
    assert asked(page) == [["retry", "demo", "5"]]
    assert look(page, RETRY) == BUSY | {"label": "Retrying…"}
    assert page.evaluate(OTHERS) == others[1:]
    size = page.evaluate("(selector) => { const box = document.querySelector(`${selector} .spinner`).getBoundingClientRect(); return [box.width, box.height]; }", RETRY)
    assert size == [12, 12]

    # Through the board's refresh, a second press, and the panel being closed and opened again.
    refresh(page, "#f-drawer .dr-head h3")
    assert look(page, RETRY) == BUSY | {"label": "Retrying…"}
    page.click(RETRY, force=True)
    close_panel(page)
    open_panel(page, '.f-card[data-item="5"]')
    assert look(page, RETRY) == BUSY | {"label": "Retrying…"}
    # Another item's panel has nothing to do with it.
    open_panel(page, '.f-card[data-item="1"]')
    assert all(not disabled for _, disabled in page.evaluate(OTHERS)) and page.locator("#f-drawer .dr-head .spinner").count() == 0
    assert len(asked(page)) == 1

    # The factory refuses: the error shows as it always did and Retry is back.
    open_panel(page, '.f-card[data-item="5"]')
    page.evaluate("window.answer('It cannot be retried')")
    page.wait_for_selector(f"{RETRY}:not([disabled])")
    assert page.inner_text(".toast.error") == "It cannot be retried"
    assert look(page, RETRY) == IDLE | {"label": "Retry"} and page.evaluate(OTHERS) == others

    # Again, and it is queued: the panel shows the item where it stands now, with no Retry in between.
    page.click(RETRY)
    page.wait_for_function("window.asked.length === 2")
    page.evaluate("""() => {
      window.seen = [];
      new MutationObserver(() => window.seen.push(document.querySelector('#f-drawer [data-item-action="retry"]')?.textContent.trim() || null))
        .observe(document.querySelector("#f-drawer"), { childList: true, subtree: true });
      window.answer();
    }""")
    page.wait_for_selector('#f-drawer [data-item-action="stop"]')
    assert "Retry" not in page.evaluate("window.seen") and look(page, RETRY) is None
    assert look(page, '#f-drawer [data-item-action="stop"]') == IDLE | {"label": "Remove from queue"}
    assert "#5 is queued again" in page.inner_text("#toasts")
    assert page.errors == []
    page.close()


def test_the_keyboard_is_back_on_the_button_when_the_call_failed(browser):
    page = open_board(browser)
    open_panel(page, '.f-card[data-item="5"]')
    page.focus(RETRY)
    page.keyboard.press("Enter")
    page.wait_for_function("window.asked.length === 1")
    page.evaluate("window.answer('It cannot be retried')")
    page.wait_for_selector(f"{RETRY}:not([disabled])")
    assert page.evaluate("document.activeElement.dataset.itemAction") == "retry"
    # A card's pill is pressed with the keyboard on its card: it stays there while the board is painted again.
    close_panel(page)
    page.click(PILL_7)
    page.wait_for_function("window.asked.length === 2")
    assert page.evaluate("document.activeElement.dataset.backlogCard") == "7"
    page.evaluate("window.answer('The tracker said no')")
    page.wait_for_selector(f"{PILL_7}:not([aria-busy])")
    assert page.evaluate("document.activeElement.dataset.backlogCard") == "7"
    assert page.errors == []
    page.close()


# The actions that ask first: the item's card, the button, what it says idle and busy, the dialog's two answers, and what the toast says after.
ASKED_FIRST = {
    "stop agent": ("2", "stop", "Stop agent", "Stopping…", "Keep working", "Stopped the agent on #2"),
    "remove from queue": ("1", "stop", "Remove from queue", "Removing…", "Keep it queued", "#1 is out of the queue"),
    "move to backlog": ("5", "cancel", "Move to backlog", "Moving…", "Keep it", "#5 is back in the backlog"),
}


@pytest.mark.parametrize("which", list(ASKED_FIRST))
def test_an_action_that_asks_first_spins_only_once_it_was_confirmed(browser, which):
    issue, action, label, working, keep, done = ASKED_FIRST[which]
    button = f'#f-drawer [data-item-action="{action}"]'
    page = open_board(browser)
    open_panel(page, f'.f-card[data-item="{issue}"]')
    assert look(page, button) == IDLE | {"label": label}

    # The dialog is open, then turned down: the button never changes and nothing is asked of the factory.
    page.click(button)
    page.wait_for_selector("#confirm-modal:not([hidden])")
    assert look(page, button) == IDLE | {"label": label} and page.inner_text("#confirm-no") == keep
    page.click("#confirm-no")
    assert look(page, button) == IDLE | {"label": label} and asked(page) == []

    # Confirmed: busy until the factory answers, through a refresh and a second press.
    page.click(button)
    page.click("#confirm-ok")
    page.wait_for_function("window.asked.length === 1")
    assert asked(page) == [["cancel", "demo", issue]]
    assert look(page, button) == BUSY | {"label": working}
    refresh(page, "#f-drawer .dr-head h3")
    assert look(page, button) == BUSY | {"label": working}
    page.click(button, force=True)
    assert len(asked(page)) == 1 and page.is_hidden("#confirm-modal")

    page.evaluate("window.answer('Not now')")
    page.wait_for_selector(f"{button}:not([disabled])")
    assert page.inner_text(".toast.error") == "Not now"
    assert look(page, button) == IDLE | {"label": label}

    # Confirmed again, it goes through: the panel closes and the issue is a backlog card.
    page.click(button)
    page.click("#confirm-ok")
    page.wait_for_function("window.asked.length === 2")
    assert look(page, button) == BUSY | {"label": working}
    page.evaluate("window.answer()")
    page.wait_for_selector("#f-drawer", state="hidden")
    page.wait_for_selector(f'.f-card[data-backlog-card="{issue}"]')
    assert done in page.inner_text("#toasts")
    assert page.errors == []
    page.close()


def test_opening_the_pull_request_at_the_review_gate_spins_and_request_changes_waits(browser):
    page = open_board(browser)
    open_panel(page, '.f-card[data-item="3"]')
    page.click('#f-drawer [data-item-action="review"]')
    open_pr, request = '#f-review-foot [data-rv="open-pr"]', '#f-review-foot [data-rv="request"]'
    page.wait_for_selector(open_pr)
    assert look(page, open_pr) == IDLE | {"label": "Open pull request"} and look(page, request) == IDLE | {"label": "Request changes"}
    page.fill("#f-review-text", "One thing first")

    page.click(open_pr)
    page.wait_for_function("window.asked.length === 1")
    assert asked(page) == [["open_pr", "demo", "3"]]
    assert look(page, open_pr) == BUSY | {"label": "Opening…"}
    assert look(page, request) == IDLE | {"label": "Request changes", "disabled": True}
    assert page.input_value("#f-review-text") == "One thing first"   # what was typed is still there
    page.click(open_pr, force=True)
    page.click(request, force=True)
    assert len(asked(page)) == 1

    page.evaluate("window.answer('GitHub said no')")
    page.wait_for_selector(f"{open_pr}:not([disabled])")
    assert page.inner_text(".toast.error") == "GitHub said no"
    assert look(page, open_pr) == IDLE | {"label": "Open pull request"} and look(page, request) == IDLE | {"label": "Request changes"}
    assert page.input_value("#f-review-text") == "One thing first"

    page.click(open_pr)
    page.wait_for_function("window.asked.length === 2")
    page.evaluate("window.answer()")
    page.wait_for_selector("#f-review-modal", state="hidden")
    assert "Opened pull request #12" in page.inner_text("#toasts")
    assert page.errors == []
    page.close()


@pytest.mark.parametrize("button, call, idle, working, after", [
    ('#f-tabs [data-f="sync"]', ["sync"], "", "", ""),                                               # an icon: the spinner takes its place
    ('#f-tabs [data-f="pause-project"]', ["pause", "demo", True], "Pause", "Pausing…", "Resume"),
    (".c-review [data-stop-merge-all]", ["stop_merge_all", "demo"], "Stop merging", "Stopping…", None),
])
def test_the_boards_own_actions_spin_too(browser, button, call, idle, working, after):
    page = open_board(browser)
    width = "(selector) => document.querySelector(selector).getBoundingClientRect().width"
    assert look(page, button) == IDLE | {"label": idle}
    before = page.evaluate(width, button)

    page.click(button)
    page.wait_for_function("window.asked.length === 1")
    assert asked(page) == [call]
    assert look(page, button) == BUSY | {"label": working}
    if not idle:
        assert page.evaluate(width, button) == before   # the icon's button is the size it was
    refresh(page, f"{CARD_7} .f-card-title")
    assert look(page, button) == BUSY | {"label": working}
    page.click(button, force=True)
    assert len(asked(page)) == 1

    page.evaluate("window.answer('Not now')")
    page.wait_for_selector(f"{button}:not([disabled])")
    assert page.inner_text(".toast.error") == "Not now"
    assert look(page, button) == IDLE | {"label": idle}

    page.click(button)
    page.wait_for_function("window.asked.length === 2")
    page.evaluate("window.answer()")
    if after is None:
        page.wait_for_selector(button, state="detached")
    else:
        page.wait_for_selector(f"{button}:not([disabled])")
        assert look(page, button) == IDLE | {"label": after}
    assert page.errors == []
    page.close()
