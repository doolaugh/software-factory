"""The chat's "Turn conversation into issues": a text link in a row of its own above the message box, and not a
button in the top bar. The real styles.css and assistant.js in a headless Chromium with the app's bridge stubbed
and the dialog of the real index.html, as a project's chat and as a work item's; and, for a work item's chat, the
whole app. Skipped where Playwright has no browser to run."""

import json
import re
from pathlib import Path

import pytest

pytest.importorskip("playwright.sync_api")

UI = Path(__file__).parent.parent / "desktop" / "ui"
LABEL = "Turn conversation into issues"
TITLE = f"{LABEL}: draft issues from what you've discussed here. You check them before any is filed."
# The "Issues from this conversation" dialog, as index.html has it.
MODAL = re.search(r'<div id="as-issues-modal".*?\n</div>\n', (UI / "index.html").read_text(), re.S).group(0)
INFO = {"workspace": "~/.cloudagent/workspaces/acme-storefront", "checked_out": True,
        "assistant_model_id": "", "default_model_id": "us.anthropic.claude-sonnet-4-5"}
SAID = [{"id": "e1", "type": "user", "v": 1, "at": 1748964000, "text": "add a pause button to the login redirect"},
        {"id": "e2", "type": "text", "v": 2, "at": 1748964060, "text": "That makes sense: one change. " * 40}]   # long enough to scroll
DRAFTS = {"model_id": "a-model", "open_issues": {}, "issues": [
    {"key": "button", "title": "Add a pause button", "body": "A button.", "kind": "task", "depends_on": [], "depends_on_drafts": []},
    {"key": "blur", "title": "Pause on blur", "body": "Pause.", "kind": "task", "depends_on": [], "depends_on_drafts": ["button"]},
]}
PROJECT_WIDTHS = [900, 460, 260]   # the panel; 260px is the narrowest it gets (--board-min)
ITEM_WIDTHS = [468, 300]           # the item panel; 300px is the narrowest it gets (--drawer-min)
NOTHING = "rgba(0, 0, 0, 0)"

# What assistant.js takes from app.js (window.CA) and from the Python side (api()). `window.drafted` is every
# assistant_draft_issues call's arguments, `window.told` what toast() was given, and `window.sides` the side
# chats that were opened.
BRIDGE = """
window.drafted = []; window.told = []; window.sides = 0;
const chat = { events: EVENTS, v: EVENTS.length, running: RUNNING };
const backend = {
  assistant_open: async () => ({ ...INFO, ...chat }),
  assistant_poll: async (project, v) => ({ events: [], v, running: RUNNING }),
  assistant_models: async () => ({ models: [] }),
  assistant_history: async () => ({ conversations: [] }),
  assistant_draft_issues: async (project, item) => { window.drafted.push([project, item]); return DRAFTS; },
  assistant_side_open: async (project, item, quote) => ({ id: `side-${++window.sides}`, parent: "conversation-1", quote, events: [], v: 0, running: false }),
  assistant_side_poll: async (project, id, v) => ({ events: [], v, running: false }),
  assistant_side_close: async () => null,
  factory_board: async () => ({ items: [] }),
};
window.CA = {
  $: (s, root = document) => root.querySelector(s), $$: (s, root = document) => [...root.querySelectorAll(s)],
  esc: (s) => String(s).replace(/[&<>"]/g, (c) => `&#${c.charCodeAt(0)};`),
  api: () => backend, errMsg: (e) => e?.message || String(e), toast(text) { window.told.push(text); },
  call: (name, ...args) => backend[name](...args),
  ICONS: new Proxy({}, { get: () => "" }), autosize() {},
  openModal: (id) => { document.querySelector(id).hidden = false; },                                   // as app.js does
  closeModals: () => { for (const m of document.querySelectorAll(".modal")) m.hidden = true; },
};
window.renderMarkdown = (text) => window.CA.esc(text);
"""


