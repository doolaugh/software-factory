"""Changing a project's tab closes the item panel; showing the same tab again, a column's "See all"
view included, leaves it open. The real index.html, styles.css, app.js, factory.js and assistant.js
in a headless Chromium with the Python side stubbed. Skipped where Playwright has no browser to run."""

from pathlib import Path

import pytest

sync_api = pytest.importorskip("playwright.sync_api")

UI = Path(__file__).parent.parent / "desktop" / "ui"
TABS = ["board", "assistant", "activity", "settings"]   # in the order of ⌘1 to ⌘4; "settings" is Configuration
LANDED = {"board": ".board .f-card", "assistant": "#f-body #as-input", "activity": ".f-feed-row", "settings": ".f-settings"}
# The tabs an item can be opened on, and something on each that opens one.
OPENS = {"board": '.f-card[data-item="1"]', "activity": '.f-feed-row[data-item="2"]'}
CHANGES = [(start, to) for start in OPENS for to in TABS if to != start]

# What app.js, factory.js and assistant.js ask the Python side for (window.pywebview.api); anything else answers {}.
# A chat answers each message once it is polled, so a reply shows only in a chat that is still being kept up.
BRIDGE = """
const item = (id, status, more = {}) => ({ item_id: id, title: `Item ${id}`, status, kind: "task", blocked_by: [], plan_issues: [],
                                           priority: 3, attempts: 0, created_at: 1700000000, updated_at: 1700000000, events: [], ...more });
const items = [item("1", "READY"), item("2", "RUNNING", { phase: "coding", claimed_at: 1700000000 }), item("3", "IN_REVIEW", { pr_number: 9 }), item("4", "DONE")];
const event = (id, n) => ({ kind: "phase", message: `step ${n}`, data: null, at: 1700000000 - 60 * n, key: `e${n}`, item_id: id, title: `Item ${id}` });
const project = { id: "demo", repo_url: "https://github.com/acme/demo", tracker_type: "github", trigger_label: "agent", max_agents: 2,
                  busy: 1, paused: false, has_backlog: true, counts: { READY: 1, IN_REVIEW: 1, FAILED: 0 } };
const said = (chat, type, text) => ({ id: `${chat}:${type}:${text}`, type, text });
window.sent = [];
const backend = {
  get_settings: async () => ({ arn: "arn:aws:bedrock-agentcore:us-east-1:1:runtime/demo", region: "us-east-1", ui: {} }),
  list_sessions: async () => [], recent_repos: async () => [],
  check_connection: async () => ({ account: "1", runtime: { status: "READY" } }),
  factory_overview: async () => ({ connected: true, paused: false, projects: [project], working: [], needs: [] }),
  factory_board: async () => ({ items, hidden_done: 0 }),
  factory_backlog: async () => ({ supported: true, issues: [{ id: "7", title: "For later", labels: [], excerpt: "", url: "" }] }),
  factory_item: async (pid, id) => ({ ...items.find((i) => i.item_id === id), deps: [], deps_detail: [], plan_detail: [], plan: [], artifacts: [] }),
  factory_activity: async () => [event("2", 0), event("3", 1), event("2", 2)],
  factory_webhook_info: async () => ({ url: "https://hooks.example/demo", events: ["issues", "pull_request"], secret_id: "demo" }),
  factory_related_repos: async () => ({ candidates: [], suggested: [] }),
  factory_github_accounts: async () => ({ default: "acme", accounts: [{ login: "acme", default: true }] }),
  assistant_open: async () => ({ workspace: "~/work/demo", checked_out: false, events: [], v: 0, running: false, assistant_model_id: "", default_model_id: "a-model" }),
  assistant_models: async () => ({ models: [{ id: "a-model", name: "A model" }] }),
  assistant_send: async (pid, text, chat) => { window.sent.push([chat, text]); return { events: [said(chat, "user", text)], v: 1, running: true }; },
  assistant_poll: async (pid, v, chat) => ({ events: [said(chat, "text", `Reply in ${chat || "the project chat"}`)], v: 2, running: false }),
};
window.pywebview = { api: new Proxy(backend, { get: (target, name) => target[name] || (async () => ({})) }) };
"""

