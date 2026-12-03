"""Every button that calls the factory says so while its call runs: it is disabled and shows a spinner with a
short word for what is happening, from the click until the call returns, whether that worked or failed. The
state is read from F.busy each time a view is drawn (actionBtn in factory.js), so it is still there after the
board's periodic refresh has painted everything again, and after a panel was closed and reopened. The submit
button of a project form (the Configuration tab's "Save changes", the connect dialog's) is one of them: it alone
is drawn again, never its form, so what is typed there stays. The real
index.html, styles.css, app.js and factory.js in a headless Chromium with the Python side stubbed, each
answer of the factory held back until the test gives it. Skipped where Playwright has no browser to run."""

from pathlib import Path

import pytest

pytest.importorskip("playwright.sync_api")

UI = Path(__file__).parent.parent / "desktop" / "ui"

# What app.js and factory.js ask the Python side for (window.pywebview.api); anything else answers {}.
# Each read of an item or of the backlog comes back with a new title, so every refresh draws the views again.
# The calls that change something don't answer until window.answer() says how: with an error, or with nothing
# for "it worked", and then the pretend factory changes the way the real one would. The Configuration tab and the
# connect dialog are given what they read: the webhook, the GitHub accounts and the owners a repo can go under.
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
const projects = [project];
window.asked = []; window.reads = 0;
const held = (name, change) => (...args) => new Promise((resolve, reject) => {
  window.asked.push([name, ...args]);
  window.answer = (error) => (error ? reject(new Error(error)) : resolve(change(...args)));
});
const backend = {
  get_settings: async () => ({ arn: "arn:aws:bedrock-agentcore:us-east-1:1:runtime/demo", region: "us-east-1", ui: {} }),
  list_sessions: async () => [], recent_repos: async () => [],
  check_connection: async () => ({ account: "1", runtime: { status: "READY" } }),
  factory_overview: async () => ({ connected: true, paused: false, projects: projects.map((p) => ({ ...p })), working: [], needs: [] }),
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
  factory_webhook_info: async () => ({ url: "https://hooks.example/demo", events: ["issues"], secret_id: "demo" }),
  factory_related_repos: async () => ({ candidates: [], suggested: [] }),
  factory_github_accounts: async () => ({ default: "acme", accounts: [{ login: "acme", default: true }] }),
  factory_github_owners: async () => ({ user: "acme", orgs: [] }),
  factory_default_model: async () => ({ model_id: "us.anthropic.claude-sonnet-5", live: true }),
  setup_models: async () => ({ region: "us-east-1", current: "us.anthropic.claude-sonnet-5", models: [], error: "" }),
  factory_save_project: held("save_project", (form) => {
    const known = projects.find((p) => p.id === form.id);
    if (known) return { project: Object.assign(known, { trigger_label: form.trigger_label, max_agents: +form.max_agents }) };
    const added = { ...project, id: form.id, repo_url: form.repo_url || `https://github.com/${form.repo_owner}/${form.repo_name}`, busy: 0, counts: {} };
    projects.push(added);
    return { project: added, waiting: 0, tracker_error: null, webhook: null };
  }),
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


def open_board(browser, scheme="light"):
    page = browser.new_page(viewport={"width": 1500, "height": 700}, color_scheme=scheme)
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


# ---- the submit button of a project form: the Configuration tab's "Save changes", and the connect dialog's
SAVE, CONNECT = '#f-settings-form button[type="submit"]', '#f-project-form button[type="submit"]'
TRIGGER, AGENTS = '#f-settings-form input[name="trigger_label"]', '#f-settings-form input[name="max_agents"]'
SUBMIT = "(form) => document.querySelector(form).requestSubmit()"   # a submit that is no press of the button


def open_configuration(page):
    """The Configuration tab, once the account and model pickers have loaded and painted their fields again."""
    page.click('[data-ftab="settings"]')
    page.wait_for_function("document.querySelector('#f-settings-form select[name=\"github_account\"]')?.options[0].text.includes('(default)')")
    page.wait_for_function("document.querySelector('#f-settings-form select[data-model-pick]')?.options[0].text.includes('(')")


def saves(page):
    """What each save asked of the factory sent: the form."""
    return [call[1] for call in asked(page) if call[0] == "save_project"]


def test_save_changes_spins_until_the_save_returns_and_nothing_typed_is_lost(browser):
    page = open_board(browser)
    open_configuration(page)
    assert look(page, SAVE) == IDLE | {"label": "Save changes"}
    page.fill(TRIGGER, "robots")
    page.fill(AGENTS, "5")

    # Pressed: a disabled "Saving…" with a spinner, in the form as it was. What was typed was sent and is still there.
    form = page.evaluate_handle("document.querySelector('#f-settings-form')")
    page.click(SAVE)
    page.wait_for_function("window.asked.length === 1")
    sent = saves(page)[0]
    assert (sent["id"], sent["new"], sent["trigger_label"], sent["max_agents"]) == ("demo", False, "robots", "5")
    assert look(page, SAVE) == BUSY | {"label": "Saving…"}
    assert page.input_value(TRIGGER) == "robots" and page.input_value(AGENTS) == "5"

    # Nothing starts a second save meanwhile: not the button, not Enter in a field, not a submit from elsewhere.
    page.click(SAVE, force=True)
    page.press(TRIGGER, "Enter")
    page.evaluate(SUBMIT, "#f-settings-form")
    assert len(asked(page)) == 1
    page.fill(TRIGGER, "robots too")   # typed while the save runs

    # Refused: the error shows as it always did, and the button is an ordinary "Save changes" again.
    page.evaluate("window.answer('The tracker said no')")
    page.wait_for_selector(f"{SAVE}:not([disabled])")
    assert page.inner_text(".toast.error") == "The tracker said no"
    assert look(page, SAVE) == IDLE | {"label": "Save changes"}
    assert page.input_value(TRIGGER) == "robots too" and page.input_value(AGENTS) == "5"

    # Pressed again, with Enter in a field this time, it goes through.
    page.press(AGENTS, "Enter")
    page.wait_for_function("window.asked.length === 2")
    assert saves(page)[1]["trigger_label"] == "robots too"
    assert look(page, SAVE) == BUSY | {"label": "Saving…"}
    page.evaluate("window.answer()")
    page.wait_for_selector(f"{SAVE}:not([disabled])")
    assert "Saved" in page.inner_text("#toasts")
    assert look(page, SAVE) == IDLE | {"label": "Save changes"}
    assert page.input_value(TRIGGER) == "robots too" and page.input_value(AGENTS) == "5"
    # The form was never painted again: it is the element it was, and only its button was replaced.
    assert page.evaluate("(form) => form.isConnected && form === document.querySelector('#f-settings-form')", form)
    assert page.errors == []
    page.close()


def test_the_keyboard_is_back_on_save_changes_when_the_save_was_refused(browser):
    page = open_board(browser)
    open_configuration(page)
    page.focus(SAVE)
    page.keyboard.press("Enter")
    page.wait_for_function("window.asked.length === 1")
    assert look(page, SAVE) == BUSY | {"label": "Saving…"}
    page.evaluate("window.answer('Not now')")
    page.wait_for_selector(f"{SAVE}:not([disabled])")
    assert page.evaluate("(selector) => document.activeElement === document.querySelector(selector)", SAVE)
    assert page.errors == []
    page.close()


def test_a_save_still_running_shows_on_the_button_of_a_configuration_tab_opened_again(browser):
    page = open_board(browser)
    open_configuration(page)
    page.click(SAVE)
    page.wait_for_function("window.asked.length === 1")
    assert look(page, SAVE) == BUSY | {"label": "Saving…"}

    # To the board and back: the form is drawn again, with a new button. It says the save is still running.
    page.click('[data-ftab="board"]')
    page.wait_for_selector(".board .f-card")
    assert page.locator("#f-settings-form").count() == 0
    open_configuration(page)
    assert look(page, SAVE) == BUSY | {"label": "Saving…"}
    page.click(SAVE, force=True)
    page.press(TRIGGER, "Enter")
    page.evaluate(SUBMIT, "#f-settings-form")
    assert len(asked(page)) == 1

    # The save ends: the button that is there now is the ordinary one again, and saves.
    page.evaluate("window.answer()")
    page.wait_for_selector(f"{SAVE}:not([disabled])")
    assert "Saved" in page.inner_text("#toasts")
    assert look(page, SAVE) == IDLE | {"label": "Save changes"}
    page.click(SAVE)
    page.wait_for_function("window.asked.length === 2")
    assert look(page, SAVE) == BUSY | {"label": "Saving…"}

    # And one that ends while the board is showing leaves nothing behind for the next visit.
    page.click('[data-ftab="board"]')
    page.wait_for_selector(".board .f-card")
    page.evaluate("window.answer('Not now')")
    page.wait_for_selector(".toast.error")
    open_configuration(page)
    assert look(page, SAVE) == IDLE | {"label": "Save changes"}
    assert page.errors == []
    page.close()


@pytest.mark.parametrize("mode, label", [("existing", "Connect project"), ("new", "Create repo and connect")])
def test_the_connect_dialogs_button_spins_and_has_its_own_label_back_when_refused(browser, mode, label):
    page = open_board(browser)
    page.click("#f-project-list [data-connect]")
    page.wait_for_selector("#f-project-modal:not([hidden])")
    if mode == "new":
        page.click('#f-project-form [data-repo-mode="new"]')
        page.wait_for_function("document.querySelector('#f-project-form select[name=\"repo_owner\"]')?.value === 'acme'")
        page.fill('#f-project-form input[name="repo_name"]', "Fresh App")
        assert page.input_value('#f-project-form input[name="id"]') == "fresh-app"
    else:
        page.fill('#f-project-form input[name="id"]', "fresh-app")
        page.fill('#f-project-form input[name="repo_url"]', "https://github.com/acme/fresh-app")
    assert look(page, CONNECT) == IDLE | {"label": label}

    page.click(CONNECT)
    page.wait_for_function("window.asked.length === 1")
    sent = saves(page)[0]
    assert (sent["id"], sent["new"], sent["repo_mode"]) == ("fresh-app", True, mode)
    assert look(page, CONNECT) == BUSY | {"label": "Connecting…"}
    assert look(page, '#f-project-form [data-close]') == IDLE | {"label": "Cancel"}   # the button beside it is as it was
    page.click(CONNECT, force=True)
    page.press('#f-project-form input[name="id"]', "Enter")
    page.evaluate(SUBMIT, "#f-project-form")
    assert len(asked(page)) == 1

    # Refused: the dialog stays, with what was typed, and its button says what it did before.
    page.evaluate("window.answer('GitHub said no')")
    page.wait_for_selector(f"{CONNECT}:not([disabled])")
    assert page.inner_text(".toast.error") == "GitHub said no"
    assert look(page, CONNECT) == IDLE | {"label": label}
    assert page.is_visible("#f-project-modal") and page.input_value('#f-project-form input[name="id"]') == "fresh-app"

    # Pressed again, it goes through: the dialog closes on the new project's board.
    page.click(CONNECT)
    page.wait_for_function("window.asked.length === 2")
    assert look(page, CONNECT) == BUSY | {"label": "Connecting…"}
    page.evaluate("window.answer()")
    page.wait_for_selector("#f-project-modal", state="hidden")
    page.wait_for_selector('#f-project-list [data-project="fresh-app"]')
    assert "Connected fresh-app" in page.inner_text("#toasts")
    # Opened again, the dialog has an ordinary button: nothing of the last connect is left on it.
    page.click("#f-project-list [data-connect]")
    assert look(page, CONNECT) == IDLE | {"label": "Connect project"}
    assert page.errors == []
    page.close()


@pytest.mark.parametrize("scheme", ["light", "dark"])
def test_the_spinner_on_an_orange_button_is_drawn_in_the_buttons_text_colour_not_in_orange(browser, scheme):
    page = open_board(browser, scheme)
    assert page.evaluate("matchMedia('(prefers-color-scheme: dark)').matches") == (scheme == "dark")
    open_configuration(page)
    page.click(SAVE)
    page.wait_for_function("window.asked.length === 1")
    seen = page.evaluate("""(selector) => {
      const button = document.querySelector(selector), spinner = button.querySelector(".spinner");
      // Any CSS colour as [r, g, b, a], read back from a pixel drawn in it; and one as it looks over the button's fill.
      const rgba = (colour) => {
        const c = Object.assign(document.createElement("canvas"), { width: 1, height: 1 }).getContext("2d");
        c.fillStyle = colour; c.fillRect(0, 0, 1, 1);
        return [...c.getImageData(0, 0, 1, 1).data];
      };
      const of = getComputedStyle(spinner), on = getComputedStyle(button), fill = rgba(on.backgroundColor);
      const over = (colour) => { const [r, g, b, a] = rgba(colour); return [r, g, b].map((v, n) => (v * a + fill[n] * (255 - a)) / 255); };
      const apart = (a, b) => Math.round(Math.max(...[0, 1, 2].map((n) => Math.abs(a[n] - b[n]))));
      const arc = over(of.borderTopColor), ring = over(of.borderRightColor);
      const box = spinner.getBoundingClientRect(), around = button.getBoundingClientRect();
      return { fill: on.backgroundColor, arc: of.borderTopColor === on.color, opaque: fill[3],
               arcFromFill: apart(arc, fill), ringFromFill: apart(ring, fill), arcFromRing: apart(arc, ring), size: [box.width, box.height],
               inside: box.left >= around.left && box.right <= around.right && box.top >= around.top && box.bottom <= around.bottom };
    }""", SAVE)
    # The button is orange in both schemes. The arc is the colour of the button's words; the ring is a tint of it,
    # told apart from the orange under it and from the arc that turns on it.
    assert seen["fill"] == "rgb(255, 153, 0)" and seen["opaque"] == 255 and seen["arc"]
    assert seen["arcFromFill"] > 150 and seen["ringFromFill"] > 50 and seen["arcFromRing"] > 100, seen
    assert seen["size"] == [12, 12] and seen["inside"]
    assert page.errors == []
    page.close()