def open_chat(browser, item="", events=SAID, running=False, width=900, scheme="light"):
    """The chat in a panel `width` wide: the Assistant tab's, or with `item` the one of a work item's Chat tab."""
    page = browser.new_page(viewport={"width": 1000, "height": 500}, color_scheme=scheme)
    panel = "dr-main" if item else "tab-panel"   # what factory.js shows each of the two chats in
    page.set_content(f'<body style="margin:0"><div id="host" class="{panel}" style="height:400px;width:{width}px"></div>{MODAL}')
    page.add_style_tag(path=str(UI / "styles.css"))
    page.add_style_tag(content="* { animation: none !important; transition: none !important; }")
    page.add_script_tag(content=f"const INFO = {json.dumps(INFO)}, EVENTS = {json.dumps(events)}, RUNNING = {json.dumps(running)}, "
                                f"DRAFTS = {json.dumps(DRAFTS)};{BRIDGE}")
    page.add_script_tag(path=str(UI / "assistant.js"))
    page.evaluate("(item) => window.Assistant.show('demo', document.querySelector('#host'), { item })", item)
    page.wait_for_function("document.querySelector('#as-ws').textContent")   # the chat has opened
    page.wait_for_function("document.activeElement?.id === 'as-input'")      # and has put the caret in its message box
    return page


# The link as it is drawn, beside the checkout path in the bar, which is one of the app's text links (.meta-link).
LOOK = """() => {
  const look = (s) => {
    const c = getComputedStyle(document.querySelector(s));
    return { color: c.color, weight: c.fontWeight, line: c.textDecorationLine, background: c.backgroundColor, image: c.backgroundImage,
             border: ["Top", "Right", "Bottom", "Left"].map((side) => c[`border${side}Width`]), shadow: c.boxShadow,
             padding: c.padding, outline: c.outlineStyle, ring: [c.outlineStyle, parseFloat(c.outlineWidth), c.outlineColor], cursor: c.cursor };
  };
  return { link: look("#as-issues"), path: look("#as-ws") };
}"""
# Where the link, its row, the conversation and the message box are; `hit` is what a click in the link's middle
# lands on, `cut` says its words do not all show, and `shown` that it takes room at all.
PLACED = """() => {
  const box = (s) => { const b = document.querySelector(s).getBoundingClientRect(); return { left: b.left, right: b.right, top: b.top, bottom: b.bottom, width: b.width, height: b.height }; };
  const el = document.querySelector("#as-issues"), b = el.getBoundingClientRect();
  return { link: box("#as-issues"), row: box("#as-issues-row"), convo: box("#as-convo"), form: box("#as-form"), panel: box("#host"),
           shown: el.getClientRects().length > 0, cut: el.scrollWidth > el.clientWidth,
           hit: document.elementFromPoint((b.left + b.right) / 2, (b.top + b.bottom) / 2)?.id || "" };
}"""
SHOWN = "() => document.querySelector('#as-issues').getClientRects().length > 0"
DIALOG = """() => {
  const modal = document.querySelector("#as-issues-modal");
  return { open: !modal.hidden, heading: modal.querySelector("h3").textContent,
           drafts: [...modal.querySelectorAll(".as-draft-title")].map((t) => t.value) };
}"""
CLOSED = {"open": False, "heading": "Issues from this conversation", "drafts": []}
OPEN = {"open": True, "heading": "Issues from this conversation", "drafts": ["Add a pause button", "Pause on blur"]}


def measure(page, width):
    page.evaluate("(w) => { document.querySelector('#host').style.width = `${w}px`; }", width)
    return page.evaluate(PLACED)