# Where the item panel stands: whether it shows, what is picked out for it, and what it would open with.
PANEL = """() => {
  const view = document.querySelector("#view-factory"), drawer = document.querySelector("#f-drawer");
  return {
    open: !drawer.hidden, room: view.classList.contains("has-drawer"), holds: drawer.childElementCount,
    active: [...document.querySelectorAll(".active")].filter((el) => el.matches(".f-card, .f-all-row, .f-feed-row")).map((el) => el.dataset.item || el.dataset.backlogCard),
    width: Math.round(drawer.getBoundingClientRect().width * 10) / 10, dragged: view.style.getPropertyValue("--drawer-w"),
    tab: drawer.querySelector('[data-drawer-tab][aria-selected="true"]')?.dataset.drawerTab || null,
  };
}"""
CLOSED = {"open": False, "room": False, "holds": 0, "active": [], "width": 0, "dragged": "", "tab": None}

# Note, in the order they happen, the panel giving its room back and the tab bar and the tab's body being drawn again.
WATCH = """() => {
  window.order = [];
  const view = document.querySelector("#view-factory");
  const seen = new MutationObserver((records) => {
    for (const r of records) window.order.push(r.target !== view ? "drawn" : view.classList.contains("has-drawer") ? "panel opened" : "panel closed");
  });
  seen.observe(view, { attributes: true, attributeFilter: ["class"] });
  for (const id of ["#f-tabs", "#f-body"]) seen.observe(document.querySelector(id), { childList: true });
  window.unwatch = () => { seen.disconnect(); return window.order; };
}"""


@pytest.fixture(scope="module")
def browser():
    with sync_api.sync_playwright() as p:
        try:
            chromium = p.chromium.launch()
        except sync_api.Error as e:
            pytest.skip(f"no Chromium for Playwright: {str(e).splitlines()[0]}")
        yield chromium
        chromium.close()


def open_project(browser, narrow=False):
    """The app on its one project's Board tab; with `narrow`, in a main panel too narrow for the tab bar's pills."""
    page = browser.new_page(viewport={"width": 1500, "height": 700})
    page.errors = []
    page.on("pageerror", lambda e: page.errors.append(str(e)))
    page.add_init_script(BRIDGE)
    page.goto((UI / "index.html").as_uri())
    page.wait_for_selector(".board .f-card[data-backlog-card]")   # the board and the backlog have both loaded
    if narrow:
        page.evaluate("() => { const main = document.querySelector('#f-main'); main.style.flex = 'none'; main.style.width = '300px'; }")
        page.wait_for_selector('#f-tabs[data-fit="2"] .f-tabpick-btn')
    return page


def panel(page):
    return page.evaluate(PANEL)


def tab(page):
    """The tab the tab bar shows as selected, in the pills and in the collapsed menu."""
    pill = page.get_attribute('#f-tabs > [role="tab"][aria-selected="true"]', "data-ftab")
    assert page.get_attribute('#f-tabs .f-tabpick [aria-checked="true"]', "data-ftab") == pill
    return pill


def go(page, to, how="click", watch=False):
    """Change to the tab `to` the way `how` says, and wait for it to show. With `watch`, return what was drawn and when."""
    if how == "menu":
        page.click("#f-tabs .f-tabpick-btn")
    if watch:
        page.evaluate(WATCH)
    if how == "click":
        page.click(f'#f-tabs > [role="tab"][data-ftab="{to}"]')
    elif how == "keys":
        page.keyboard.press(f"Meta+{TABS.index(to) + 1}")
    else:
        page.click(f'#f-tabs .f-tabpick [role="menuitemradio"][data-ftab="{to}"]')
    page.wait_for_selector(LANDED[to])
    assert tab(page) == to
    return page.evaluate("window.unwatch()") if watch else None


def open_item(page, selector):
    """Click a card or a row and wait for its panel to show the item."""
    page.click(selector)
    page.wait_for_selector("#view-factory.has-drawer #f-drawer:not([hidden]) .dr-tabs")
    return panel(page)


def say(page, where, text, chat):
    """Send `text` in the chat inside `where` and wait for the reply, which only a chat that is still polled shows."""
    assert page.locator("#as-input").count() == 1   # one chat on the page: the tab's and a panel's use the same ids
    page.fill(f"{where} #as-input", text)
    page.press(f"{where} #as-input", "Enter")
    page.wait_for_selector(f"{where} .msg-agent")
    assert page.inner_text(f"{where} .msg-user") == text
    assert page.inner_text(f"{where} .msg-agent") == f"Reply in {chat or 'the project chat'}"
    assert page.evaluate("window.sent").pop() == [chat, text]


@pytest.mark.parametrize("how", ["click", "keys", "menu"])
def test_changing_tab_closes_the_item_panel_before_the_new_tab_is_drawn(browser, how):
    page = open_project(browser, narrow=how == "menu")
    for start, to in CHANGES:
        if tab(page) != start:
            go(page, start, how)
        opened = open_item(page, OPENS[start])
        assert opened["open"] and opened["room"] and opened["tab"] == "details", (start, to, opened)
        if start == "board":
            assert opened["active"] == ["1"], opened   # its card is picked out; a row of the Activity feed never is

        order = go(page, to, how, watch=True)
        assert panel(page) == CLOSED, (start, to)
        # The room the panel had was given back before the tab bar and the new tab were drawn, which lay themselves out by their width.
        assert order[0] == "panel closed" and "drawn" in order[1:] and "panel opened" not in order, (start, to, order)
    assert page.errors == []
    page.close()


def test_a_backlog_issues_panel_closes_too(browser):
    page = open_project(browser)
    page.click('.f-card[data-backlog-card="7"]')
    page.wait_for_selector("#view-factory.has-drawer #f-drawer:not([hidden]) .dr-head")
    assert panel(page)["active"] == ["7"]
    go(page, "activity")
    assert panel(page) == CLOSED
    go(page, "board")
    assert panel(page) == CLOSED and page.locator('.f-card[data-backlog-card="7"]').count() == 1
    assert page.errors == []
    page.close()


def test_a_columns_see_all_view_is_the_board_tab_and_keeps_the_panel_open(browser):
    page = open_project(browser)
    opened = open_item(page, OPENS["board"])

    # Into the column's "See all" view: the panel stays, and the item's row is picked out as its card was.
    page.click(".c-queued [data-see-all]")
    page.wait_for_selector('.f-all-row[data-item="1"]')
    assert tab(page) == "board" and panel(page) == opened

    # Back to the board, by the view's own button and by the Board tab.
    for back in (".f-all-back", '#f-tabs > [role="tab"][data-ftab="board"]'):
        page.click(back)
        page.wait_for_selector(".board .f-card")
        assert tab(page) == "board" and panel(page) == opened, back
        page.click(".c-queued [data-see-all]")
        page.wait_for_selector('.f-all-row[data-item="1"]')
        assert panel(page) == opened, back

    # An item opened from a row of the view stays open on the way back to the board as well.
    assert open_item(page, '.f-all-row[data-item="1"]')["active"] == ["1"]
    page.keyboard.press("Meta+1")
    page.wait_for_selector(".board .f-card")
    assert panel(page) == opened

    # From the view to another tab is a change of tab like any other.
    page.click(".c-queued [data-see-all]")
    page.wait_for_selector('.f-all-row[data-item="1"]')
    assert panel(page) == opened
    go(page, "activity")
    assert panel(page) == CLOSED
    assert page.errors == []
    page.close()