@pytest.mark.parametrize("scheme", ["light", "dark"])
@pytest.mark.parametrize("item", ["", "7"])
def test_it_is_a_text_link_named_in_full_and_not_a_button_of_the_bar(browser, item, scheme):
    page = open_chat(browser, item=item, scheme=scheme)
    named = page.get_by_role("button", name=LABEL, exact=True)
    assert named.count() == 1 and named.get_attribute("id") == "as-issues"
    assert page.evaluate("() => { const el = document.querySelector('#as-issues'); return [el.tagName, el.type, el.textContent, el.title, el.getAttribute('aria-label')]; }") \
        == ["BUTTON", "button", LABEL, TITLE, None]
    # Not in the bar, which has History and "New chat" and nothing about issues; and not inside the message box.
    assert page.locator(".as-bar #as-issues").count() == 0 and page.locator("#as-form #as-issues").count() == 0
    assert page.evaluate("[...document.querySelectorAll('.as-bar > button')].map((b) => b.id)") == ["as-history", "as-reset"]
    assert "issues" not in page.inner_text(".as-bar").lower()
    assert page.locator("#as-issues span").count() == 0 and page.locator("#host").get_by_text("issues").count() == 1   # one label, with no short form
    # It is the element just before the message box, after the conversation.
    assert page.evaluate("""() => {
      const row = document.querySelector("#as-issues").parentElement, convo = document.querySelector("#as-convo");
      return [row.nextElementSibling.id, row.children.length, !!(convo.compareDocumentPosition(row) & Node.DOCUMENT_POSITION_FOLLOWING)];
    }""") == ["as-form", 1, True]

    # Text, with nothing drawn around it: no border, no background, no shadow, and no outline while the keyboard is elsewhere.
    page.mouse.move(2, 2)
    rest = page.evaluate(LOOK)
    link = rest["link"]
    assert link["border"] == ["0px"] * 4 and link["background"] == NOTHING and link["image"] == "none" and link["shadow"] == "none", link
    assert link["outline"] == "none" and link["line"] == "none" and link["cursor"] == "pointer", link
    # It looks as the app's other text links do, and as they do with the pointer on it: another colour, underlined.
    same = ("color", "weight", "line", "background", "border", "shadow", "padding")
    assert {k: link[k] for k in same} == {k: rest["path"][k] for k in same}, rest
    page.hover("#as-issues")
    hovered = page.evaluate(LOOK)["link"]
    page.hover("#as-ws")
    path_hovered = page.evaluate(LOOK)["path"]
    assert hovered["color"] != link["color"] and hovered["line"] == "underline", hovered
    assert {k: hovered[k] for k in same} == {k: path_hovered[k] for k in same}, (hovered, path_hovered)
    assert hovered["border"] == ["0px"] * 4 and hovered["background"] == NOTHING and hovered["shadow"] == "none", hovered
    page.close()


@pytest.mark.parametrize("item, widths", [("", PROJECT_WIDTHS), ("7", ITEM_WIDTHS)])
def test_it_is_one_line_above_the_message_box_with_its_right_edge_on_the_boxs(browser, item, widths):
    page = open_chat(browser, item=item)
    assert page.evaluate("() => { const c = document.querySelector('#as-convo'); return c.scrollHeight > c.clientHeight; }")   # a long conversation
    line = None
    for width in widths:
        at = measure(page, width)
        link, row, convo, form = at["link"], at["row"], at["convo"], at["form"]
        assert at["shown"] and at["hit"] == "as-issues" and not at["cut"], (width, at)
        # The row is as wide as the message box, and the link is at its right end, inside the panel.
        assert row["left"] == pytest.approx(form["left"], abs=0.5) and row["right"] == pytest.approx(form["right"], abs=0.5), (width, at)
        assert link["right"] == pytest.approx(form["right"], abs=0.5), (width, at)
        assert 0 <= form["left"] <= link["left"] < link["right"] <= width, (width, at)
        # Under the conversation and above the box, over neither, with a small gap to the box.
        assert convo["bottom"] <= row["top"] + 0.5 and row["top"] <= link["top"] and link["bottom"] <= row["bottom"] <= form["top"], (width, at)
        assert 2 <= form["top"] - link["bottom"] <= 10, (width, at)
        # One line of text, at every width, and the row no taller than it.
        line = line or link["height"]
        assert link["height"] == line <= 20 and row["height"] == pytest.approx(line, abs=0.5), (width, at)
        assert page.text_content("#as-issues") == LABEL   # the same words at every width
        # The message box is as wide and as tall as it is without the row, and ends where it did.
        margin = 32 if item else 48
        assert form["width"] == pytest.approx(min(820, width - margin), abs=0.5), (width, at)
        page.evaluate("() => { document.querySelector('#as-issues-row').hidden = true; }")
        without = page.evaluate(PLACED)["form"]
        page.evaluate("() => { document.querySelector('#as-issues-row').hidden = false; }")
        assert (form["width"], form["height"], form["bottom"]) == (without["width"], without["height"], without["bottom"]), (width, at, without)
    page.close()


@pytest.mark.parametrize("item, width", [("", 900), ("", 260), ("7", 468), ("7", 300)])
def test_a_click_on_it_opens_the_drafts_dialog(browser, item, width):
    page = open_chat(browser, item=item, width=width)
    assert page.evaluate(DIALOG) == CLOSED and page.evaluate("window.drafted") == []
    page.click("#as-issues")
    page.wait_for_selector("#as-issues-modal:not([hidden]) .as-draft")
    assert page.evaluate(DIALOG) == OPEN
    assert page.evaluate("window.drafted") == [["demo", item]] and page.evaluate("window.told") == []
    page.close()


@pytest.mark.parametrize("item", ["", "7"])
def test_the_keyboard_reaches_it_shows_where_it_is_and_presses_it(browser, item):
    page = open_chat(browser, item=item)
    # It is the stop before the message box.
    page.keyboard.press("Shift+Tab")
    assert page.evaluate("document.activeElement.id") == "as-issues"
    ring = page.evaluate(LOOK)["link"]["ring"]
    assert ring[0] == "solid" and ring[1] >= 2 and ring[2] != NOTHING, ring
    at = page.evaluate(PLACED)
    assert at["link"]["right"] + ring[1] + 2 <= at["panel"]["right"], (at, ring)   # the ring is inside the panel too
    page.keyboard.press("Enter")
    page.wait_for_selector("#as-issues-modal:not([hidden]) .as-draft")
    assert page.evaluate(DIALOG) == OPEN and page.evaluate("window.drafted") == [["demo", item]]
    page.close()


@pytest.mark.parametrize("events, running, said", [
    (SAID, True, "Wait for the assistant to finish answering first."),
    ([], False, "Talk through what you want first, then turn it into issues."),
])
def test_it_says_why_when_there_is_nothing_to_draft_from_yet(browser, events, running, said):
    for item in ("", "7"):
        page = open_chat(browser, item=item, events=events, running=running)
        assert page.evaluate(PLACED)["hit"] == "as-issues"   # there all the same, as it was in the bar
        page.click("#as-issues")
        page.wait_for_function("window.told.length === 1")
        assert page.evaluate("window.told") == [said]
        assert page.evaluate(DIALOG) == CLOSED and page.evaluate("window.drafted") == []
        page.close()


def gone(page, was):
    """The link takes no room, and a click where it was does not land on it."""
    x, y = (was["link"]["left"] + was["link"]["right"]) / 2, (was["link"]["top"] + was["link"]["bottom"]) / 2
    on = page.evaluate("([x, y]) => document.elementFromPoint(x, y)?.closest('#as-issues, #as-issues-row')?.id || ''", [x, y])
    form = page.evaluate("document.querySelector('#as-form').getClientRects().length > 0")
    return not page.evaluate(SHOWN) and on == "" and not form and page.get_by_role("button", name=LABEL, exact=True).count() == 0


@pytest.mark.parametrize("way_back", ["arrow", "button", "Escape"])
@pytest.mark.parametrize("item", ["", "7"])
def test_it_goes_with_the_message_box_while_history_is_open_and_comes_back_with_it(browser, item, way_back):
    page = open_chat(browser, item=item)
    before = page.evaluate(PLACED)
    page.click("#as-history")
    page.wait_for_function("document.querySelector('#as-history-view').getClientRects().length > 0")
    assert gone(page, before)
    # Not a stop for the keyboard either, from anywhere in the view.
    for _ in range(6):
        page.keyboard.press("Tab")
        assert page.evaluate("document.activeElement.id") != "as-issues"
    if way_back == "arrow":
        page.click("#as-history-back")
    elif way_back == "button":
        page.click("#as-history")
    else:
        page.keyboard.press("Escape")
    page.wait_for_function("document.querySelector('#as-history-view').hidden")
    assert page.evaluate(PLACED) == before   # where it was, with the message box under it
    page.click("#as-issues")
    page.wait_for_selector("#as-issues-modal:not([hidden]) .as-draft")
    assert page.evaluate(DIALOG) == OPEN
    page.close()