@pytest.mark.parametrize("start", list(OPENS))
def test_showing_the_same_tab_again_keeps_the_panel_open(browser, start):
    page = open_project(browser)
    go(page, start)
    opened = open_item(page, OPENS[start])

    # The tab that is already selected: clicked, picked with its shortcut, and picked from the collapsed menu.
    for how in ("click", "keys"):
        go(page, start, how)
        assert panel(page) == opened, how
    page.evaluate("() => { const main = document.querySelector('#f-main'); main.style.flex = 'none'; main.style.width = '300px'; }")
    page.wait_for_selector('#f-tabs[data-fit="2"] .f-tabpick-btn')
    go(page, start, "menu")
    assert {**panel(page), "width": 0} == {**opened, "width": 0}   # the panel has the room the narrower main panel left
    page.evaluate("() => { const main = document.querySelector('#f-main'); main.style.flex = main.style.width = ''; }")
    page.wait_for_selector('#f-tabs:not([data-fit="2"])')

    # Leaving the Factory view and coming back shows the tab again.
    page.evaluate("() => { window.Factory.leave(); window.CA.setMode('factory'); }")
    page.wait_for_selector(LANDED[start])
    assert tab(page) == start and panel(page) == opened
    assert page.errors == []
    page.close()


def test_with_the_panel_on_chat_showing_the_same_tab_again_keeps_its_chat_going(browser):
    page = open_project(browser)
    open_item(page, OPENS["board"])
    page.click('[data-drawer-tab="chat"]')
    page.wait_for_selector("#f-drawer #as-input")
    go(page, "board")
    page.click(".c-queued [data-see-all]")
    page.wait_for_selector('.f-all-row[data-item="1"]')
    assert panel(page)["tab"] == "chat"
    say(page, "#f-drawer", "Still there?", "1")
    assert page.errors == []
    page.close()


@pytest.mark.parametrize("to", ["assistant", "activity"])
def test_with_the_panel_on_chat_a_tab_change_closes_it_and_the_assistant_tab_still_works(browser, to):
    page = open_project(browser)
    open_item(page, OPENS["board"])
    page.click('[data-drawer-tab="chat"]')
    page.wait_for_selector("#f-drawer #as-input")
    say(page, "#f-drawer", "What is this item?", "1")

    go(page, to, "keys")
    assert panel(page) == CLOSED
    if to != "assistant":
        assert page.locator("#as-input").count() == 0   # the panel's chat went with the panel
        go(page, "assistant")
    # The project's own chat: empty, with its model picker, and it takes a message and shows the reply.
    page.wait_for_selector("#f-body .as-empty")
    assert page.inner_text("#f-body .as-empty h3") == "Ask about this project"
    assert page.locator("#f-body #as-model").count() == 1 and page.locator("#f-body .msg-user").count() == 0
    say(page, "#f-body", "How is this laid out?", "")
    assert page.errors == []
    page.close()


def test_after_a_tab_change_closed_the_panel_an_item_opens_at_the_default_width_on_details(browser):
    page = open_project(browser)
    default = open_item(page, OPENS["board"])
    assert default["tab"] == "details" and default["dragged"] == ""

    # Drag the panel wider and turn it to its chat.
    page.focus("#f-resizer")
    for _ in range(4):
        page.keyboard.press("ArrowLeft")
    page.click('[data-drawer-tab="chat"]')
    page.wait_for_selector("#f-drawer #as-input")
    changed = panel(page)
    assert changed["width"] > default["width"] and changed["dragged"] and changed["tab"] == "chat"

    go(page, "activity")
    assert panel(page) == CLOSED
    assert open_item(page, OPENS["activity"]) == {**default, "active": []}
    go(page, "board")
    assert panel(page) == CLOSED
    assert open_item(page, OPENS["board"]) == default
    assert page.errors == []
    page.close()