def open_side(page):
    """Open a side chat the one way there is: highlight text in the conversation, here the last words of the
    answer, which are on screen, and press the button that appears by it."""
    page.evaluate("""() => {
      const walker = document.createTreeWalker(document.querySelector("#as-convo .msg-agent"), NodeFilter.SHOW_TEXT);
      let last = null;
      for (let node = walker.nextNode(); node; node = walker.nextNode()) if (node.data.trim()) last = node;
      getSelection().setBaseAndExtent(last, last.data.length - 12, last, last.data.length - 2);
    }""")
    page.wait_for_function("document.querySelector('#as-pick').getClientRects().length > 0")
    page.click("#as-pick")
    page.wait_for_function("document.querySelector('#as-side-view').getClientRects().length > 0")


@pytest.mark.parametrize("item", ["", "7"])
def test_it_goes_with_the_message_box_while_a_side_chat_is_open_and_comes_back_with_it(browser, item):
    page = open_chat(browser, item=item)
    before = page.evaluate(PLACED)
    open_side(page)
    assert gone(page, before)
    assert page.locator("#as-side-view").get_by_text(LABEL).count() == 0   # the side chat has no such link of its own
    for _ in range(4):
        page.keyboard.press("Shift+Tab")
        assert page.evaluate("document.activeElement.id") != "as-issues"

    # History opened over the side chat closes it, and the link stays away; back from History it returns.
    page.click("#as-history")
    page.wait_for_function("document.querySelector('#as-history-view').getClientRects().length > 0")
    assert gone(page, before) and page.evaluate("document.querySelector('#as-side-view').hidden")
    page.click("#as-history-back")
    page.wait_for_function("document.querySelector('#as-history-view').hidden")
    assert page.evaluate(PLACED) == before

    # And back from a side chat itself.
    open_side(page)
    assert gone(page, before)
    page.click("#as-side-back")
    page.wait_for_function("document.querySelector('#as-side-view').hidden")
    assert page.evaluate(PLACED) == before
    page.click("#as-issues")
    page.wait_for_selector("#as-issues-modal:not([hidden]) .as-draft")
    assert page.evaluate(DIALOG) == OPEN and page.evaluate("window.sides") == 2
    page.close()


# ---- in the app: the real index.html, app.js, factory.js and assistant.js, with the Python side stubbed

# What they ask the Python side for (window.pywebview.api); anything else answers {}. A project with one work item,
# and something said in the project's chat and in the item's. `window.drafted` is as above.
APP_BRIDGE = """
const item = { item_id: "1", title: "Item 1", status: "IN_REVIEW", kind: "task", blocked_by: [], plan_issues: [], priority: 3, attempts: 0,
               created_at: 1700000000, updated_at: 1700000000, events: [], deps: [], deps_detail: [], plan_detail: [], plan: [], artifacts: [] };
const project = { id: "demo", repo_url: "https://github.com/acme/demo", tracker_type: "github", trigger_label: "agent", max_agents: 2,
                  busy: 0, paused: false, has_backlog: false, can_depend: true, counts: { READY: 0, IN_REVIEW: 1, FAILED: 0 } };
const chat = (id) => ({ workspace: "~/work/demo", checked_out: false, v: 1, running: false, assistant_model_id: "", default_model_id: "a-model",
                        events: [{ id: "u1", type: "user", v: 1, at: 1700000000, text: id ? "what item 1 still needs" : "what the project needs" }] });
window.drafted = [];
const backend = {
  get_settings: async () => ({ arn: "arn:aws:bedrock-agentcore:us-east-1:1:runtime/demo", region: "us-east-1", ui: {} }),
  list_sessions: async () => [], recent_repos: async () => [],
  check_connection: async () => ({ account: "1", runtime: { status: "READY" } }),
  factory_overview: async () => ({ connected: true, paused: false, projects: [project], working: [], needs: [] }),
  factory_board: async () => ({ items: [item], hidden_done: 0 }),
  factory_backlog: async () => ({ supported: false, issues: [] }),
  factory_item: async () => item,
  assistant_open: async (pid, id) => chat(id),
  assistant_poll: async (pid, v) => ({ events: [], v, running: false }),
  assistant_models: async () => ({ models: [{ id: "a-model", name: "A model" }] }),
  assistant_history: async () => ({ conversations: [] }),
  assistant_draft_issues: async (pid, id) => { window.drafted.push([pid, id]); return DRAFTS; },
};
window.pywebview = { api: new Proxy(backend, { get: (target, name) => target[name] || (async () => ({})) }) };
"""
# The link in the chat that `root` holds: how it is drawn and where it is, beside that chat's bar and message box.
APP_LINK = """(root) => {
  const at = (s) => document.querySelector(`${root} ${s}`), box = (s) => at(s).getBoundingClientRect();
  const el = at("#as-issues"), c = getComputedStyle(el), link = box("#as-issues"), form = box("#as-form"), convo = box("#as-convo"), panel = box("");
  return { text: el.textContent, chats: document.querySelectorAll("#as-issues").length,
           bar: [...at(".as-bar").querySelectorAll("button")].map((b) => b.id),
           drawn: [c.borderTopWidth, c.borderBottomWidth, c.backgroundColor, c.boxShadow],
           right: link.right - form.right, gap: form.top - link.bottom, under: link.top - convo.bottom,
           inside: panel.left <= link.left && link.right <= panel.right, room: [panel.right - form.right, form.left - panel.left],
           hit: document.elementFromPoint((link.left + link.right) / 2, (link.top + link.bottom) / 2)?.id || "" };
}"""


def test_in_the_app_it_is_above_the_message_box_of_the_assistant_tab_and_of_an_items_chat_tab(browser):
    page = browser.new_page(viewport={"width": 1500, "height": 700})
    errors = []
    page.on("pageerror", lambda e: errors.append(str(e)))
    page.add_init_script(f"const DRAFTS = {json.dumps(DRAFTS)};{APP_BRIDGE}")
    page.goto((UI / "index.html").as_uri())
    page.add_style_tag(content="* { animation: none !important; transition: none !important; }")
    page.wait_for_selector('.board .f-card[data-item="1"]')

    def check(root, bar, margin, drafted):
        seen = page.evaluate(APP_LINK, root)
        assert (seen["text"], seen["chats"], seen["bar"], seen["hit"]) == (LABEL, 1, bar, "as-issues"), seen
        assert seen["drawn"] == ["0px", "0px", NOTHING, "none"], seen
        assert abs(seen["right"]) <= 0.5 and 2 <= seen["gap"] <= 10 and seen["under"] >= -0.5 and seen["inside"], seen
        assert min(seen["room"]) >= margin - 0.5, seen   # the message box keeps its margins in the panel
        page.click(f"{root} #as-issues")
        page.wait_for_selector("#as-issues-modal:not([hidden]) .as-draft")
        assert page.evaluate(DIALOG) == OPEN and page.evaluate("window.drafted") == drafted
        page.click("#as-issues-modal [data-close]")
        page.wait_for_selector("#as-issues-modal", state="hidden")

    # A work item's Chat tab, in the item's panel.
    page.evaluate("() => window.Factory.openItemChat('demo', '1')")
    page.wait_for_selector("#f-drawer #dr-main #as-convo .msg-user")
    check("#dr-main", ["as-ws", "as-history", "as-reset"], 16, [["demo", "1"]])

    # The project's chat, in the Assistant tab.
    page.click('#f-tabs > [role="tab"][data-ftab="assistant"]')
    page.wait_for_selector("#f-body #as-convo .msg-user")
    check("#f-body", ["as-model", "as-ws", "as-history", "as-reset"], 24, [["demo", "1"], ["demo", ""]])
    assert errors == []
    page.close()
