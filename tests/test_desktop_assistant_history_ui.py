"""The chat's History view: the real styles.css and assistant.js in a headless Chromium with the app's bridge
stubbed, as a project's chat and as a work item's; and, for a work item's conversation that a search in the
project's chat found, the whole app. Skipped where Playwright has no browser to run."""

import json
from pathlib import Path

import pytest

pytest.importorskip("playwright.sync_api")

UI = Path(__file__).parent.parent / "desktop" / "ui"
NOW = "2025-06-03T15:30:00Z"   # the page's clock, in UTC: 1748964600
EVENTS = [{"id": "e1", "type": "user", "v": 1, "at": 1748964000, "text": "how does a piece drop?"},
          {"id": "e2", "type": "text", "v": 2, "at": 1748964060, "text": "One row each tick."}]
INFO = {"workspace": "~/.cloudagent/workspaces/acme-storefront", "checked_out": True, "events": EVENTS, "v": 2, "running": False,
        "assistant_model_id": "", "default_model_id": "us.anthropic.claude-sonnet-4-5"}
# As assistant_history() returns them: newest first by `active_at`. The titles are not in alphabetical order,
# the counts not in numerical order, and one title is markup that must be shown as text.
PAST = [
    {"id": "a" * 32, "title": "Why is the search page slow?", "created_at": 1748959000, "active_at": 1748960040, "messages": 12, "item_id": ""},
    {"id": "b" * 32, "title": "<img src=x onerror=window.pwned=1> & co", "created_at": 1748870000, "active_at": 1748872800, "messages": 1, "item_id": ""},
    {"id": "c" * 32, "title": "Explain how this codebase is organised", "created_at": 1735030000, "active_at": 1735034400, "messages": 2, "item_id": ""},
]
DATES = ["Jun 3, 2:14 PM", "Jun 2", "Dec 24, 2024"]   # today with its time, this year, another year
COUNTS = ["12 messages", "1 message", "2 messages"]
ITEM_PAST = [{"id": "d" * 32, "title": "What did the agent change?", "created_at": 1748950000, "active_at": 1748953800, "messages": 4, "item_id": "7"}]
# Past conversations of other work items of the project: what a search from the project's chat finds as well,
# each with the item it belongs to. One item's id is a number, the other's is not.
OTHERS = [
    {"id": "e" * 32, "title": "Why does the redirect drop the page?", "created_at": 1748960100, "active_at": 1748961000, "messages": 6, "item_id": "12"},
    {"id": "f" * 32, "title": "Is it rebuilt on every deploy?", "created_at": 1748690000, "active_at": 1748700000, "messages": 3, "item_id": "PROJ-4"},
]
# The conversation of INFO as assistant_history() lists it once something was said in it: ahead of the past ones,
# and marked. In an item's chat it has that item's id.
CURRENT = {"id": "9" * 32, "title": "how does a piece drop?", "created_at": 1748964000, "active_at": 1748964060, "messages": 2, "item_id": "",
           "current": True}
EMPTY = "No past conversations yet. New chat saves the current one here."
# What was said in each of them, as far as assistant_history_search() looks: the stub finds a conversation by the
# words of its title and of this, and this is the `excerpt` it answers with. One is markup, to be shown as text.
SAID = {
    "a" * 32: "…nothing is cached, so every keystroke builds the index again…",
    "b" * 32: "<b onmouseover=window.pwned=2>Bold</b> & the index is in `index.py`",
    "c" * 32: "`app.py` holds the routes, and `tests/` has one file for each.",
    "d" * 32: "`after_login` now returns the page you asked for before signing in.",
    "e" * 32: "The redirect reads the index before anything is cached.",
    "f" * 32: "Yes: a deploy drops the index and builds it again.",
    "9" * 32: "One row each tick, and the index of its row goes up by one.",
}
# What assistant_history_open() returns: what assistant_open() does, for the conversation that was reopened.
SHOT = "data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNkYPhfDwAChwGA60e6kgAAAABJRU5ErkJggg=="
REOPENED = {**INFO, "v": 3, "events": [
    {"id": "p1", "type": "user", "v": 1, "at": 1748959000, "text": "Why is the search page slow?", "images": [{"id": "0123456789ab.png", "name": "search-page.png"}]},
    {"id": "p2", "type": "text", "v": 2, "at": 1748959060, "text": "Nothing is cached."},
    {"id": "p3", "type": "user", "v": 3, "at": 1748960040, "text": "Is it this one?"},
]}
BUSY = ("The assistant is still answering, or a command is waiting for your OK. "
        "Stop it or let it finish, then open another conversation.")

# What assistant.js takes from app.js (window.CA) and from the Python side (api()). `window.asked` is every
# assistant_history call's arguments; `window.past` is what the next one answers with, or the error it fails with.
# `window.opened`, `window.pictures` and `window.sent` are the arguments of every assistant_history_open,
# assistant_image and assistant_send call, and `window.toasts` what call() said about the ones that failed.
# assistant_history_open waits for `window.holdOpen` and fails with `window.refuse` when they are set.
# `window.renamed`, `window.deleted` and `window.cleared` are the arguments of every assistant_history_rename,
# assistant_history_delete and assistant_history_clear call; the first two fail with `window.refuse` as well.
# `window.confirms` is what every confirmDialog() was asked, and `window.answer` what it says: OK, or Cancel.
# `window.searched` is every assistant_history_search call's arguments. It answers with the conversations of
# `window.past` that have every word of the query in their title or in SAID, each with its `excerpt`, as they are
# when it is asked; the answer to a query that `window.slow` has a promise for waits for it, and one that is
# `window.broken` fails. Asked from the project's chat for something, it also looks through `window.others`, the
# past conversations of the project's work items (none, unless a test says so), and answers newest first.
# `window.items` is every factory_item call's arguments: it fails when `window.missing` is set, as it does for an
# item that is no longer in the factory. `window.panels` is the arguments of every window.Factory.openItemChat
# call, `window.told` what toast() was given, and `window.steps` the order those three and assistant_history_open
# were called in.
BRIDGE = """
window.searched = []; window.slow = {}; window.broken = "";
window.others = () => []; window.items = []; window.missing = false; window.panels = []; window.told = []; window.steps = [];
const found = (project, query, item) => {
  const words = query.toLowerCase().split(/\\s+/).filter(Boolean);
  const has = (c) => words.every((w) => `${c.title} ${SAID[c.id] || ""}`.toLowerCase().includes(w));
  const looked = [...window.past(project, item), ...(!item && words.length ? window.others(project) : [])];
  if (looked.some((c) => c.item_id !== looked[0].item_id)) looked.sort((a, b) => b.active_at - a.active_at);
  return looked.filter(has).map((c) => ({ ...c, excerpt: words.length ? SAID[c.id] || c.title : "" }));
};
window.asked = []; window.polls = 0; window.escaped = 0;
window.opened = []; window.pictures = []; window.sent = []; window.toasts = [];
window.renamed = []; window.deleted = []; window.cleared = []; window.confirms = []; window.answer = true;
window.incoming = [];   // events the next assistant_poll brings
window.past = (project, item) => (item ? ITEM_PAST : PAST);
const backend = {
  assistant_open: async () => INFO,
  assistant_poll: async (project, v) => {
    window.polls++;
    const events = window.incoming.splice(0);
    return { events, v: events.length ? events[events.length - 1].v : v, running: INFO.running };
  },
  assistant_models: async () => ({ models: [] }),
  assistant_history: async (project, item) => {
    window.asked.push([project, item]);
    if (window.hold) await window.hold;
    return { conversations: window.past(project, item) };
  },
  assistant_history_search: async (project, query, item) => {
    window.searched.push([project, query, item]);
    const conversations = found(project, query, item);
    if (window.slow[query]) await window.slow[query];
    if (query === window.broken) throw new Error(`Couldn't search for <${query}>.`);
    return { conversations };
  },
  assistant_history_open: async (project, id, item) => {
    window.opened.push([project, id, item]); window.steps.push("open");
    if (window.holdOpen) await window.holdOpen;
    if (window.refuse) throw new Error(window.refuse);
    return REOPENED;
  },
  assistant_history_rename: async (project, id, title, item) => {
    window.renamed.push([project, id, title, item]);
    if (window.refuse) throw new Error(window.refuse);
    return { ...[...window.past(project, item), ...window.others(project)].find((c) => c.id === id), title };
  },
  assistant_history_delete: async (project, id, item) => {
    window.deleted.push([project, id, item]);
    if (window.refuse) throw new Error(window.refuse);
    return null;
  },
  assistant_history_clear: async (project, item) => {
    window.cleared.push([project, item]);
    return { deleted: window.past(project, item).length };
  },
  assistant_image: async (project, id, item) => { window.pictures.push([project, id, item]); return SHOT; },
  assistant_send: async (project, text, item, images) => {
    window.sent.push([project, text, item, images.length]);
    return { events: [...REOPENED.events, { id: "p4", type: "user", v: 4, at: 1748964600, text }], v: 4, running: false };
  },
  factory_board: async () => ({ items: [] }),
  factory_item: async (project, id) => {
    window.items.push([project, id]); window.steps.push("item");
    if (window.missing) throw new Error(`There's no item '${id}' in '${project}'.`);
    return { item_id: id, title: `Item ${id}`, status: "IN_REVIEW" };
  },
};
window.Factory = { openItemChat: (project, id) => { window.panels.push([project, id]); window.steps.push("panel"); } };
window.CA = {
  $: (s) => document.querySelector(s), esc: (s) => String(s).replace(/[&<>"]/g, (c) => `&#${c.charCodeAt(0)};`),
  api: () => backend, errMsg: (e) => e?.message || String(e), toast(text) { window.told.push(text); window.steps.push("told"); },
  call: async (name, ...args) => { try { return await backend[name](...args); } catch (e) { window.toasts.push(e.message); throw e; } },
  ICONS: new Proxy({}, { get: () => "" }), autosize() {},
  confirmDialog: async (asked) => { window.confirms.push(asked); return window.answer; },
};
window.renderMarkdown = (text) => window.CA.esc(text);
// Stands in for the app's own Escape, which closes an item's panel: it must not hear the one that closes the view.
document.addEventListener("keydown", (e) => { if (e.key === "Escape") window.escaped++; });
"""

# What the panel shows: which of its three parts take room, and the list's rows as they read.
SEEN = """() => {
  const shown = (s) => { const el = document.querySelector(s); return !!el && el.getClientRects().length > 0; };
  const text = (el, s) => el.querySelector(s)?.textContent.trim() ?? null;
  const view = document.querySelector("#as-history-view"), button = document.querySelector("#as-history");
  return {
    view: shown("#as-history-view"), convo: shown("#as-convo"), form: shown("#as-form"), input: shown("#as-input"),
    expanded: button.getAttribute("aria-expanded"),
    heading: text(view, "h3"),
    // The way back: an arrow with no words on it, so what it is called and what, if anything, it reads.
    back: view.querySelector("#as-history-back")?.getAttribute("aria-label") ?? null, backText: text(view, "#as-history-back"),
    rows: [...view.querySelectorAll("[data-history-open]")].map((row) => ({
      id: row.dataset.historyOpen, tag: row.tagName, focusable: row.tabIndex >= 0 && !row.disabled,
      off: row.disabled && row.getAttribute("aria-disabled") === "true",
      title: text(row, ".as-history-title"), date: text(row, ".as-history-date"), count: text(row, ".as-history-count"),
      excerpt: text(row, ".as-history-excerpt"),   // what a search found it by; null in the plain list
      of: text(row, ".as-history-of"),             // the work item it belongs to, on a result from another chat; else null
      current: text(row, ".as-history-current"),   // "Current" on the conversation the person is in; else null
    })),
    text: document.querySelector("#as-history-list").innerText.trim(),
    spinner: !!view.querySelector(".loading .spinner"), error: text(view, ".dr-note.bad"),
    why: shown("#as-history-note") ? text(view, "#as-history-note") : null,   // why no row can be opened, when it says so
    messages: [...document.querySelectorAll("#as-convo .msg-user, #as-convo .msg-agent")].map((m) => m.textContent.trim()),
    shots: [...document.querySelectorAll("#as-convo img.msg-shot")].map((img) => [img.alt, img.src]),
  };
}"""


def open_chat(browser, item="", scheme="light", width=900):
    page = browser.new_page(viewport={"width": 1000, "height": 500}, color_scheme=scheme, locale="en-US", timezone_id="UTC")
    page.clock.set_fixed_time(NOW)
    page.set_content(f'<body style="margin:0"><div id="host" class="tab-panel" style="height:400px;width:{width}px"></div>')
    page.add_style_tag(path=str(UI / "styles.css"))
    page.add_script_tag(content=f"const ITEM = {json.dumps(item)}, INFO = {json.dumps(INFO)}, PAST = {json.dumps(PAST)}, CURRENT = {json.dumps(CURRENT)}, ITEM_PAST = {json.dumps(ITEM_PAST)}, OTHERS = {json.dumps(OTHERS)}, SAID = {json.dumps(SAID)}, "
                                f"REOPENED = {json.dumps(REOPENED)}, SHOT = {json.dumps(SHOT)};{BRIDGE}")
    page.add_script_tag(path=str(UI / "assistant.js"))
    page.evaluate("(item) => window.Assistant.show('demo', document.querySelector('#host'), { item })", item)
    page.wait_for_function("document.querySelector('#as-convo .msg-user')")   # the conversation has loaded
    return page


def open_history(page, rows=None):
    page.click("#as-history")
    if rows is not None:
        page.wait_for_function("(n) => document.querySelectorAll('#as-history-view [data-history-open]').length === n", arg=rows)
    return page.evaluate(SEEN)


def test_the_bar_has_history_between_turn_into_issues_and_new_chat(browser):
    for item in ("", "7"):
        page = open_chat(browser, item=item)
        buttons = page.evaluate("() => [...document.querySelectorAll('.as-bar > button')].map((b) => [b.id, b.getAttribute('aria-label') || b.textContent.trim()])")
        assert buttons == [["as-issues", "Turn into issues"], ["as-history", "History"], ["as-reset", "New chat"]], item
        assert page.get_by_role("button", name="History", exact=True).count() == 1
        seen = page.evaluate(SEEN)   # closed, and nothing asked for, until the button is pressed
        assert not seen["view"] and seen["convo"] and seen["form"] and seen["rows"] == [] and seen["expanded"] == "false"
        assert page.evaluate("window.asked") == []
        page.close()


@pytest.mark.parametrize("scheme", ["light", "dark"])
def test_the_button_lists_the_past_conversations_in_the_order_returned(browser, scheme):
    page = open_chat(browser, scheme=scheme)
    seen = open_history(page, rows=3)
    # In place of the conversation and the composer, under a header with the title and the way back.
    assert seen["view"] and not seen["convo"] and not seen["form"] and seen["expanded"] == "true"
    # The way back is an arrow: it is named for where it leads and has no words on it, and nothing else there says it.
    assert seen["heading"] == "History" and seen["back"] == "Back to chat" and seen["backText"] == ""
    assert page.get_by_role("button", name="Back to chat", exact=True).count() == 1
    assert "Back to chat" not in page.inner_text("#as-history-view")
    assert page.evaluate("window.asked") == [["demo", ""]]
    # One row each, as returned: the title, when it was last active, how many messages.
    assert [row["id"] for row in seen["rows"]] == [c["id"] for c in PAST]
    assert [row["title"] for row in seen["rows"]] == [c["title"] for c in PAST]
    assert [row["date"] for row in seen["rows"]] == DATES
    assert [row["count"] for row in seen["rows"]] == COUNTS
    assert all(row["tag"] == "BUTTON" and row["focusable"] for row in seen["rows"])
    assert not seen["spinner"] and seen["error"] is None
    # A title is text, whatever is in it.
    assert page.evaluate("() => [window.pwned, document.querySelectorAll('#as-history-view img').length]") == [None, 0]
    # Each row is inside the panel and under the one before it, with its title on the left.
    boxes = page.evaluate("""() => [...document.querySelectorAll("#as-history-view [data-history-open]")].map((row) => {
      const b = row.getBoundingClientRect(), t = row.querySelector(".as-history-title").getBoundingClientRect(), m = row.querySelector(".as-history-meta").getBoundingClientRect();
      return { left: b.left, right: b.right, top: b.top, bottom: b.bottom, title: t.left, titleEnd: t.right, meta: m.left, metaEnd: m.right };
    })""")
    for above, below in zip(boxes, boxes[1:]):
        assert above["bottom"] <= below["top"] + 0.5, boxes
    for box in boxes:
        assert 0 <= box["left"] <= box["title"] and box["titleEnd"] <= box["meta"] + 0.5 and box["metaEnd"] <= box["right"] <= 900, boxes
    # The rows are the panel's colours in either scheme: text that stands out from a row that is light or dark with it.
    row, title, date = page.evaluate("""() => ["[data-history-open]", ".as-history-title", ".as-history-date"].map((s, n) =>
      getComputedStyle(document.querySelector(`#as-history-view ${s}`))[n ? "color" : "backgroundColor"].match(/[\\d.]+/g).slice(0, 3).map(Number))""")
    assert (sum(row) < 384) == (scheme == "dark") and (sum(title) > 384) == (scheme == "dark"), (row, title)
    assert abs(sum(title) - sum(row)) > abs(sum(date) - sum(row)) > 150, (row, title, date)   # the date is quieter than the title

    # Nothing is in the way of opening one.
    assert seen["why"] is None and not any(row["off"] for row in seen["rows"])
    page.close()


def test_a_narrow_panel_keeps_every_row_inside_it(browser):
    page = open_chat(browser, item="7", width=300)
    page.evaluate("() => { window.past = () => PAST; }")
    open_history(page, rows=3)
    boxes = page.evaluate("""() => [".as-history-head h3", "#as-history-clear", "#as-history-back", "#as-history-search", ...PAST.map((c) => `[data-history-open="${c.id}"]`),
                                    ".as-history-date", ".as-history-count", "[data-history-rename]", "[data-history-delete]"].map((s) => {
      const b = document.querySelector(s).getBoundingClientRect();
      return [s, b.left, b.right, b.width];
    })""")
    for name, left, right, width in boxes:
        assert left >= 0 and right <= 300 and width > 0, (name, boxes)
    assert page.evaluate("document.querySelector('#host').scrollWidth") <= 300
    page.close()


def test_it_shows_a_spinner_while_loading_then_the_empty_state(browser):
    page = open_chat(browser)
    page.evaluate("() => { window.hold = new Promise((done) => { window.release = done; }); window.past = () => []; }")
    seen = open_history(page)
    assert seen["view"] and seen["spinner"] and seen["rows"] == [] and seen["text"] == "Loading…"
    page.evaluate("window.release()")
    page.wait_for_function("!document.querySelector('#as-history-view .loading')")
    seen = page.evaluate(SEEN)
    assert seen["text"] == EMPTY and seen["rows"] == [] and seen["error"] is None
    page.close()


def test_a_failed_call_shows_its_error_in_the_view(browser):
    page = open_chat(browser)
    page.evaluate("() => { window.past = () => { throw new Error('Unknown project <demo>.'); }; }")
    page.click("#as-history")
    page.wait_for_selector("#as-history-view .dr-note.bad")
    seen = page.evaluate(SEEN)
    assert seen["view"] and seen["error"] == "Unknown project <demo>." and seen["rows"] == [] and not seen["spinner"]
    # Asked again the next time it is opened, and shown once it can be read.
    page.evaluate("() => { window.past = () => PAST; }")
    page.click("#as-history-back")
    assert [row["title"] for row in open_history(page, rows=3)["rows"]] == [c["title"] for c in PAST]
    assert page.evaluate("window.asked.length") == 2
    page.close()


@pytest.mark.parametrize("way_back", ["back", "escape"])
def test_back_returns_to_the_conversation_with_the_composer_and_the_draft(browser, way_back):
    page = open_chat(browser)
    page.fill("#as-input", "a half-written question")
    open_history(page, rows=3)
    if way_back == "back":
        page.click("#as-history-back")
    else:
        page.keyboard.press("Escape")
    seen = page.evaluate(SEEN)
    assert not seen["view"] and seen["convo"] and seen["form"] and seen["input"] and seen["expanded"] == "false"
    assert seen["rows"] == []
    assert page.input_value("#as-input") == "a half-written question"
    assert page.evaluate("document.activeElement.id") == "as-input"
    assert page.evaluate("document.querySelector('#as-convo .msg-user').textContent") == "how does a piece drop?"
    # The Escape that closed the view went no further; one with the view closed is the app's as before.
    assert page.evaluate("window.escaped") == 0
    page.keyboard.press("Escape")
    assert page.evaluate("window.escaped") == 1 and not page.evaluate(SEEN)["view"]
    page.close()


@pytest.mark.parametrize("way_back", ["back", "escape"])
@pytest.mark.parametrize("item", ["", "7"])
def test_history_pressed_with_the_view_open_leaves_the_view_as_it_is(browser, item, way_back):
    # More past conversations than the panel has room for, every one found by the word that is typed.
    many = [{"id": f"{n:032x}", "title": f"Where is the index built, part {n + 1}?", "created_at": 1748000000 - n * 3600,
             "active_at": 1748000600 - n * 3600, "messages": 2, "item_id": item} for n in range(30)]
    page = open_chat(browser, item=item)
    page.fill("#as-input", "a half-written question")
    page.evaluate("(many) => { window.past = () => many; }", many)
    open_history(page, rows=len(many))
    page.fill(SEARCH, "index")
    shown(page, many)
    page.wait_for_timeout(PAUSE)
    # What the view is like before the click: scrolled part of the way down its results.
    state = """() => {
      const list = document.querySelector("#as-history-list"), button = document.querySelector("#as-history");
      return { scroll: list.scrollTop, search: document.querySelector("#as-history-search").value, on: button.classList.contains("on"),
               same: document.querySelector("#as-history-view [data-history-open]") === window.firstRow,
               asked: window.asked.length, searched: window.searched.length };
    }"""
    page.evaluate("""() => {
      window.firstRow = document.querySelector("#as-history-view [data-history-open]");
      document.querySelector("#as-history-list").scrollTop = 120;
    }""")
    before, was = page.evaluate(SEEN), page.evaluate(state)
    assert before["view"] and not before["convo"] and not before["form"] and before["expanded"] == "true"
    assert was == {"scroll": 120, "search": "index", "on": True, "same": True, "asked": 1, "searched": 1}
    assert [row["id"] for row in before["rows"]] == [c["id"] for c in many]

    # The button again, and once more: the view stays, and nothing in it or under it has changed or is asked for again.
    for _ in range(2):
        page.click("#as-history")
        page.wait_for_timeout(PAUSE)
        seen = page.evaluate(SEEN)
        assert seen["view"] and not seen["convo"] and not seen["form"] and seen["expanded"] == "true"
        assert seen == before and page.evaluate(state) == was
        assert page.evaluate("window.asked") == [["demo", item]] and page.evaluate("window.searched") == [["demo", "index", item]]

    # The ways back still lead to the conversation, with what was typed in the message box and the caret in it.
    if way_back == "back":
        page.click("#as-history-back")
    else:
        page.keyboard.press("Escape")
    seen = page.evaluate(SEEN)
    assert not seen["view"] and seen["convo"] and seen["form"] and seen["input"] and seen["expanded"] == "false"
    assert seen["rows"] == [] and seen["messages"] == before["messages"]
    assert not page.evaluate("document.querySelector('#as-history').classList.contains('on')")
    assert page.input_value("#as-input") == "a half-written question"
    assert page.evaluate("document.activeElement.id") == "as-input"
    assert page.evaluate("window.escaped") == 0

    # From the conversation the button opens the view as before: the whole list, with an empty search box.
    page.click("#as-history")
    page.wait_for_function("window.asked.length === 2")
    shown(page, many, found=False)
    assert page.input_value(SEARCH) == "" and page.evaluate(SEEN)["expanded"] == "true"
    page.close()


def test_an_items_chat_asks_for_that_items_conversations(browser):
    page = open_chat(browser, item="7")
    seen = open_history(page, rows=1)
    assert page.evaluate("window.asked") == [["demo", "7"]]
    assert [(row["id"], row["title"], row["date"], row["count"]) for row in seen["rows"]] == [("d" * 32, "What did the agent change?", "Jun 3, 12:30 PM", "4 messages")]
    assert seen["view"] and not seen["convo"] and not seen["form"]
    page.close()


def test_leaving_the_chat_closes_the_view_and_a_late_answer_is_dropped(browser):
    page = open_chat(browser)
    open_history(page, rows=3)
    # Another chat: it starts on its conversation, and its own History asks for its own list.
    page.evaluate("() => window.Assistant.show('demo', document.querySelector('#host'), { item: '7' })")
    page.wait_for_function("document.querySelector('#as-convo .msg-user')")
    seen = page.evaluate(SEEN)
    assert not seen["view"] and seen["convo"] and seen["form"] and seen["rows"] == []
    assert [row["id"] for row in open_history(page, rows=1)["rows"]] == ["d" * 32]

    # hide() closes it too: shown again, the same chat is on its conversation.
    page.evaluate("() => window.Assistant.hide()")
    page.evaluate("() => window.Assistant.show('demo', document.querySelector('#host'), { item: '7' })")
    page.wait_for_function("document.querySelector('#as-convo .msg-user')")
    assert not page.evaluate(SEEN)["view"]

    # A list that arrives after the view was closed is not put into it, nor into the next opening's.
    page.evaluate("() => { window.hold = new Promise((done) => { window.release = done; }); }")
    page.click("#as-history")
    page.click("#as-history-back")
    page.evaluate("() => { const release = window.release; window.hold = null; window.past = () => []; release(); }")
    seen = open_history(page)
    page.wait_for_function("!document.querySelector('#as-history-view .loading')")
    assert page.evaluate(SEEN)["text"] == EMPTY
    page.close()


def test_the_conversation_is_still_polled_while_the_view_is_open(browser):
    page = open_chat(browser)
    page.evaluate("() => { INFO.running = true; }")   # as it is while the assistant answers
    page.evaluate("() => window.Assistant.show('demo', document.querySelector('#host'))")
    page.wait_for_function("window.polls > 0")
    open_history(page, rows=3)
    # What the assistant says meanwhile is in the conversation when the view is closed.
    page.evaluate("""() => { window.at = window.polls;
                             window.incoming.push({ id: "e3", type: "text", v: 3, at: 1748964120, text: "And faster each level." }); }""")
    page.wait_for_function("window.polls > window.at + 1")
    seen = page.evaluate(SEEN)
    assert seen["view"] and not seen["convo"] and len(seen["rows"]) == 3
    page.click("#as-history-back")
    assert page.evaluate("() => [...document.querySelectorAll('#as-convo .msg-agent')].map((m) => m.textContent.trim())") == ["One row each tick.", "And faster each level."]
    assert page.evaluate("() => document.querySelector('#as-send').textContent") == "Stop"
    page.close()


def row_of(conversation):
    return f'#as-history-view [data-history-open="{conversation["id"]}"]'


WAS = ["how does a piece drop?", "One row each tick."]                                     # the conversation of INFO
NOW_SHOWN = ["Why is the search page slow?", "Nothing is cached.", "Is it this one?"]      # the one of REOPENED


def test_a_click_on_a_row_reopens_that_conversation_and_the_next_message_continues_it(browser):
    page = open_chat(browser)
    page.fill("#as-input", "a half-written question")
    open_history(page, rows=3)
    page.click(row_of(PAST[1]))
    page.wait_for_function("document.querySelector('#as-history-view').hidden")
    # One call, for this chat and that conversation, and nothing asked of the person first.
    assert page.evaluate("window.opened") == [["demo", PAST[1]["id"], ""]]
    # The view is closed, and the conversation is the reopened one in full, with the composer under it.
    seen = page.evaluate(SEEN)
    assert not seen["view"] and seen["convo"] and seen["form"] and seen["input"] and seen["expanded"] == "false"
    assert seen["messages"] == NOW_SHOWN
    assert page.evaluate("document.activeElement.id") == "as-input"
    assert page.evaluate("document.querySelector('#as-send').textContent") == "Send"
    # Its screenshot is read the way any message's is, and shown in the message it was sent with.
    page.wait_for_function("document.querySelector('#as-convo img.msg-shot')?.naturalWidth > 0")
    assert page.evaluate(SEEN)["shots"] == [["search-page.png", SHOT]]
    assert page.evaluate("window.pictures") == [["demo", "0123456789ab.png", ""]]
    assert page.evaluate("!!document.querySelector('#as-convo .msg-user img.msg-shot')")
    # What was typed before belongs to the chat, not to the conversation: it is still in the box.
    assert page.input_value("#as-input") == "a half-written question"

    # The next message goes to the same chat, and is shown under the reopened messages.
    page.fill("#as-input", "and with a cache?")
    page.keyboard.press("Enter")
    page.wait_for_function("document.querySelectorAll('#as-convo .msg-user').length === 3")
    assert page.evaluate("window.sent") == [["demo", "and with a cache?", "", 0]]
    assert page.evaluate(SEEN)["messages"] == NOW_SHOWN + ["and with a cache?"]
    assert page.evaluate("window.pictures.length") == 1   # the screenshot was not read again
    assert page.evaluate("window.toasts") == []
    page.close()


def test_an_items_chat_reopens_one_of_its_own_conversations(browser):
    page = open_chat(browser, item="7")
    open_history(page, rows=1)
    page.click(row_of(ITEM_PAST[0]))
    page.wait_for_function("document.querySelector('#as-convo img.msg-shot')?.naturalWidth > 0")
    assert page.evaluate("window.opened") == [["demo", ITEM_PAST[0]["id"], "7"]]
    assert page.evaluate("window.pictures") == [["demo", "0123456789ab.png", "7"]]
    seen = page.evaluate(SEEN)
    assert not seen["view"] and seen["form"] and seen["messages"] == NOW_SHOWN
    page.fill("#as-input", "what did it change?")
    page.keyboard.press("Enter")
    page.wait_for_function("document.querySelectorAll('#as-convo .msg-user').length === 3")
    assert page.evaluate("window.sent") == [["demo", "what did it change?", "7", 0]]
    page.close()


def test_no_row_can_be_opened_while_the_assistant_is_busy_and_the_view_says_why(browser):
    page = open_chat(browser)
    page.evaluate("() => { INFO.running = true; }")   # answering, or waiting for an approval
    page.evaluate("() => window.Assistant.show('demo', document.querySelector('#host'))")
    page.wait_for_function("window.polls > 0")
    seen = open_history(page, rows=3)
    assert seen["why"] == BUSY and all(row["off"] and not row["focusable"] for row in seen["rows"])
    # The line is above the list and inside the panel.
    note, rows = page.evaluate("""() => [".as-history-note", ".as-history-rows"].map((s) => {
      const b = document.querySelector(s).getBoundingClientRect();
      return { left: b.left, right: b.right, top: b.top, bottom: b.bottom };
    })""")
    assert 0 <= note["left"] and note["right"] <= 900 and note["bottom"] <= rows["top"], (note, rows)
    # A click does nothing, and neither does one that gets past the disabled button.
    page.click(row_of(PAST[0]), force=True)
    page.evaluate("(s) => { const row = document.querySelector(s); row.disabled = false; row.click(); }", row_of(PAST[0]))
    page.evaluate("() => { window.at = window.polls; }")
    page.wait_for_function("window.polls > window.at + 1")
    seen = page.evaluate(SEEN)
    assert page.evaluate("window.opened") == [] and seen["view"] and len(seen["rows"]) == 3

    # Once it has finished, the next poll makes the rows usable and takes the line away: the view was not reopened.
    page.evaluate("() => { INFO.running = false; }")
    page.wait_for_function("document.querySelector('#as-history-note').hidden")
    seen = page.evaluate(SEEN)
    assert seen["view"] and seen["why"] is None and page.evaluate("window.asked.length") == 1
    assert all(row["focusable"] and not row["off"] for row in seen["rows"])
    assert page.evaluate("() => [...document.querySelectorAll('[data-history-open]')].map((row) => row.getAttribute('aria-disabled'))") == ["false"] * 3
    page.click(row_of(PAST[0]))
    page.wait_for_function("document.querySelector('#as-history-view').hidden")
    assert page.evaluate("window.opened") == [["demo", PAST[0]["id"], ""]]
    assert page.evaluate(SEEN)["messages"] == NOW_SHOWN
    page.close()


def test_the_line_comes_when_the_assistant_starts_answering_under_an_open_view(browser):
    page = open_chat(browser)
    seen = open_history(page, rows=3)
    assert seen["why"] is None and not any(row["off"] for row in seen["rows"])
    # The backend refuses, as it does when it knows more than the page: its message is shown, the view stays
    # open on the same list, and the conversation underneath is the one it was.
    page.evaluate("() => { window.refuse = 'The assistant is still answering. Stop it or wait, then open the other conversation.'; INFO.running = true; }")
    page.click(row_of(PAST[2]))
    page.wait_for_function("!document.querySelector('#as-history-note').hidden")
    page.wait_for_function("document.querySelectorAll('#as-history-view [data-history-open]').length === 3")
    seen = page.evaluate(SEEN)
    assert page.evaluate("window.toasts") == ["The assistant is still answering. Stop it or wait, then open the other conversation."]
    assert page.evaluate("window.opened.length") == 1
    assert seen["view"] and not seen["convo"] and not seen["form"] and seen["expanded"] == "true"
    assert seen["why"] == BUSY and all(row["off"] for row in seen["rows"])   # what the poll after the refusal found
    page.click("#as-history-back")
    assert page.evaluate(SEEN)["messages"] == WAS
    page.close()


def test_a_refusal_leaves_the_view_open_and_the_rows_usable(browser):
    page = open_chat(browser)
    open_history(page, rows=3)
    page.evaluate("() => { window.refuse = 'That conversation is no longer in the history.'; window.past = () => PAST.slice(0, 2); }")
    page.click(row_of(PAST[2]))
    page.wait_for_function("window.toasts.length === 1")
    page.wait_for_function("document.querySelectorAll('#as-history-view [data-history-open]').length === 2")   # the list was read again
    seen = page.evaluate(SEEN)
    assert page.evaluate("window.toasts") == ["That conversation is no longer in the history."]
    assert seen["view"] and seen["why"] is None and not any(row["off"] for row in seen["rows"])
    # Another one opens as usual.
    page.evaluate("() => { window.refuse = ''; }")
    page.click(row_of(PAST[0]))
    page.wait_for_function("document.querySelector('#as-history-view').hidden")
    assert [call[1] for call in page.evaluate("window.opened")] == [PAST[2]["id"], PAST[0]["id"]]
    assert page.evaluate(SEEN)["messages"] == NOW_SHOWN
    page.close()


def test_a_double_click_opens_once_and_the_rows_are_off_until_the_answer(browser):
    page = open_chat(browser)
    open_history(page, rows=3)
    page.evaluate("() => { window.holdOpen = new Promise((done) => { window.release = done; }); }")
    page.dblclick(row_of(PAST[0]), force=True)
    page.click(row_of(PAST[1]), force=True)
    page.evaluate("(s) => document.querySelector(s).click()", row_of(PAST[1]))
    seen = page.evaluate(SEEN)
    assert page.evaluate("window.opened") == [["demo", PAST[0]["id"], ""]]
    assert seen["view"] and all(row["off"] for row in seen["rows"]) and seen["why"] is None   # off, but not because it is busy
    page.evaluate("window.release()")
    page.wait_for_function("document.querySelector('#as-history-view').hidden")
    assert page.evaluate("window.opened.length") == 1 and page.evaluate(SEEN)["messages"] == NOW_SHOWN
    # The next time the view is opened the rows are usable again.
    assert not any(row["off"] for row in open_history(page, rows=3)["rows"])
    page.close()


def test_a_conversation_that_arrives_after_the_chat_changed_is_not_shown_in_the_other_chat(browser):
    page = open_chat(browser)
    open_history(page, rows=3)
    page.evaluate("() => { window.holdOpen = new Promise((done) => { window.release = done; }); }")
    page.click(row_of(PAST[0]))
    page.evaluate("() => window.Assistant.show('demo', document.querySelector('#host'), { item: '7' })")
    page.wait_for_function("document.querySelector('#as-convo .msg-user')")
    page.evaluate("() => { const release = window.release; window.holdOpen = null; release(); }")
    # The item's chat is on its own conversation, and its rows were never held back by the other chat's call.
    seen = open_history(page, rows=1)
    assert not seen["rows"][0]["off"] and page.evaluate("window.opened.length") == 1
    page.click("#as-history-back")
    assert page.evaluate(SEEN)["messages"] == WAS
    page.close()


# ---- renaming and deleting a past conversation, and clearing the history

def rename_of(conversation):
    return f'#as-history-view [data-history-rename="{conversation["id"]}"]'


def delete_of(conversation):
    return f'#as-history-view [data-history-delete="{conversation["id"]}"]'


EDIT = "#as-history-view input.as-history-edit"
CLEAR = "#as-history-clear"
# The list as it reads row by row: the title, or what is in its text box while it is renamed, and what the two
# buttons beside it are called.
LISTED = """() => [...document.querySelectorAll("#as-history-view [data-history-item]")].map((item) => ({
  id: item.dataset.historyItem,
  title: item.querySelector(".as-history-title")?.textContent.trim() ?? null,
  editing: item.querySelector("input.as-history-edit")?.value ?? null,
  rename: item.querySelector("[data-history-rename]").getAttribute("aria-label"),
  delete: item.querySelector("[data-history-delete]").getAttribute("aria-label"),
}))"""


def titles(page):
    return [row["title"] for row in page.evaluate(LISTED)]


def calls(page):
    """Every call that changes the history or the conversation, as [renamed, deleted, cleared, opened]."""
    return page.evaluate("[window.renamed, window.deleted, window.cleared, window.opened]")


def answering(page):
    """As it is while the assistant answers: the rows cannot be opened."""
    page.evaluate("() => { INFO.running = true; }")
    page.evaluate("(item) => window.Assistant.show('demo', document.querySelector('#host'), { item })", page.evaluate("ITEM"))
    page.wait_for_function("window.polls > 0")


def test_each_row_has_rename_and_delete_beside_it_and_neither_opens_the_conversation(browser):
    page = open_chat(browser)
    open_history(page, rows=3)
    listed = page.evaluate(LISTED)
    assert [row["id"] for row in listed] == [c["id"] for c in PAST]
    assert [row["rename"] for row in listed] == [f"Rename {c['title']}" for c in PAST]
    assert [row["delete"] for row in listed] == [f"Delete {c['title']}" for c in PAST]
    assert page.get_by_role("button", name=f"Rename {PAST[0]['title']}", exact=True).count() == 1
    assert page.get_by_role("button", name=f"Delete {PAST[1]['title']}", exact=True).count() == 1   # markup in a title is text here too
    # Small buttons of the app's own kind, to the right of the part that opens the row and inside the list.
    boxes = page.evaluate("""() => [...document.querySelectorAll("#as-history-view [data-history-item]")].map((item) =>
      ["[data-history-open]", "[data-history-rename]", "[data-history-delete]"].map((s) => {
        const el = item.querySelector(s), b = el.getBoundingClientRect(), row = item.getBoundingClientRect();
        return { cls: el.className, tag: el.tagName, inside: !!el.closest("[data-history-open]"), left: b.left, right: b.right, width: b.width,
                 within: b.top >= row.top - 0.5 && b.bottom <= row.bottom + 0.5 && b.right <= row.right + 0.5 };
      }))""")
    for opens, rename, delete in boxes:
        assert rename["cls"] == delete["cls"] == "btn btn-icon btn-sm" and rename["tag"] == delete["tag"] == "BUTTON", boxes
        assert not rename["inside"] and not delete["inside"], boxes
        assert opens["right"] <= rename["left"] + 0.5 and rename["right"] <= delete["left"] + 0.5, boxes
        assert 20 <= rename["width"] <= 34 and 20 <= delete["width"] <= 34 and rename["within"] and delete["within"], boxes

    # Neither opens the conversation: not when its text box closes, and not when the question is answered.
    page.click(rename_of(PAST[0]))
    page.keyboard.press("Escape")
    page.evaluate("() => { window.answer = false; }")
    page.click(delete_of(PAST[0]))
    page.evaluate("() => { window.answer = true; }")
    page.click(delete_of(PAST[2]))
    page.wait_for_function("document.querySelectorAll('#as-history-view [data-history-open]').length === 2")
    seen = page.evaluate(SEEN)
    assert page.evaluate("window.opened") == [] and seen["view"] and not seen["convo"]
    page.click("#as-history-back")
    assert page.evaluate(SEEN)["messages"] == WAS
    page.close()


def test_rename_turns_the_title_into_a_text_box_and_enter_saves_it_in_the_same_place(browser):
    page = open_chat(browser)
    open_history(page, rows=3)
    page.click(rename_of(PAST[1]))
    # The title is a text box holding the title, with the caret in it and all of it selected.
    listed = page.evaluate(LISTED)
    assert [row["editing"] for row in listed] == [None, PAST[1]["title"], None]
    assert [row["title"] for row in listed] == [PAST[0]["title"], None, PAST[2]["title"]]
    assert page.evaluate("() => { const el = document.activeElement; return [el.className, el.selectionStart, el.selectionEnd, el.maxLength]; }") == ["as-history-edit", 0, len(PAST[1]["title"]), 120]
    box = page.evaluate(f"""() => {{ const b = document.querySelector({EDIT!r}).getBoundingClientRect(), row = document.querySelector('[data-history-item="{PAST[1]['id']}"]').getBoundingClientRect();
                                    return b.left >= row.left && b.right <= row.right && b.top >= row.top && b.bottom <= row.bottom && b.width > 200; }}""")
    assert box
    page.keyboard.type("  Search   speed ")   # in place of what was selected
    page.keyboard.press("Enter")
    page.wait_for_function("window.renamed.length === 1")
    # One call, with the new title, for this chat; the row shows the title that came back, where it was.
    assert calls(page) == [[["demo", PAST[1]["id"], "Search speed", ""]], [], [], []]
    listed = page.evaluate(LISTED)
    assert [row["id"] for row in listed] == [c["id"] for c in PAST]
    assert [row["title"] for row in listed] == [PAST[0]["title"], "Search speed", PAST[2]["title"]]
    assert [row["editing"] for row in listed] == [None, None, None]
    assert (listed[1]["rename"], listed[1]["delete"]) == ("Rename Search speed", "Delete Search speed")
    seen = page.evaluate(SEEN)
    assert [(row["date"], row["count"]) for row in seen["rows"]] == list(zip(DATES, COUNTS))
    assert seen["view"] and page.evaluate("window.asked.length") == 1 and page.evaluate("window.toasts") == []   # not read again
    # The keyboard is on the row's Rename button, and the row opens as before.
    assert page.evaluate("document.activeElement.getAttribute('aria-label')") == "Rename Search speed"
    page.click(row_of(PAST[1]))
    page.wait_for_function("document.querySelector('#as-history-view').hidden")
    assert page.evaluate("window.opened") == [["demo", PAST[1]["id"], ""]]
    page.close()


def test_leaving_the_text_box_saves_too_and_an_items_chat_renames_its_own(browser):
    page = open_chat(browser, item="7")
    open_history(page, rows=1)
    page.click(rename_of(ITEM_PAST[0]))
    page.fill(EDIT, "What changed in the fix")
    page.click("#as-history-view h3")
    page.wait_for_function("window.renamed.length === 1")
    assert calls(page) == [[["demo", ITEM_PAST[0]["id"], "What changed in the fix", "7"]], [], [], []]
    assert page.evaluate(LISTED) == [{"id": ITEM_PAST[0]["id"], "title": "What changed in the fix", "editing": None,
                                      "rename": "Rename What changed in the fix", "delete": "Delete What changed in the fix"}]
    page.close()


@pytest.mark.parametrize("typed, key", [("Something else", "Escape"), (None, "Enter"), ("", "Enter"), ("   ", "Enter"),
                                        (None, "blur"), ("", "blur"), (" Why is the search page slow?  ", "Enter")])
def test_escape_an_empty_title_and_an_unchanged_one_make_no_call(browser, typed, key):
    page = open_chat(browser)
    open_history(page, rows=3)
    page.click(rename_of(PAST[0]))
    if typed is not None:
        page.fill(EDIT, typed)
    if key == "blur":
        page.click("#as-history-view h3")
    else:
        page.keyboard.press(key)
    page.wait_for_function("document.querySelectorAll('#as-history-view [data-history-open]').length === 3")
    page.evaluate("() => new Promise((done) => setTimeout(done, 50))")   # time for a call, had one been made
    assert calls(page) == [[], [], [], []]
    listed = page.evaluate(LISTED)
    assert [row["title"] for row in listed] == [c["title"] for c in PAST] and listed[0]["rename"] == f"Rename {PAST[0]['title']}"
    # The Escape closed the text box only: the view is still open, and the app's own Escape did not run.
    seen = page.evaluate(SEEN)
    assert seen["view"] and not seen["convo"] and page.evaluate("window.escaped") == 0
    if key != "blur":
        assert page.evaluate("document.activeElement.getAttribute('aria-label')") == f"Rename {PAST[0]['title']}"
        page.keyboard.press("Escape")   # the next one is the view's
        assert not page.evaluate(SEEN)["view"] and page.evaluate("window.escaped") == 0
    page.close()


def test_a_refused_title_is_said_and_the_old_one_stays(browser):
    page = open_chat(browser)
    open_history(page, rows=3)
    page.evaluate("() => { window.refuse = 'Give the conversation a title.'; }")
    page.click(rename_of(PAST[2]))
    page.keyboard.type("Another title")
    page.keyboard.press("Enter")
    page.wait_for_function("window.toasts.length === 1")
    page.wait_for_function(f"document.querySelector('{row_of(PAST[2])} .as-history-title')?.textContent === {PAST[2]['title']!r}")
    assert page.evaluate("window.toasts") == ["Give the conversation a title."]
    assert page.evaluate("window.renamed") == [["demo", PAST[2]["id"], "Another title", ""]]
    listed = page.evaluate(LISTED)
    assert [row["title"] for row in listed] == [c["title"] for c in PAST] and listed[2]["rename"] == f"Rename {PAST[2]['title']}"
    assert page.evaluate(SEEN)["view"] and page.evaluate("window.asked.length") == 1
    # It can be renamed again, and that one is kept.
    page.evaluate("() => { window.refuse = ''; }")
    page.click(rename_of(PAST[2]))
    page.keyboard.type("A better title")
    page.keyboard.press("Enter")
    page.wait_for_function("window.renamed.length === 2")
    assert titles(page) == [PAST[0]["title"], PAST[1]["title"], "A better title"]
    page.close()


def test_delete_asks_first_removes_the_row_on_ok_and_makes_no_call_on_cancel(browser):
    page = open_chat(browser)
    open_history(page, rows=3)
    # Cancel: asked, by the conversation's name, and nothing else happens.
    page.evaluate("() => { window.answer = false; }")
    page.click(delete_of(PAST[1]))
    page.wait_for_function("window.confirms.length === 1")
    page.evaluate("() => new Promise((done) => setTimeout(done, 50))")   # time for a call, had one been made
    asked = page.evaluate("window.confirms[0]")
    assert asked == {"title": "Delete this conversation?", "ok": "Delete",
                     "body": f'"{PAST[1]["title"]}" and its screenshots are removed from this Mac and cannot be brought back.'}
    assert calls(page) == [[], [], [], []] and titles(page) == [c["title"] for c in PAST]

    # OK: one call for that conversation of this chat, and its row goes; the others stay as they were.
    page.evaluate("() => { window.answer = true; }")
    page.click(delete_of(PAST[1]))
    page.wait_for_function("document.querySelectorAll('#as-history-view [data-history-open]').length === 2")
    assert page.evaluate("window.confirms.length") == 2 and page.evaluate("window.confirms[1].body") == asked["body"]
    assert calls(page) == [[], [["demo", PAST[1]["id"], ""]], [], []]
    assert titles(page) == [PAST[0]["title"], PAST[2]["title"]]
    seen = page.evaluate(SEEN)
    assert seen["view"] and seen["error"] is None and page.evaluate("window.asked.length") == 1   # not read again
    assert not page.is_disabled(CLEAR)

    # When the last row goes the view says there are none, and there is nothing left to clear.
    page.click(delete_of(PAST[0]))
    page.wait_for_function("document.querySelectorAll('#as-history-view [data-history-open]').length === 1")
    page.click(delete_of(PAST[2]))
    page.wait_for_function("!document.querySelector('#as-history-view [data-history-item]')")
    seen = page.evaluate(SEEN)
    assert seen["text"] == EMPTY and seen["rows"] == [] and seen["view"] and page.is_disabled(CLEAR)
    assert [call[1] for call in page.evaluate("window.deleted")] == [PAST[1]["id"], PAST[0]["id"], PAST[2]["id"]]
    assert page.evaluate("window.toasts") == [] and page.evaluate("window.opened") == []
    page.close()


def test_a_delete_the_backend_refuses_is_said_and_the_list_is_read_again(browser):
    page = open_chat(browser)
    open_history(page, rows=3)
    page.evaluate("() => { window.refuse = 'That conversation is no longer in the history.'; window.past = () => PAST.slice(0, 2); }")
    page.click(delete_of(PAST[2]))
    page.wait_for_function("window.toasts.length === 1")
    page.wait_for_function("window.asked.length === 2 && document.querySelectorAll('#as-history-view [data-history-open]').length === 2")
    assert page.evaluate("window.toasts") == ["That conversation is no longer in the history."]
    assert titles(page) == [PAST[0]["title"], PAST[1]["title"]]
    page.close()


@pytest.mark.parametrize("item, past, body", [
    ("", PAST, "This deletes all 3 past conversations of this project and their screenshots from this Mac. The current conversation stays."),
    ("7", ITEM_PAST, "This deletes the 1 past conversation of this item and its screenshots from this Mac. The current conversation stays."),
    ("7", PAST[:2], "This deletes all 2 past conversations of this item and their screenshots from this Mac. The current conversation stays."),
    ("", PAST[2:], "This deletes the 1 past conversation of this project and its screenshots from this Mac. The current conversation stays."),
])
def test_clear_history_says_how_many_and_clears_this_chats_on_ok(browser, item, past, body):
    page = open_chat(browser, item=item)
    page.evaluate("(past) => { window.past = () => past; }", past)
    seen = open_history(page, rows=len(past))
    # In the view's header, after the arrow that leads back and the title.
    head = page.evaluate("() => [...document.querySelector('.as-history-head').children].map((el) => [el.tagName, el.id, el.className, el.textContent.trim()])")
    assert head == [["BUTTON", "as-history-back", "btn btn-icon as-history-back", ""], ["H3", "", "", "History"],
                    ["BUTTON", "as-history-clear", "btn btn-ghost btn-sm", "Clear history"]]
    assert not page.is_disabled(CLEAR)

    # Cancel changes nothing.
    page.evaluate("() => { window.answer = false; }")
    page.click(CLEAR)
    page.wait_for_function("window.confirms.length === 1")
    page.evaluate("() => new Promise((done) => setTimeout(done, 50))")   # time for a call, had one been made
    assert page.evaluate("window.confirms[0]") == {"title": "Clear history?", "body": body, "ok": "Clear history"}
    assert calls(page) == [[], [], [], []] and titles(page) == [c["title"] for c in past]
    assert page.evaluate(SEEN)["rows"] == seen["rows"] and not page.is_disabled(CLEAR)

    # OK: one call, for the chat that is open, and the view shows that there are none.
    page.evaluate("() => { window.answer = true; }")
    page.click(CLEAR)
    page.wait_for_function("!document.querySelector('#as-history-view [data-history-item]')")
    assert page.evaluate("window.confirms.length") == 2 and page.evaluate("window.confirms[1].body") == body
    assert calls(page) == [[], [], [["demo", item]], []]
    seen = page.evaluate(SEEN)
    assert seen["view"] and seen["text"] == EMPTY and seen["rows"] == [] and seen["error"] is None and seen["why"] is None
    assert page.is_disabled(CLEAR) and page.evaluate("window.toasts") == []
    # The conversation underneath is the one it was.
    page.click("#as-history-back")
    assert page.evaluate(SEEN)["messages"] == WAS
    page.close()


def test_the_count_is_what_is_left_after_a_row_was_deleted(browser):
    page = open_chat(browser)
    open_history(page, rows=3)
    page.click(delete_of(PAST[0]))
    page.wait_for_function("document.querySelectorAll('#as-history-view [data-history-open]').length === 2")
    page.evaluate("() => { window.answer = false; }")
    page.click(CLEAR)
    page.wait_for_function("window.confirms.length === 2")
    assert page.evaluate("window.confirms[1].body").startswith("This deletes all 2 past conversations of this project and their screenshots")
    page.close()


def test_clear_history_is_disabled_while_the_list_loads_when_it_is_empty_and_when_it_could_not_be_read(browser):
    page = open_chat(browser)
    page.evaluate("() => { window.hold = new Promise((done) => { window.release = done; }); window.past = () => []; }")
    open_history(page)
    assert page.is_disabled(CLEAR)                       # not known yet
    page.evaluate("window.release()")
    page.wait_for_function("!document.querySelector('#as-history-view .loading')")
    assert page.evaluate(SEEN)["text"] == EMPTY and page.is_disabled(CLEAR)
    # A click that gets past the disabled button asks nothing and clears nothing.
    page.evaluate("() => { const b = document.querySelector('#as-history-clear'); b.disabled = false; b.click(); }")
    page.evaluate("() => new Promise((done) => setTimeout(done, 50))")
    assert page.evaluate("[window.confirms, window.cleared]") == [[], []]
    page.click("#as-history-back")

    page.evaluate("() => { window.hold = null; window.past = () => { throw new Error('Unknown project <demo>.'); }; }")
    page.click("#as-history")
    page.wait_for_selector("#as-history-view .dr-note.bad")
    assert page.is_disabled(CLEAR)
    # With a list again it can be used.
    page.evaluate("() => { window.past = () => PAST; }")
    page.click("#as-history-back")
    open_history(page, rows=3)
    assert not page.is_disabled(CLEAR)
    page.close()


@pytest.mark.parametrize("item", ["", "7"])
def test_rename_delete_and_clear_work_while_the_assistant_is_answering(browser, item):
    page = open_chat(browser, item=item)
    page.evaluate("() => { window.past = () => PAST; }")
    answering(page)
    seen = open_history(page, rows=3)
    assert seen["why"] == BUSY and all(row["off"] for row in seen["rows"])   # opening is what is blocked
    assert page.evaluate("() => [...document.querySelectorAll('#as-history-view :is([data-history-rename], [data-history-delete], #as-history-clear)')].some((b) => b.disabled)") is False

    page.click(rename_of(PAST[0]))
    page.keyboard.type("Slow search")
    page.keyboard.press("Enter")
    page.wait_for_function("window.renamed.length === 1")
    assert titles(page) == ["Slow search", PAST[1]["title"], PAST[2]["title"]]
    # The row that was drawn again is as closed as the others.
    seen = page.evaluate(SEEN)
    assert seen["why"] == BUSY and all(row["off"] for row in seen["rows"])

    page.click(delete_of(PAST[1]))
    page.wait_for_function("document.querySelectorAll('#as-history-view [data-history-open]').length === 2")
    assert titles(page) == ["Slow search", PAST[2]["title"]]

    page.click(CLEAR)
    page.wait_for_function("!document.querySelector('#as-history-view [data-history-item]')")
    seen = page.evaluate(SEEN)
    assert seen["text"] == EMPTY and seen["why"] is None and page.is_disabled(CLEAR)
    assert calls(page) == [[["demo", PAST[0]["id"], "Slow search", item]], [["demo", PAST[1]["id"], item]], [["demo", item]], []]
    assert page.evaluate("window.confirms.map((c) => c.title)") == ["Delete this conversation?", "Clear history?"]
    assert page.evaluate("window.confirms[1].body").startswith(f"This deletes all 2 past conversations of this {'item' if item else 'project'} ")
    # The current conversation was not touched: still there, and still being answered.
    page.click("#as-history-back")
    assert page.evaluate(SEEN)["messages"] == WAS
    assert page.evaluate("() => document.querySelector('#as-send').textContent") == "Stop"
    assert page.evaluate("window.toasts") == []
    page.close()


# ---- searching the past conversations

SEARCH = "#as-history-search"
NO_MATCH = "No past conversation matches “{}”."
PAUSE = 350   # ms: longer than the box waits after a keystroke, so a search that was going to be made has been


def shown(page, conversations, found=True):
    """Wait until the view's rows are these conversations, in this order: with `found` as the results of a
    search, each with its excerpt, and without as the plain list. Returns what the panel shows then."""
    page.wait_for_function("""([ids, found]) => {
      const rows = [...document.querySelectorAll("#as-history-view [data-history-open]")];
      return rows.length === ids.length && rows.every((row, n) => row.dataset.historyOpen === ids[n] && !!row.querySelector(".as-history-excerpt") === found);
    }""", arg=[[c["id"] for c in conversations], found])
    return page.evaluate(SEEN)


def burst(page, text):
    """Type `text` into the search box a character at a time with no pause in between, as fast typing is.
    Returns how many searches had been made when the last character was in."""
    return page.evaluate("""(text) => {
      const box = document.querySelector("#as-history-search"), was = box.value;
      for (let n = 1; n <= text.length; n++) { box.value = was + text.slice(0, n); box.dispatchEvent(new Event("input", { bubbles: true })); }
      return window.searched.length;
    }""", text)


@pytest.mark.parametrize("item", ["", "7"])
def test_the_view_opens_with_the_caret_in_an_empty_search_box_above_the_list(browser, item):
    page = open_chat(browser, item=item)
    open_history(page, rows=1 if item else 3)
    box = page.evaluate("""() => {
      const el = document.querySelector("#as-history-search"), b = el.getBoundingClientRect();
      const head = document.querySelector(".as-history-head").getBoundingClientRect(), list = document.querySelector(".as-history-rows").getBoundingClientRect();
      return { tag: el.tagName, type: el.type, placeholder: el.placeholder, label: el.getAttribute("aria-label"), value: el.value,
               focused: document.activeElement === el, under: b.top >= head.bottom - 0.5, over: b.bottom <= list.top + 0.5,
               left: b.left - list.left, right: b.right - list.right, height: b.height };
    }""")
    assert box["tag"] == "INPUT" and box["type"] == "search" and box["value"] == ""
    assert box["placeholder"] == box["label"] == "Search past conversations"
    assert page.get_by_role("searchbox", name="Search past conversations", exact=True).count() == 1
    assert box["focused"]
    # Between the header and the rows, as wide as the rows are.
    assert box["under"] and box["over"] and abs(box["left"]) < 1 and abs(box["right"]) < 1 and box["height"] >= 28, box
    assert page.evaluate("window.searched") == []   # nothing is searched for until something is typed
    page.close()


def test_typing_searches_once_per_pause_and_each_result_shows_its_title_date_and_excerpt(browser):
    page = open_chat(browser)
    open_history(page, rows=3)
    # Five keystrokes and then a pause: nothing is asked while they come, and one question after.
    assert burst(page, "Index") == 0
    seen = shown(page, PAST[:2])
    page.wait_for_timeout(PAUSE)
    assert page.evaluate("window.searched") == [["demo", "Index", ""]]
    assert [row["title"] for row in seen["rows"]] == [c["title"] for c in PAST[:2]]
    assert [row["date"] for row in seen["rows"]] == DATES[:2]
    assert [row["excerpt"] for row in seen["rows"]] == [SAID[c["id"]] for c in PAST[:2]]
    assert all(row["tag"] == "BUTTON" and row["focusable"] for row in seen["rows"])
    assert seen["view"] and not seen["spinner"] and seen["error"] is None
    # An excerpt is text, whatever is in it.
    assert page.evaluate("() => [window.pwned ?? null, document.querySelectorAll('#as-history-view :is(b, img)').length]") == [None, 0]

    # Typing on, with the keyboard, asks again for all of it; the list itself is not read again.
    assert page.evaluate("document.activeElement.id") == "as-history-search"
    assert burst(page, " cach") == 1
    page.keyboard.type("ed")
    seen = shown(page, PAST[:1])
    page.wait_for_timeout(PAUSE)
    assert page.evaluate("window.searched")[1:] == [["demo", "Index cached", ""]]
    assert [(row["title"], row["date"], row["excerpt"]) for row in seen["rows"]] == [(PAST[0]["title"], DATES[0], SAID[PAST[0]["id"]])]
    assert page.evaluate("window.asked.length") == 1 and page.input_value(SEARCH) == "Index cached"
    page.close()


@pytest.mark.parametrize("item, width", [("", 900), ("7", 300)])
def test_a_result_has_its_excerpt_under_its_title_inside_the_row(browser, item, width):
    page = open_chat(browser, item=item, width=width)
    page.evaluate("() => { window.past = () => PAST; }")
    open_history(page, rows=3)
    page.fill(SEARCH, "index")
    shown(page, PAST[:2])
    boxes = page.evaluate("""() => [...document.querySelectorAll("#as-history-view [data-history-item]")].map((item) => {
      const box = (s) => { const b = item.querySelector(s).getBoundingClientRect(); return { left: b.left, right: b.right, top: b.top, bottom: b.bottom }; };
      return { row: box("[data-history-open]"), title: box(".as-history-title"), date: box(".as-history-date"), excerpt: box(".as-history-excerpt"), tools: box(".as-history-tools") };
    })""")
    for box in boxes:
        row, title, date, excerpt = box["row"], box["title"], box["date"], box["excerpt"]
        assert excerpt["top"] >= title["bottom"] - 0.5 and excerpt["top"] >= date["bottom"] - 0.5, boxes
        assert abs(excerpt["left"] - title["left"]) < 1 and excerpt["right"] <= row["right"] + 0.5 <= box["tools"]["left"] + 1, boxes
        assert row["top"] <= title["top"] and excerpt["bottom"] <= row["bottom"] + 0.5 and excerpt["bottom"] - excerpt["top"] <= 40, boxes
        assert 0 <= row["left"] and box["tools"]["right"] <= width, boxes
    assert page.evaluate("document.querySelector('#host').scrollWidth") <= width
    # The excerpt is quieter than the title, in the panel's own colours.
    title, excerpt = page.evaluate("""() => [".as-history-title", ".as-history-excerpt"].map((s) => {
      const style = getComputedStyle(document.querySelector(`#as-history-view ${s}`));
      return [Number(style.fontWeight), parseFloat(style.fontSize), style.color];
    })""")
    assert title[0] > excerpt[0] and title[1] >= excerpt[1] and title[2] != excerpt[2], (title, excerpt)
    page.close()


def test_an_earlier_answer_that_arrives_late_does_not_replace_a_later_one(browser):
    page = open_chat(browser)
    open_history(page, rows=3)
    page.evaluate("() => { window.slow.index = new Promise((done) => { window.release = done; }); }")
    page.fill(SEARCH, "index")
    page.wait_for_function("window.searched.length === 1")
    assert len(page.evaluate(SEEN)["rows"]) == 3            # the rows stay until an answer is there: no spinner while typing
    page.fill(SEARCH, "routes")
    seen = shown(page, PAST[2:])
    assert [row["excerpt"] for row in seen["rows"]] == [SAID[PAST[2]["id"]]]
    # The answer to "index" comes now, after the one to "routes": what is shown is still what is in the box.
    page.evaluate("() => new Promise((done) => { window.release(); setTimeout(done, 50); })")
    seen = page.evaluate(SEEN)
    assert [row["id"] for row in seen["rows"]] == [PAST[2]["id"]] and page.input_value(SEARCH) == "routes"
    assert page.evaluate("window.searched") == [["demo", "index", ""], ["demo", "routes", ""]]
    page.close()


def test_an_answer_to_less_than_the_box_says_now_is_not_shown_while_the_rest_waits_for_its_pause(browser):
    page = open_chat(browser)
    open_history(page, rows=3)
    page.evaluate("() => { window.slow.zebra = new Promise((done) => { window.release = done; }); }")
    page.fill(SEARCH, "zebra")
    page.wait_for_function("window.searched.length === 1")
    # More is typed, and the answer to what was there before comes at once: it is not what the box says.
    assert page.evaluate("""() => new Promise((done) => {
      const box = document.querySelector("#as-history-search");
      box.value = "zebra crossing"; box.dispatchEvent(new Event("input", { bubbles: true }));
      window.release();
      setTimeout(() => done([window.searched.length, document.querySelectorAll("#as-history-view [data-history-open]").length,
                             !!document.querySelector("#as-history-view .as-history-empty")]), 50);
    })""") == [1, 3, False]
    page.wait_for_function("document.querySelector('#as-history-view .as-history-empty')")
    assert page.evaluate(SEEN)["text"] == NO_MATCH.format("zebra crossing")
    assert page.evaluate("window.searched") == [["demo", "zebra", ""], ["demo", "zebra crossing", ""]]
    page.close()


def test_an_answer_that_arrives_after_the_box_was_emptied_or_the_view_closed_is_dropped(browser):
    page = open_chat(browser)
    open_history(page, rows=3)
    page.evaluate("() => { window.slow.index = new Promise((done) => { window.release = done; }); }")
    page.fill(SEARCH, "index")
    page.wait_for_function("window.searched.length === 1")
    page.fill(SEARCH, "")
    page.wait_for_function("window.asked.length === 2")
    page.evaluate("() => new Promise((done) => { window.release(); setTimeout(done, 50); })")
    seen = shown(page, PAST, found=False)
    assert [row["count"] for row in seen["rows"]] == COUNTS

    # Asked, and the view closed before the answer: the next opening shows the list, with an empty box.
    page.evaluate("() => { window.slow.index = new Promise((done) => { window.release = done; }); }")
    page.fill(SEARCH, "index")
    page.wait_for_function("window.searched.length === 2")
    page.click("#as-history-back")
    open_history(page, rows=3)
    page.evaluate("() => new Promise((done) => { window.release(); setTimeout(done, 50); })")
    shown(page, PAST, found=False)
    assert page.input_value(SEARCH) == "" and page.evaluate("window.searched.length") == 2
    page.close()


def test_what_was_typed_and_not_yet_searched_for_is_forgotten_when_the_view_closes(browser):
    page = open_chat(browser)
    open_history(page, rows=3)
    page.fill(SEARCH, "index")
    page.keyboard.press("Escape")            # before the pause is over
    assert not page.evaluate(SEEN)["view"]
    page.wait_for_timeout(PAUSE)
    assert page.evaluate("window.searched") == []
    seen = open_history(page, rows=3)
    assert page.input_value(SEARCH) == "" and all(row["excerpt"] is None for row in seen["rows"])
    assert page.evaluate("document.activeElement.id") == "as-history-search"
    page.close()


def test_clearing_the_box_shows_the_whole_list_again(browser):
    page = open_chat(browser)
    open_history(page, rows=3)
    page.fill(SEARCH, "cached")
    shown(page, PAST[:1])
    page.fill(SEARCH, "")
    seen = shown(page, PAST, found=False)
    assert [row["title"] for row in seen["rows"]] == [c["title"] for c in PAST]
    assert [row["date"] for row in seen["rows"]] == DATES and [row["count"] for row in seen["rows"]] == COUNTS
    assert not seen["spinner"] and seen["error"] is None
    assert page.evaluate("[window.searched.length, window.asked]") == [1, [["demo", ""], ["demo", ""]]]   # read as the list is
    # Only spaces is an empty box as well: nothing is searched for, and the list stays.
    page.fill(SEARCH, "   ")
    page.wait_for_timeout(PAUSE)
    assert page.evaluate("[window.searched.length, window.asked.length]") == [1, 2]
    assert len(page.evaluate(SEEN)["rows"]) == 3
    # The query is what was typed without the spaces around it, and a space after it is no new question.
    page.fill(SEARCH, " cached")
    shown(page, PAST[:1])
    page.fill(SEARCH, " cached ")
    page.wait_for_timeout(PAUSE)
    assert page.evaluate("window.searched") == [["demo", "cached", ""], ["demo", "cached", ""]]
    page.close()


def test_a_query_that_nothing_matches_says_so_with_the_query(browser):
    page = open_chat(browser)
    open_history(page, rows=3)
    query = "zebra <i onmouseover=window.pwned=3>crossing</i>"
    page.fill(SEARCH, query)
    page.wait_for_function("document.querySelector('#as-history-view .as-history-empty')")
    seen = page.evaluate(SEEN)
    assert seen["text"] == NO_MATCH.format(query) and seen["rows"] == [] and seen["error"] is None and not seen["spinner"]
    assert page.evaluate("document.querySelectorAll('#as-history-view i').length") == 0   # the query is text
    assert not page.is_disabled(CLEAR)   # the history is not empty: only nothing of it is shown
    # Another query brings rows back.
    page.fill(SEARCH, "routes")
    shown(page, PAST[2:])
    assert page.evaluate("window.searched") == [["demo", query, ""], ["demo", "routes", ""]]
    page.close()


def test_a_search_that_fails_shows_its_error_and_the_next_one_is_shown(browser):
    page = open_chat(browser)
    open_history(page, rows=3)
    page.evaluate("() => { window.broken = 'index'; }")
    page.fill(SEARCH, "index")
    page.wait_for_selector("#as-history-view .dr-note.bad")
    seen = page.evaluate(SEEN)
    assert seen["error"] == "Couldn't search for <index>." and seen["rows"] == [] and seen["view"]
    assert not page.is_disabled(CLEAR)
    page.fill(SEARCH, "routes")
    seen = shown(page, PAST[2:])
    assert seen["error"] is None
    page.close()


def test_what_is_typed_before_the_list_arrived_is_searched_for_once_it_has(browser):
    page = open_chat(browser)
    page.evaluate("() => { window.hold = new Promise((done) => { window.release = done; }); }")
    open_history(page)
    page.keyboard.type("cached")             # the caret is in the box while the list loads
    page.wait_for_timeout(PAUSE)
    assert page.evaluate(SEEN)["spinner"] and page.is_disabled(CLEAR)
    page.evaluate("() => { const release = window.release; window.hold = null; release(); }")
    seen = shown(page, PAST[:1])
    assert page.evaluate("window.searched") == [["demo", "cached", ""]]
    # How many there are in all was read too: that is what Clear history asks about.
    page.evaluate("() => { window.answer = false; }")
    page.click(CLEAR)
    page.wait_for_function("window.confirms.length === 1")
    assert page.evaluate("window.confirms[0].body").startswith("This deletes all 3 past conversations of this project ")
    page.close()


def test_a_click_on_a_result_reopens_that_conversation(browser):
    page = open_chat(browser)
    open_history(page, rows=3)
    page.fill(SEARCH, "index")
    shown(page, PAST[:2])
    page.click(row_of(PAST[1]))
    page.wait_for_function("document.querySelector('#as-history-view').hidden")
    assert page.evaluate("window.opened") == [["demo", PAST[1]["id"], ""]]
    seen = page.evaluate(SEEN)
    assert not seen["view"] and seen["convo"] and seen["form"] and seen["messages"] == NOW_SHOWN
    assert page.evaluate("document.activeElement.id") == "as-input" and page.evaluate("window.toasts") == []
    # The next time the view is opened it is the whole list, with nothing in the box.
    seen = open_history(page, rows=3)
    assert page.input_value(SEARCH) == "" and all(row["excerpt"] is None for row in seen["rows"])
    page.close()


def test_results_cannot_be_opened_while_the_assistant_is_answering(browser):
    page = open_chat(browser)
    answering(page)
    open_history(page, rows=3)
    page.fill(SEARCH, "index")
    seen = shown(page, PAST[:2])
    assert seen["why"] == BUSY and all(row["off"] for row in seen["rows"])
    page.click(row_of(PAST[0]), force=True)
    assert page.evaluate("window.opened") == [] and page.evaluate(SEEN)["view"]
    page.close()


def test_a_result_is_renamed_where_it_is_and_keeps_its_excerpt(browser):
    page = open_chat(browser)
    open_history(page, rows=3)
    page.fill(SEARCH, "index")
    shown(page, PAST[:2])
    page.click(rename_of(PAST[0]))
    assert page.evaluate(LISTED)[0]["editing"] == PAST[0]["title"]
    assert page.evaluate(f"document.querySelector('[data-history-item=\"{PAST[0]['id']}\"] .as-history-excerpt').textContent") == SAID[PAST[0]["id"]]
    page.keyboard.type("Slow search")
    page.keyboard.press("Enter")
    page.wait_for_function("window.renamed.length === 1")
    page.wait_for_timeout(50)
    assert calls(page) == [[["demo", PAST[0]["id"], "Slow search", ""]], [], [], []]
    # The same two results in the same order: the first under its new title, each with the excerpt it had.
    seen = page.evaluate(SEEN)
    assert [(row["id"], row["title"], row["excerpt"]) for row in seen["rows"]] == [
        (PAST[0]["id"], "Slow search", SAID[PAST[0]["id"]]), (PAST[1]["id"], PAST[1]["title"], SAID[PAST[1]["id"]])]
    listed = page.evaluate(LISTED)
    assert listed[0]["rename"] == "Rename Slow search" and listed[0]["delete"] == "Delete Slow search"
    assert page.input_value(SEARCH) == "index" and page.evaluate("window.toasts") == []

    # A title the backend refuses goes back to the one it had, in the results as in the list.
    page.evaluate("() => { window.refuse = 'Give the conversation a title.'; }")
    page.click(rename_of(PAST[1]))
    page.keyboard.type("Another title")
    page.keyboard.press("Enter")
    page.wait_for_function("window.toasts.length === 1")
    page.wait_for_timeout(50)
    assert [(row["title"], row["excerpt"]) for row in page.evaluate(SEEN)["rows"]] == [("Slow search", SAID[PAST[0]["id"]]), (PAST[1]["title"], SAID[PAST[1]["id"]])]
    page.close()


def test_a_result_is_deleted_and_the_other_results_stay(browser):
    page = open_chat(browser)
    open_history(page, rows=3)
    page.fill(SEARCH, "index")
    shown(page, PAST[:2])
    page.click(delete_of(PAST[0]))
    seen = shown(page, PAST[1:2])
    assert page.evaluate("window.confirms") == [{"title": "Delete this conversation?", "ok": "Delete",
                                                 "body": f'"{PAST[0]["title"]}" and its screenshots are removed from this Mac and cannot be brought back.'}]
    assert calls(page) == [[], [["demo", PAST[0]["id"], ""]], [], []]
    assert seen["rows"][0]["excerpt"] == SAID[PAST[1]["id"]] and page.input_value(SEARCH) == "index"

    # The last result: nothing matches any more, but the history is not empty, and Clear history says what is left of it.
    page.click(delete_of(PAST[1]))
    page.wait_for_function("!document.querySelector('#as-history-view [data-history-item]')")
    seen = page.evaluate(SEEN)
    assert seen["text"] == NO_MATCH.format("index") and seen["view"] and not page.is_disabled(CLEAR)
    page.evaluate("() => { window.answer = false; }")
    page.click(CLEAR)
    page.wait_for_function("window.confirms.length === 3")
    assert page.evaluate("window.confirms[2].body").startswith("This deletes the 1 past conversation of this project and its screenshots ")
    # With the box emptied, the one that is left is listed.
    page.evaluate("() => { window.past = () => PAST.slice(2); }")
    page.fill(SEARCH, "")
    shown(page, PAST[2:], found=False)
    assert page.evaluate("window.toasts") == []
    page.close()


def test_a_delete_the_backend_refuses_searches_again(browser):
    page = open_chat(browser)
    open_history(page, rows=3)
    page.fill(SEARCH, "index")
    shown(page, PAST[:2])
    page.evaluate("() => { window.refuse = 'That conversation is no longer in the history.'; window.past = () => PAST.slice(1); }")
    page.click(delete_of(PAST[0]))
    page.wait_for_function("window.toasts.length === 1")
    seen = shown(page, PAST[1:2])   # what the history has for the query now
    assert page.evaluate("window.searched") == [["demo", "index", ""], ["demo", "index", ""]] and page.input_value(SEARCH) == "index"
    page.evaluate("() => { window.answer = false; }")
    page.click(CLEAR)
    page.wait_for_function("window.confirms.length === 2")
    assert page.evaluate("window.confirms[1].body").startswith("This deletes all 2 past conversations of this project ")
    page.close()


@pytest.mark.parametrize("query, found", [("cached", PAST[:1]), ("index", PAST[:2]), ("nothing has this", [])])
def test_clear_history_counts_and_deletes_the_whole_history_while_a_search_is_shown(browser, query, found):
    page = open_chat(browser)
    open_history(page, rows=3)
    page.fill(SEARCH, query)
    if found:
        before = shown(page, found)
    else:
        page.wait_for_function("document.querySelector('#as-history-view .as-history-empty')")
        before = page.evaluate(SEEN)
    assert not page.is_disabled(CLEAR)
    body = "This deletes all 3 past conversations of this project and their screenshots from this Mac. The current conversation stays."

    # Cancel: asked about all three, whatever is shown, and nothing changes.
    page.evaluate("() => { window.answer = false; }")
    page.click(CLEAR)
    page.wait_for_function("window.confirms.length === 1")
    page.wait_for_timeout(50)
    assert page.evaluate("window.confirms[0]") == {"title": "Clear history?", "body": body, "ok": "Clear history"}
    assert calls(page) == [[], [], [], []] and page.evaluate(SEEN)["rows"] == before["rows"]

    # OK: the one call that clears this chat's history, and no call that deletes only what was found.
    page.evaluate("() => { window.answer = true; }")
    page.click(CLEAR)
    page.wait_for_function("window.cleared.length === 1")
    page.wait_for_function("(empty) => document.querySelector('#as-history-list').innerText.trim() === empty", arg=EMPTY)
    assert page.evaluate("window.confirms[1].body") == body
    assert calls(page) == [[], [], [["demo", ""]], []]
    assert page.evaluate(SEEN)["rows"] == [] and page.is_disabled(CLEAR) and page.evaluate("window.toasts") == []
    page.close()


def test_an_items_chat_searches_that_items_conversations_only(browser):
    page = open_chat(browser, item="7")
    open_history(page, rows=1)
    page.fill(SEARCH, "signing")
    seen = shown(page, ITEM_PAST)
    assert page.evaluate("window.searched") == [["demo", "signing", "7"]]
    assert [(row["title"], row["date"], row["excerpt"]) for row in seen["rows"]] == [("What did the agent change?", "Jun 3, 12:30 PM", SAID["d" * 32])]
    # What only the project's conversations have is not found here.
    page.fill(SEARCH, "cached")
    page.wait_for_function("document.querySelector('#as-history-view .as-history-empty')")
    assert page.evaluate(SEEN)["text"] == NO_MATCH.format("cached")
    assert page.evaluate("window.searched") == [["demo", "signing", "7"], ["demo", "cached", "7"]] and page.evaluate("window.asked") == [["demo", "7"]]
    # A result of it opens, is renamed and is deleted as that item's.
    page.fill(SEARCH, "agent")
    shown(page, ITEM_PAST)
    page.click(rename_of(ITEM_PAST[0]))
    page.keyboard.type("The redirect")
    page.keyboard.press("Enter")
    page.wait_for_function("window.renamed.length === 1")
    page.click(row_of(ITEM_PAST[0]))
    page.wait_for_function("document.querySelector('#as-history-view').hidden")
    open_history(page, rows=1)
    page.fill(SEARCH, "agent")
    shown(page, ITEM_PAST)
    page.click(delete_of(ITEM_PAST[0]))
    page.wait_for_function("window.deleted.length === 1")
    assert calls(page) == [[["demo", "d" * 32, "The redirect", "7"]], [["demo", "d" * 32, "7"]], [], [["demo", "d" * 32, "7"]]]
    page.close()


# ---- a search from the project's chat also finds the conversations of its work items

ALL_ITEMS = "() => { window.others = () => [...OTHERS, ...ITEM_PAST]; }"   # three items have past conversations
FOUND = [OTHERS[0], PAST[0], PAST[1], OTHERS[1]]   # what "index" finds from the project's chat, newest first
OF = ["Item #12", None, None, "Item PROJ-4"]       # whose each is: an item's id as the board writes it
GONE = "Item #7 is no longer on the board, so its chat can't be opened. The conversation stays in the history."


def search_items(page, query, found):
    """In the project's chat with those items' conversations there: open the History view and search for `query`."""
    page.evaluate(ALL_ITEMS)
    open_history(page, rows=3)
    page.fill(SEARCH, query)
    return shown(page, found)


@pytest.mark.parametrize("width", [900, 300])
def test_an_items_conversation_found_from_the_projects_chat_says_which_item_it_is_of(browser, width):
    page = open_chat(browser, width=width)
    page.evaluate(ALL_ITEMS)
    seen = open_history(page, rows=3)
    # The list is the project's own conversations, and none of them says whose it is.
    assert [row["id"] for row in seen["rows"]] == [c["id"] for c in PAST] and all(row["of"] is None for row in seen["rows"])
    page.fill(SEARCH, "index")
    seen = shown(page, FOUND)
    assert page.evaluate("window.searched") == [["demo", "index", ""]]
    assert [row["of"] for row in seen["rows"]] == OF
    assert [(row["title"], row["excerpt"]) for row in seen["rows"]] == [(c["title"], SAID[c["id"]]) for c in FOUND]
    assert all(row["tag"] == "BUTTON" and row["focusable"] for row in seen["rows"])

    # The label is a small chip in the row: after the title and before the date where there is room, and inside the panel.
    boxes = page.evaluate("""() => [...document.querySelectorAll("#as-history-view [data-history-open]")].filter((row) => row.querySelector(".as-history-of")).map((row) => {
      const box = (el) => { const b = el.getBoundingClientRect(); return { left: b.left, right: b.right, top: b.top, bottom: b.bottom }; };
      const of = row.querySelector(".as-history-of"), style = getComputedStyle(of);
      return { row: box(row), of: box(of), title: box(row.querySelector(".as-history-title")), date: box(row.querySelector(".as-history-date")),
               excerpt: box(row.querySelector(".as-history-excerpt")), size: parseFloat(style.fontSize), titleSize: parseFloat(getComputedStyle(row.querySelector(".as-history-title")).fontSize),
               chip: style.backgroundColor !== getComputedStyle(row).backgroundColor && parseFloat(style.borderRadius) > 0 };
    })""")
    assert len(boxes) == 2
    for box in boxes:
        row, of = box["row"], box["of"]
        assert row["left"] <= of["left"] and of["right"] <= row["right"] + 0.5 and row["top"] <= of["top"] and of["bottom"] <= box["excerpt"]["top"] + 0.5, boxes
        assert box["chip"] and box["size"] < box["titleSize"], boxes
        if width == 900:   # on the title's line, between it and the date
            assert box["title"]["right"] <= of["left"] + 0.5 and of["right"] <= box["date"]["left"] + 0.5 and of["top"] < box["title"]["bottom"], boxes
    assert page.evaluate("document.querySelector('#host').scrollWidth") <= width

    # With the box emptied it is the project's list again.
    page.fill(SEARCH, "")
    seen = shown(page, PAST, found=False)
    assert all(row["of"] is None for row in seen["rows"])
    page.close()


def test_an_items_chat_finds_its_own_only_and_does_not_label_them(browser):
    page = open_chat(browser, item="7")
    page.evaluate(ALL_ITEMS)
    seen = open_history(page, rows=1)
    assert [row["of"] for row in seen["rows"]] == [None]
    page.fill(SEARCH, "signing")
    seen = shown(page, ITEM_PAST)
    assert [row["of"] for row in seen["rows"]] == [None]
    page.fill(SEARCH, "index")   # what other items' conversations have, and the project's
    page.wait_for_function("document.querySelector('#as-history-view .as-history-empty')")
    assert page.evaluate("window.searched") == [["demo", "signing", "7"], ["demo", "index", "7"]]
    page.close()


def test_renaming_and_deleting_an_items_result_change_that_items_history_and_clear_history_leaves_it(browser):
    page = open_chat(browser)
    search_items(page, "index", FOUND)
    twelve, proj4 = OTHERS

    # Rename: the call names the item the conversation is of, and the row keeps its place and its label.
    page.click(rename_of(twelve))
    assert page.evaluate(LISTED)[0]["editing"] == twelve["title"]
    assert page.text_content(f'#as-history-view [data-history-item="{twelve["id"]}"] .as-history-of') == "Item #12"
    page.keyboard.type("The redirect and the index")
    page.keyboard.press("Enter")
    page.wait_for_function("window.renamed.length === 1")
    page.wait_for_timeout(50)
    assert calls(page) == [[["demo", twelve["id"], "The redirect and the index", "12"]], [], [], []]
    seen = page.evaluate(SEEN)
    assert [(row["id"], row["of"]) for row in seen["rows"]] == [(c["id"], of) for c, of in zip(FOUND, OF)]
    assert [row["title"] for row in seen["rows"]] == ["The redirect and the index"] + [c["title"] for c in FOUND[1:]]

    # Delete: the same, and the row goes.
    page.click(delete_of(proj4))
    shown(page, FOUND[:3])
    assert page.evaluate("window.confirms[0].body") == f'"{proj4["title"]}" and its screenshots are removed from this Mac and cannot be brought back.'
    assert page.evaluate("window.deleted") == [["demo", proj4["id"], "PROJ-4"]]

    # Clear history is about the project's own conversations: an item's result was never counted, deleted or not.
    page.evaluate("() => { window.answer = false; }")
    page.click(CLEAR)
    page.wait_for_function("window.confirms.length === 2")
    assert page.evaluate("window.confirms[1].body").startswith("This deletes all 3 past conversations of this project ")
    page.evaluate("() => { window.answer = true; }")
    page.click(delete_of(PAST[1]))     # one of the project's own is one fewer
    shown(page, FOUND[:2])
    assert page.evaluate("window.deleted")[1:] == [["demo", PAST[1]["id"], ""]]
    page.click(CLEAR)
    page.wait_for_function("window.cleared.length === 1")
    seen = shown(page, FOUND[:1])      # the item's result stays: its history was not cleared
    assert page.evaluate("window.confirms[3].body").startswith("This deletes all 2 past conversations of this project ")
    assert page.evaluate("window.cleared") == [["demo", ""]] and page.is_disabled(CLEAR)
    assert (seen["rows"][0]["id"], seen["rows"][0]["of"]) == (twelve["id"], "Item #12")
    assert page.evaluate("[window.opened, window.toasts, window.told]") == [[], [], []]
    page.close()


def test_a_click_on_an_items_result_reopens_it_in_that_items_chat_and_opens_the_items_panel(browser):
    page = open_chat(browser)
    seen = search_items(page, "signing", ITEM_PAST)
    assert [row["of"] for row in seen["rows"]] == ["Item #7"]
    page.evaluate("() => { window.holdOpen = new Promise((done) => { window.release = done; }); }")
    page.click(row_of(ITEM_PAST[0]))
    page.wait_for_function("window.opened.length === 1")
    # One click opens once: the rows are off until the answer is there.
    assert all(row["off"] for row in page.evaluate(SEEN)["rows"])
    page.click(row_of(ITEM_PAST[0]), force=True)
    page.evaluate("window.release()")
    page.wait_for_function("window.panels.length === 1")
    page.wait_for_timeout(50)
    # The item is looked up, the conversation is reopened as that item's, and then the item's panel is asked for.
    assert page.evaluate("window.steps") == ["item", "open", "panel"]
    assert page.evaluate("[window.items, window.opened, window.panels]") == [[["demo", "7"]], [["demo", ITEM_PAST[0]["id"], "7"]], [["demo", "7"]]]
    # The project's chat is as it was: what the call returned is the item's conversation, and is not shown here.
    assert page.evaluate("[window.pictures, window.toasts, window.told, window.sent]") == [[], [], [], []]
    page.click("#as-history-back")
    seen = page.evaluate(SEEN)
    assert seen["convo"] and seen["form"] and seen["messages"] == WAS
    page.close()


def test_an_items_chat_that_is_busy_refuses_and_the_result_stays_where_it_is(browser):
    page = open_chat(browser)
    search_items(page, "signing", ITEM_PAST)
    page.evaluate("(why) => { window.refuse = why; }", BUSY)
    page.click(row_of(ITEM_PAST[0]))
    page.wait_for_function("window.toasts.length === 1")
    seen = shown(page, ITEM_PAST)   # read again, and it is still there
    assert page.evaluate("[window.toasts, window.opened, window.panels]") == [[BUSY], [["demo", ITEM_PAST[0]["id"], "7"]], []]
    assert seen["view"] and seen["rows"][0]["of"] == "Item #7" and not seen["rows"][0]["off"] and page.input_value(SEARCH) == "signing"
    page.click("#as-history-back")
    assert page.evaluate(SEEN)["messages"] == WAS
    page.close()


def test_an_items_result_whose_item_has_left_the_factory_says_so_and_stays_in_the_history(browser):
    page = open_chat(browser)
    search_items(page, "signing", ITEM_PAST)
    page.evaluate("() => { window.missing = true; }")
    page.click(row_of(ITEM_PAST[0]))
    page.wait_for_function("window.told.length === 1")
    page.wait_for_timeout(50)
    assert page.evaluate("window.told") == [GONE]
    # Nothing was opened, here or there, and nothing was taken out of the history.
    assert page.evaluate("[window.items, window.opened, window.panels, window.deleted, window.toasts]") == [[["demo", "7"]], [], [], [], []]
    seen = page.evaluate(SEEN)
    assert seen["view"] and [(row["id"], row["of"], row["off"]) for row in seen["rows"]] == [(ITEM_PAST[0]["id"], "Item #7", False)]
    assert page.evaluate("window.searched.length") == 1 and page.input_value(SEARCH) == "signing"

    # One of the project's own opens here as before, and no item is looked up for it.
    page.fill(SEARCH, "keystroke")
    shown(page, PAST[:1])
    page.click(row_of(PAST[0]))
    page.wait_for_function("document.querySelector('#as-history-view').hidden")
    assert page.evaluate("[window.items.length, window.opened, window.panels]") == [1, [["demo", PAST[0]["id"], ""]], []]
    assert page.evaluate(SEEN)["messages"] == NOW_SHOWN
    page.close()


# ---- the current conversation: the first row, marked "Current", which only goes back to it

WITH_CURRENT = "() => { window.past = (project, item) => [{ ...CURRENT, item_id: item }, ...(item ? ITEM_PAST : PAST)]; }"
# The rows as they are laid out: the box of each row and of its title, its chip and its date and count, and which of
# the buttons beside a row it has.
LAID_OUT = """() => [...document.querySelectorAll("#as-history-view [data-history-item]")].map((item) => {
  const box = (s) => { const b = item.querySelector(s)?.getBoundingClientRect(); return b ? { left: b.left, right: b.right, top: b.top, bottom: b.bottom } : null; };
  return { id: item.dataset.historyItem, item: (({ left, right, top, bottom }) => ({ left, right, top, bottom }))(item.getBoundingClientRect()),
           row: box("[data-history-open]"), title: box(".as-history-title"), chip: box(".as-history-current"), meta: box(".as-history-meta"),
           rename: !!item.querySelector("[data-history-rename]"), delete: !!item.querySelector("[data-history-delete]"),
           buttons: item.querySelectorAll("button").length };
})"""


def contrast(text, over, under):
    """How far a chip's text stands out from the chip (WCAG's contrast ratio): `over` is the chip's colour, which lets
    some of the row `under` it through."""
    def channels(colour):
        return [float(n) for n in colour[colour.index("(") + 1:colour.index(")")].replace("/", " ").replace(",", " ").split()]

    def luminance(rgb):
        r, g, b = ((c / 255 / 12.92) if c / 255 <= 0.04045 else ((c / 255 + 0.055) / 1.055) ** 2.4 for c in rgb[:3])
        return 0.2126 * r + 0.7152 * g + 0.0722 * b
    text, over, under = channels(text), channels(over), channels(under)
    alpha = over[3] if len(over) > 3 else 1
    behind = [alpha * o + (1 - alpha) * u for o, u in zip(over[:3], under[:3])]
    lighter, darker = sorted([luminance(text), luminance(behind)], reverse=True)
    return (lighter + 0.05) / (darker + 0.05)


@pytest.mark.parametrize("item, scheme", [("", "light"), ("", "dark"), ("7", "light")])
def test_the_conversation_the_person_is_in_is_the_first_row_with_a_green_current_chip(browser, item, scheme):
    past = ITEM_PAST if item else PAST
    page = open_chat(browser, item=item, scheme=scheme)
    page.evaluate(WITH_CURRENT)
    seen = open_history(page, rows=len(past) + 1)
    assert page.evaluate("window.asked") == [["demo", item]]
    # As returned: the current one first, with its title, when it was last active and how many messages.
    assert [row["id"] for row in seen["rows"]] == [CURRENT["id"]] + [c["id"] for c in past]
    first = seen["rows"][0]
    assert (first["title"], first["date"], first["count"]) == ("how does a piece drop?", "Jun 3, 3:21 PM", "2 messages")
    assert first["tag"] == "BUTTON" and first["focusable"] and not first["off"] and first["excerpt"] is None
    # It alone says "Current", and says what that means; it is not a work item's result.
    assert [row["current"] for row in seen["rows"]] == ["Current"] + [None] * len(past) and first["of"] is None
    chip = page.evaluate("""() => { const el = document.querySelector("#as-history-view .as-history-current"), row = el.closest("[data-history-open]");
      return { classes: [...el.classList], title: el.title, color: getComputedStyle(el).color, background: getComputedStyle(el).backgroundColor,
               row: getComputedStyle(row).backgroundColor, clipped: el.scrollWidth > el.clientWidth }; }""")
    assert chip["classes"] == ["f-chip", "ok", "as-history-current"] and chip["title"] == "The conversation you are in"
    # Green on a green tint, in either scheme, and readable there.
    red, green, blue = [int(n) for n in chip["color"][4:-1].split(",")]
    assert green > red and green > blue and chip["color"] == ("rgb(31, 138, 76)" if scheme == "light" else "rgb(76, 195, 138)"), chip
    assert contrast(chip["color"], chip["background"], chip["row"]) >= 3.5 and not chip["clipped"], chip

    # Between the title and the date, on their line; the date and count end where the other rows' do.
    rows = page.evaluate(LAID_OUT)
    current, others = rows[0], rows[1:]
    assert current["title"]["right"] <= current["chip"]["left"] and current["chip"]["right"] <= current["meta"]["left"], current
    assert current["row"]["top"] <= current["chip"]["top"] and current["chip"]["bottom"] <= current["row"]["bottom"], current
    assert abs((current["chip"]["top"] + current["chip"]["bottom"]) - (current["meta"]["top"] + current["meta"]["bottom"])) < 6, current
    assert all(abs(current["meta"]["right"] - other["meta"]["right"]) < 1 for other in others), rows
    assert all(abs(current["title"]["left"] - other["title"]["left"]) < 1 for other in others), rows
    assert current["item"]["bottom"] <= others[0]["item"]["top"] + 0.5 and abs(current["row"]["right"] - current["item"]["right"]) < 1, rows
    # It has no Rename and no Delete: the row is its only button. The past ones have both.
    assert (current["rename"], current["delete"], current["buttons"]) == (False, False, 1)
    assert all(other["rename"] and other["delete"] and other["buttons"] == 3 for other in others)
    assert page.evaluate("() => [window.pwned ?? null, window.toasts]") == [None, []]

    # Clear history counts the past ones only.
    page.evaluate("() => { window.answer = false; }")
    page.click(CLEAR)
    page.wait_for_function("window.confirms.length === 1")
    said = "the 1 past conversation of this item and its" if item else "all 3 past conversations of this project and their"
    assert page.evaluate("window.confirms[0].body") == f"This deletes {said} screenshots from this Mac. The current conversation stays."
    page.close()


def test_a_narrow_panel_keeps_the_current_row_inside_it_and_cuts_its_title_short(browser):
    page = open_chat(browser, item="7", width=300)
    page.evaluate("""() => { window.past = () => [{ ...CURRENT, item_id: "7", title: "how does a piece drop when the row under it is full and the one under that is not?" }, ...PAST]; }""")
    open_history(page, rows=4)
    rows = page.evaluate(LAID_OUT)
    for row in rows:
        for part in ("item", "row", "title", "meta"):
            assert 0 <= row[part]["left"] < row[part]["right"] <= 300, (part, row)
        assert row["row"]["left"] <= row["title"]["left"] and row["title"]["right"] <= row["row"]["right"], row
    current = rows[0]
    assert current["row"]["left"] <= current["chip"]["left"] < current["chip"]["right"] <= current["row"]["right"], current
    assert current["row"]["top"] <= current["chip"]["top"] and current["chip"]["bottom"] <= current["row"]["bottom"], current
    # The title is on one line, cut short with an ellipsis, and the chip is whole.
    title, chip = page.evaluate("""() => { const t = document.querySelector("[data-history-current] .as-history-title"), c = document.querySelector(".as-history-current");
      return [{ cut: t.scrollWidth > t.clientWidth, overflow: getComputedStyle(t).textOverflow, height: t.getBoundingClientRect().height },
              { cut: c.scrollWidth > c.clientWidth, text: c.textContent }]; }""")
    assert title["cut"] and title["overflow"] == "ellipsis" and title["height"] < 24, title
    assert chip == {"cut": False, "text": "Current"}
    assert page.evaluate("document.querySelector('#host').scrollWidth") <= 300
    page.close()


@pytest.mark.parametrize("how", ["click", "keyboard"])
def test_the_current_row_goes_back_to_the_conversation_where_it_was_and_asks_the_backend_for_nothing(browser, how):
    page = open_chat(browser)
    # A conversation longer than the panel, scrolled to somewhere in the middle of it, and a question half typed.
    page.evaluate("""() => { INFO.events = [...INFO.events, ...Array.from({ length: 40 }, (_, n) => ({ id: `x${n}`, type: "text", v: n + 3, at: 1748964061 + n, text: `Line ${n}.` }))]; INFO.v = 42;
                             window.past = () => [{ ...CURRENT, messages: 42 }, ...PAST];
                             window.Assistant.show("demo", document.querySelector("#host")); }""")
    page.wait_for_function("document.querySelectorAll('#as-convo .msg-agent').length === 41")
    said = page.evaluate(SEEN)["messages"]
    assert page.evaluate("() => { const c = document.querySelector('#as-convo'); c.scrollTop = 120; return c.scrollHeight - c.clientHeight; }") > 400
    page.fill("#as-input", "a half-written question")
    seen = open_history(page, rows=4)
    assert seen["rows"][0]["current"] == "Current" and seen["rows"][0]["count"] == "42 messages"

    if how == "click":
        page.click(row_of(CURRENT))
    else:
        page.focus(row_of(CURRENT))
        page.keyboard.press("Enter")
    page.wait_for_function("document.querySelector('#as-history-view').hidden")
    page.wait_for_timeout(50)   # time for a call, had one been made
    # The view is closed on the conversation as it was: every message, where it was scrolled to, and what was typed.
    seen = page.evaluate(SEEN)
    assert not seen["view"] and seen["convo"] and seen["form"] and seen["input"] and seen["expanded"] == "false"
    assert seen["messages"] == said and seen["rows"] == []
    assert page.evaluate("document.querySelector('#as-convo').scrollTop") == 120
    assert page.input_value("#as-input") == "a half-written question" and page.evaluate("document.activeElement.id") == "as-input"
    # Nothing was reopened, archived or read again, and nothing was said about it.
    assert calls(page) == [[], [], [], []] and page.evaluate("[window.asked.length, window.sent, window.toasts, window.confirms]") == [1, [], [], []]
    # The next time the view is opened it is there again.
    assert open_history(page, rows=4)["rows"][0]["current"] == "Current"
    page.close()


def test_the_current_row_stays_usable_while_the_assistant_is_answering_and_the_others_do_not(browser):
    page = open_chat(browser)
    page.evaluate(WITH_CURRENT)
    answering(page)
    seen = open_history(page, rows=4)
    # The line is about the past ones, which are off; the current one is not, and is not described by it.
    assert seen["why"] == BUSY
    assert [(row["off"], row["focusable"]) for row in seen["rows"]] == [(False, True)] + [(True, False)] * 3
    assert page.evaluate("() => [...document.querySelectorAll('[data-history-open]')].map((row) => [row.getAttribute('aria-disabled'), row.getAttribute('aria-describedby')])") \
        == [["false", None]] + [["true", "as-history-note"]] * 3
    page.click(row_of(PAST[0]), force=True)
    page.click(row_of(CURRENT))
    page.wait_for_function("document.querySelector('#as-history-view').hidden")
    seen = page.evaluate(SEEN)
    assert seen["convo"] and seen["messages"] == WAS and page.evaluate("document.querySelector('#as-send').textContent") == "Stop"
    assert calls(page) == [[], [], [], []] and page.evaluate("window.toasts") == []

    # With no past conversation there is no row the line would be about.
    page.evaluate("() => { window.past = () => [CURRENT]; }")
    seen = open_history(page, rows=1)
    assert seen["why"] is None and not seen["rows"][0]["off"] and seen["rows"][0]["current"] == "Current"
    page.close()


def test_the_current_row_stays_on_when_the_assistant_starts_answering_under_an_open_view(browser):
    page = open_chat(browser)
    page.evaluate(WITH_CURRENT)
    seen = open_history(page, rows=4)
    assert seen["why"] is None and not any(row["off"] for row in seen["rows"])
    # The backend refuses to open a past one, as it does when it knows more than the page; the poll after it finds out why.
    page.evaluate("() => { window.refuse = 'The assistant is still answering. Stop it or wait, then open the other conversation.'; INFO.running = true; }")
    page.click(row_of(PAST[2]))
    page.wait_for_function("!document.querySelector('#as-history-note').hidden")
    page.wait_for_function("document.querySelectorAll('#as-history-view [data-history-open]').length === 4")
    seen = page.evaluate(SEEN)
    assert seen["why"] == BUSY and [row["off"] for row in seen["rows"]] == [False, True, True, True]
    # Once it has finished, every row is usable again.
    page.evaluate("() => { INFO.running = false; }")
    page.wait_for_function("document.querySelector('#as-history-note').hidden")
    assert not any(row["off"] for row in page.evaluate(SEEN)["rows"])
    page.close()


def test_while_a_past_conversation_is_being_opened_the_current_row_is_off_with_the_others(browser):
    page = open_chat(browser)
    page.evaluate(WITH_CURRENT)
    open_history(page, rows=4)
    page.evaluate("() => { window.holdOpen = new Promise((done) => { window.release = done; }); }")
    page.click(row_of(PAST[0]))
    # The conversation is on its way out: its row does not go back to it, even for a click that gets past the disabled button.
    seen = page.evaluate(SEEN)
    assert seen["view"] and all(row["off"] for row in seen["rows"]) and seen["why"] is None
    page.click(row_of(CURRENT), force=True)
    page.evaluate("(s) => { const row = document.querySelector(s); row.disabled = false; row.click(); }", row_of(CURRENT))
    assert page.evaluate(SEEN)["view"] and page.evaluate("window.opened.length") == 1
    page.evaluate("window.release()")
    page.wait_for_function("document.querySelector('#as-history-view').hidden")
    assert page.evaluate("window.opened") == [["demo", PAST[0]["id"], ""]] and page.evaluate(SEEN)["messages"] == NOW_SHOWN

    # The one that was opened is the current one the next time, and the one that was current is a past one.
    page.evaluate("""() => { window.past = () => [{ ...PAST[0], current: true }, { id: CURRENT.id, title: CURRENT.title, created_at: CURRENT.created_at,
                                                                                    active_at: CURRENT.active_at, messages: 2, item_id: "" }, ...PAST.slice(1)]; }""")
    seen = open_history(page, rows=4)
    assert [(row["id"], row["current"]) for row in seen["rows"]] == [(PAST[0]["id"], "Current"), (CURRENT["id"], None), (PAST[1]["id"], None), (PAST[2]["id"], None)]
    rows = page.evaluate(LAID_OUT)
    assert [(row["rename"], row["delete"]) for row in rows] == [(False, False)] + [(True, True)] * 3
    page.close()


def test_a_search_finds_the_current_conversation_by_what_was_said_in_it_and_hides_it_when_it_does_not_match(browser):
    page = open_chat(browser)
    page.evaluate(WITH_CURRENT)
    open_history(page, rows=4)
    # A word said only in it: the one result, with its excerpt and its chip.
    page.fill(SEARCH, "tick")
    seen = shown(page, [CURRENT])
    assert seen["rows"][0]["current"] == "Current" and seen["rows"][0]["excerpt"] == SAID[CURRENT["id"]]
    assert (seen["rows"][0]["title"], seen["rows"][0]["date"], seen["rows"][0]["count"]) == ("how does a piece drop?", "Jun 3, 3:21 PM", "2 messages")
    # The excerpt is under the title, the chip and the date, inside the row.
    row, chip, excerpt = page.evaluate("""() => ["[data-history-open]", ".as-history-current", ".as-history-excerpt"].map((s) => {
      const b = document.querySelector(`#as-history-view ${s}`).getBoundingClientRect(); return { left: b.left, right: b.right, top: b.top, bottom: b.bottom }; })""")
    assert chip["bottom"] <= excerpt["top"] + 0.5 and row["left"] <= excerpt["left"] and excerpt["right"] <= row["right"] and excerpt["bottom"] <= row["bottom"]
    # A word that is also in past ones: it is first among them, and the only one marked. It still has no buttons beside it.
    page.fill(SEARCH, "index")
    seen = shown(page, [CURRENT, PAST[0], PAST[1]])
    assert [row["current"] for row in seen["rows"]] == ["Current", None, None]
    assert [(row["rename"], row["delete"]) for row in page.evaluate(LAID_OUT)] == [(False, False), (True, True), (True, True)]
    # A word that is not in it: it is not shown.
    page.fill(SEARCH, "cached")
    seen = shown(page, PAST[:1])
    assert seen["rows"][0]["current"] is None
    page.fill(SEARCH, "zebra")
    page.wait_for_function("document.querySelector('#as-history-view .as-history-empty')")
    assert page.evaluate(SEEN)["text"] == NO_MATCH.format("zebra") and not page.is_disabled(CLEAR)
    # The box emptied: the whole list, with it first.
    page.fill(SEARCH, "")
    seen = shown(page, [CURRENT] + PAST, found=False)
    assert [row["current"] for row in seen["rows"]] == ["Current", None, None, None]

    # A result that is the current conversation goes back to it like its row in the list, with no call.
    page.fill(SEARCH, "tick")
    shown(page, [CURRENT])
    page.click(row_of(CURRENT))
    page.wait_for_function("document.querySelector('#as-history-view').hidden")
    assert page.evaluate(SEEN)["messages"] == WAS and calls(page) == [[], [], [], []]
    assert page.evaluate("window.searched.map((call) => call[1])") == ["tick", "index", "cached", "zebra", "tick"]
    page.close()


@pytest.mark.parametrize("item", ["", "7"])
def test_clear_history_deletes_the_past_ones_and_leaves_the_current_row(browser, item):
    page = open_chat(browser, item=item)
    page.evaluate("() => { window.past = (project, item) => [{ ...CURRENT, item_id: item }, { ...PAST[0], item_id: item }]; }")
    open_history(page, rows=2)
    assert not page.is_disabled(CLEAR)
    page.click(CLEAR)
    page.wait_for_function("document.querySelectorAll('#as-history-view [data-history-open]').length === 1")
    # Asked about the one past conversation, and one call for this chat.
    assert page.evaluate("window.confirms") == [{"title": "Clear history?", "ok": "Clear history",
        "body": f"This deletes the 1 past conversation of this {'item' if item else 'project'} and its screenshots from this Mac. The current conversation stays."}]
    assert calls(page) == [[], [], [["demo", item]], []]
    # The current row is what is left, so the view does not say that there is nothing, and there is nothing more to clear.
    seen = page.evaluate(SEEN)
    assert [(row["id"], row["current"]) for row in seen["rows"]] == [(CURRENT["id"], "Current")] and EMPTY not in seen["text"]
    assert seen["view"] and seen["error"] is None and page.is_disabled(CLEAR) and page.evaluate("window.toasts") == []
    # A click that gets past the disabled button asks nothing and clears nothing.
    page.evaluate("() => { const b = document.querySelector('#as-history-clear'); b.disabled = false; b.click(); }")
    page.wait_for_timeout(50)
    assert page.evaluate("[window.confirms.length, window.cleared.length]") == [1, 1]
    # The row still goes back to the conversation.
    page.click(row_of(CURRENT))
    page.wait_for_function("document.querySelector('#as-history-view').hidden")
    assert page.evaluate(SEEN)["messages"] == WAS
    page.close()


def test_with_the_current_conversation_alone_there_is_one_row_and_nothing_to_clear(browser):
    page = open_chat(browser)
    page.evaluate("() => { window.past = () => [CURRENT]; }")
    seen = open_history(page, rows=1)
    assert seen["rows"][0]["current"] == "Current" and EMPTY not in seen["text"] and page.is_disabled(CLEAR)
    radius = page.evaluate("getComputedStyle(document.querySelector('[data-history-current]')).borderRadius")
    assert radius == "12px"   # the only row, and nothing beside it: it reaches all four corners of the list
    # Deleting the last past one leaves the same: the count goes to none, and the current row stays.
    page.click("#as-history-back")
    page.evaluate("() => { window.past = () => [CURRENT, PAST[1]]; }")
    open_history(page, rows=2)
    assert not page.is_disabled(CLEAR)
    page.click(delete_of(PAST[1]))
    page.wait_for_function("document.querySelectorAll('#as-history-view [data-history-open]').length === 1")
    seen = page.evaluate(SEEN)
    assert [(row["id"], row["current"]) for row in seen["rows"]] == [(CURRENT["id"], "Current")] and page.is_disabled(CLEAR)
    assert calls(page) == [[], [["demo", PAST[1]["id"], ""]], [], []]

    # A brand-new chat, in which nothing was said, has no current row: with no past one either, the view says so.
    page.click("#as-history-back")
    page.evaluate("() => { window.past = () => []; }")
    seen = open_history(page, rows=0)
    assert seen["rows"] == [] and seen["text"] == EMPTY and page.is_disabled(CLEAR)
    page.close()


# "New chat" as the Python side does it: the conversation of INFO is put away, so it is in the history as a past
# one. `window.resets` is the arguments of every assistant_reset call; it fails with `window.refuse` when that is set.
RESETS = """() => { window.resets = [];
  backend.assistant_reset = async (project, item) => {
    window.resets.push([project, item]);
    if (window.refuse) throw new Error(window.refuse);
    const { current, ...was } = CURRENT;
    window.past = (project, item) => [{ ...was, item_id: item }, ...(item ? ITEM_PAST : PAST)];
  }; }"""
# The chat as a new one is: nothing said in it, and the words that say what to ask.
NEW_CHAT = "() => [document.querySelectorAll('#as-convo .msg-user, #as-convo .msg-agent').length, !!document.querySelector('#as-convo .as-empty')]"


@pytest.mark.parametrize("item", ["", "7"])
def test_new_chat_from_the_view_closes_it_and_shows_the_new_chat(browser, item):
    past = ITEM_PAST if item else PAST
    page = open_chat(browser, item=item)
    page.evaluate(WITH_CURRENT)
    page.evaluate(RESETS)
    page.fill("#as-input", "a half-written question")
    open_history(page, rows=len(past) + 1)
    page.click("#as-reset")
    page.wait_for_function("document.querySelector('#as-history-view').hidden")
    assert page.evaluate("window.resets") == [["demo", item]] and page.evaluate("window.confirms.length") == 1
    # The chat window, on the new conversation: nothing said in it, and the composer ready with what was typed.
    seen = page.evaluate(SEEN)
    assert not seen["view"] and seen["convo"] and seen["form"] and seen["input"] and seen["expanded"] == "false"
    assert seen["rows"] == [] and page.evaluate(NEW_CHAT) == [0, True]
    assert not page.evaluate("document.querySelector('#as-history').classList.contains('on')")
    assert page.input_value("#as-input") == "a half-written question" and page.evaluate("document.activeElement.id") == "as-input"
    # The list was not read again for a view that is closed, and nothing was reopened or said about it.
    assert page.evaluate("[window.asked.length, window.opened, window.toasts]") == [1, [], []]

    # The conversation that was put away is in the history the next time it is opened: a past one like the others.
    seen = open_history(page, rows=len(past) + 1)
    assert seen["view"] and [row["id"] for row in seen["rows"]] == [CURRENT["id"]] + [c["id"] for c in past]
    assert [row["current"] for row in seen["rows"]] == [None] * (len(past) + 1) and not any(row["off"] for row in seen["rows"])
    rows = page.evaluate(LAID_OUT)
    assert all(row["rename"] and row["delete"] and row["buttons"] == 3 for row in rows)
    assert [row["rename"] for row in page.evaluate(LISTED)][0] == "Rename how does a piece drop?"
    # It is opened like any past one now: with the call that makes it current again.
    page.click(row_of(CURRENT))
    page.wait_for_function("document.querySelector('#as-history-view').hidden")
    assert page.evaluate("window.opened") == [["demo", CURRENT["id"], item]]
    page.close()


def test_new_chat_from_the_view_of_a_chat_in_which_nothing_was_said_shows_that_chat_and_asks_nothing(browser):
    page = open_chat(browser)
    page.evaluate(RESETS)
    page.click("#as-reset")   # with the view closed, as before: the conversation is put away
    page.wait_for_function("document.querySelector('#as-convo .as-empty')")
    assert page.evaluate("[window.resets.length, window.confirms.length]") == [1, 1]
    # With the view closed and nothing said, the button still does nothing.
    page.evaluate("() => document.activeElement.blur()")
    page.click("#as-reset")
    assert page.evaluate("[window.resets.length, window.confirms.length, document.activeElement.id]") == [1, 1, "as-reset"]

    # From the view, the chat is the new one already: the view closes on it, and nothing is put away or asked.
    open_history(page, rows=4)
    page.click("#as-reset")
    seen = page.evaluate(SEEN)
    assert not seen["view"] and seen["convo"] and seen["form"] and seen["input"] and seen["expanded"] == "false"
    assert page.evaluate(NEW_CHAT) == [0, True] and page.evaluate("document.activeElement.id") == "as-input"
    assert page.evaluate("[window.resets.length, window.confirms.length, window.asked.length]") == [1, 1, 1]
    page.close()


@pytest.mark.parametrize("why", ["cancelled", "refused"])
def test_a_new_chat_that_is_cancelled_or_refused_leaves_the_view_open_on_the_same_conversation(browser, why):
    page = open_chat(browser)
    page.evaluate(WITH_CURRENT)
    page.evaluate(RESETS)
    open_history(page, rows=4)
    if why == "cancelled":
        page.evaluate("() => { window.answer = false; }")
    else:
        page.evaluate("() => { window.refuse = 'The conversation could not be saved.'; }")
    page.click("#as-reset")
    page.wait_for_function("(n) => window.resets.length + window.toasts.length === n", arg=0 if why == "cancelled" else 2)
    assert page.evaluate("window.confirms.length") == 1
    assert page.evaluate("[window.resets.length, window.toasts]") == ([0, []] if why == "cancelled" else [1, ["The conversation could not be saved."]])
    # The list is as it was, with the conversation still the current one, and it is there under the view.
    seen = page.evaluate(SEEN)
    assert seen["view"] and not seen["convo"] and not seen["form"] and seen["expanded"] == "true"
    assert [(row["id"], row["current"]) for row in seen["rows"]] == [(CURRENT["id"], "Current")] + [(c["id"], None) for c in PAST]
    assert page.evaluate("window.asked.length") == 1
    page.click("#as-history-back")
    assert page.evaluate(SEEN)["messages"] == WAS
    page.close()


# ---- the whole app: the real index.html, app.js, factory.js and assistant.js, with the Python side stubbed

# One project with two items. Item 2's chat has a conversation of its own and one in its history, which a search
# from the project's chat finds; reopening it makes it item 2's current one. `window.calls` is what was asked for.
APP_BRIDGE = """
const item = (id, status) => ({ item_id: id, title: `Item ${id}`, status, kind: "task", blocked_by: [], plan_issues: [], priority: 3, attempts: 0,
                                created_at: 1700000000, updated_at: 1700000000, events: [], deps: [], deps_detail: [], plan_detail: [], plan: [], artifacts: [] });
const items = [item("1", "READY"), item("2", "IN_REVIEW")];
const project = { id: "demo", repo_url: "https://github.com/acme/demo", tracker_type: "github", trigger_label: "agent", max_agents: 2,
                  busy: 0, paused: false, has_backlog: false, counts: { READY: 1, IN_REVIEW: 1, FAILED: 0 } };
const said = (id, text) => ({ id, type: "user", v: 1, at: 1700000000, text });
const current = { "": [said("p1", "the project's own conversation")], "2": [said("i1", "what item 2 was about before")] };
const past = [{ id: "d".repeat(32), title: "What did the agent change?", created_at: 1700000000, active_at: 1700000600, messages: 2, item_id: "2" }];
const chat = (id) => ({ workspace: "~/work/demo", checked_out: false, events: current[id || ""] || [], v: 1, running: false, assistant_model_id: "", default_model_id: "a-model" });
window.calls = [];
const backend = {
  get_settings: async () => ({ arn: "arn:aws:bedrock-agentcore:us-east-1:1:runtime/demo", region: "us-east-1", ui: {} }),
  list_sessions: async () => [], recent_repos: async () => [],
  check_connection: async () => ({ account: "1", runtime: { status: "READY" } }),
  factory_overview: async () => ({ connected: true, paused: false, projects: [project], working: [], needs: [] }),
  factory_board: async () => ({ items, hidden_done: 0 }),
  factory_backlog: async () => ({ supported: false, issues: [] }),
  factory_item: async (pid, id) => { window.calls.push(["factory_item", pid, id]); return items.find((i) => i.item_id === id); },
  assistant_open: async (pid, id) => { window.calls.push(["assistant_open", pid, id || ""]); return chat(id); },
  assistant_poll: async (pid, v) => ({ events: [], v, running: false }),
  assistant_models: async () => ({ models: [{ id: "a-model", name: "A model" }] }),
  assistant_history: async () => ({ conversations: [] }),
  assistant_history_search: async (pid, query, id) => ({ conversations: id ? [] : past.map((c) => ({ ...c, excerpt: "It moved the redirect." })) }),
  assistant_history_open: async (pid, id, of) => {
    window.calls.push(["assistant_history_open", pid, id, of]);
    current[of] = [said("r1", past.pop().title)];
    return chat(of);
  },
};
window.pywebview = { api: new Proxy(backend, { get: (target, name) => target[name] || (async () => ({})) }) };
"""
# The item panel and the chats on screen.
APP_SEEN = """() => {
  const drawer = document.querySelector("#f-drawer"), said = (root) => [...document.querySelectorAll(`${root} #as-convo .msg-user`)].map((m) => m.textContent.trim());
  return {
    tab: document.querySelector('#f-tabs > [role="tab"][aria-selected="true"]')?.dataset.ftab,
    panel: !drawer.hidden, heading: drawer.querySelector("h3")?.textContent.trim() ?? null,
    panelTab: drawer.querySelector('[data-drawer-tab][aria-selected="true"]')?.dataset.drawerTab ?? null,
    picked: [...document.querySelectorAll(".f-card.active")].map((card) => card.dataset.item),
    chats: document.querySelectorAll("#as-convo").length, inPanel: said("#f-drawer"), inTab: said("#f-body"),
  };
}"""


def test_in_the_app_an_items_result_opens_that_items_panel_on_its_chat_tab(browser):
    page = browser.new_page(viewport={"width": 1500, "height": 700})
    errors = []
    page.on("pageerror", lambda e: errors.append(str(e)))
    page.add_init_script(APP_BRIDGE)
    page.goto((UI / "index.html").as_uri())
    page.wait_for_selector('.board .f-card[data-item="2"]')
    page.click('#f-tabs > [role="tab"][data-ftab="assistant"]')
    page.wait_for_selector("#f-body #as-convo .msg-user")
    page.click("#as-history")
    page.fill(SEARCH, "agent")
    page.wait_for_selector("#as-history-view [data-history-open] .as-history-excerpt")
    assert page.text_content("#as-history-view [data-history-open] .as-history-of") == "Item #2"
    page.evaluate("() => { window.calls = []; }")

    # The conversation becomes item 2's current one, and item 2's panel shows it on the Chat tab, on the board.
    page.click("#as-history-view [data-history-open]")
    page.wait_for_selector("#f-drawer #dr-main #as-convo .msg-user")
    assert page.evaluate("window.calls") == [["factory_item", "demo", "2"], ["assistant_history_open", "demo", "d" * 32, "2"],
                                             ["factory_item", "demo", "2"], ["assistant_open", "demo", "2"]]
    assert page.evaluate(APP_SEEN) == {"tab": "board", "panel": True, "heading": "Item 2", "panelTab": "chat", "picked": ["2"],
                                       "chats": 1, "inPanel": ["What did the agent change?"], "inTab": []}

    # The project's chat is as it was left: its own conversation, with nothing of the item's in it.
    page.click('#f-tabs > [role="tab"][data-ftab="assistant"]')
    page.wait_for_selector("#f-body #as-convo .msg-user")
    seen = page.evaluate(APP_SEEN)
    assert (seen["tab"], seen["panel"], seen["chats"], seen["inTab"]) == ("assistant", False, 1, ["the project's own conversation"])

    # The function on its own, from the board: that item's panel, on its Chat tab.
    page.click('#f-tabs > [role="tab"][data-ftab="board"]')
    page.wait_for_selector('.board .f-card[data-item="1"]')
    page.evaluate("() => window.Factory.openItemChat('demo', '1')")
    page.wait_for_selector("#f-drawer #dr-main #as-input")
    seen = page.evaluate(APP_SEEN)
    assert (seen["tab"], seen["panel"], seen["heading"], seen["panelTab"], seen["picked"], seen["chats"]) == ("board", True, "Item 1", "chat", ["1"], 1)
    assert errors == []
    page.close()


# ---- the way back is the arrow that a column's "See all" list has

# An arrow as it is drawn, and where it is: `under` is what the header it is in has below it.
ARROW = """([arrow, under]) => {
  const el = document.querySelector(arrow), c = getComputedStyle(el), b = el.getBoundingClientRect();
  const icon = el.querySelector("svg"), i = icon.getBoundingClientRect();
  const title = el.nextElementSibling, t = title.getBoundingClientRect(), below = document.querySelector(under).getBoundingClientRect();
  return {
    name: [el.title, el.getAttribute("aria-label")],
    look: { tag: el.tagName, text: el.textContent, icon: icon.outerHTML, iconSize: [i.width, i.height], width: b.width, height: b.height,
            radius: c.borderRadius, margin: [c.marginLeft, c.marginRight], padding: c.padding, color: c.color, background: c.backgroundColor,
            border: ["Top", "Right", "Bottom", "Left"].map((side) => c[`border${side}Color`]), shadow: c.boxShadow, cursor: c.cursor },
    // First in its header with the title after it, level with the title, and its arrow on the left edge of what is below.
    place: { first: el === el.parentElement.firstElementChild, title: title.tagName, gap: t.left - b.right,
             level: (b.top + b.bottom) / 2 - (t.top + t.bottom) / 2, edge: i.left - below.left, above: b.bottom <= below.top },
  };
}"""
NOTHING = "rgba(0, 0, 0, 0)"


def arrow_seen(page, arrow, under):
    """The arrow as it is with the pointer elsewhere, and then with the pointer on it."""
    page.mouse.move(2, 2)
    rest = page.evaluate(ARROW, [arrow, under])
    page.hover(arrow)
    return rest, page.evaluate(ARROW, [arrow, under])


@pytest.mark.parametrize("scheme", ["light", "dark"])
def test_in_the_app_the_way_back_is_the_arrow_of_a_columns_see_all_list(browser, scheme):
    page = browser.new_page(viewport={"width": 1500, "height": 700}, color_scheme=scheme)
    errors = []
    page.on("pageerror", lambda e: errors.append(str(e)))
    page.add_init_script(APP_BRIDGE)
    page.goto((UI / "index.html").as_uri())
    page.add_style_tag(content="* { animation: none !important; transition: none !important; }")
    page.wait_for_selector('.board .f-card[data-item="1"]')

    # A column's "See all" list: the arrow before its title, as it has been, and it still leads back to the board.
    page.click(".c-queued > .col-more")
    page.wait_for_selector(".f-all-rows .f-all-row")
    board, board_hovered = arrow_seen(page, ".f-all-back", ".f-all-rows")
    assert board["name"] == ["Back to board"] * 2
    assert (board["look"]["tag"], board["look"]["text"], board["look"]["iconSize"]) == ("BUTTON", "", [16, 16]), board
    assert (board["look"]["width"], board["look"]["height"], board["look"]["radius"]) == (28, 28, "8px"), board
    assert board["look"]["margin"] == ["-6px", "-4px"] and board["look"]["cursor"] == "pointer", board
    assert board["look"]["background"] == NOTHING and board["look"]["border"] == [NOTHING] * 4 and board["look"]["shadow"] == "none", board
    assert board_hovered["look"]["background"] != NOTHING and board_hovered["look"]["color"] != board["look"]["color"], board_hovered
    assert board["place"]["first"] and board["place"]["title"] == "H3" and board["place"]["above"], board
    assert board["place"]["gap"] == 8 and abs(board["place"]["level"]) <= 0.5 and abs(board["place"]["edge"]) <= 0.5, board
    page.click(".f-all-back")
    page.wait_for_selector('.board .f-card[data-item="1"]')
    assert page.locator(".f-all-head").count() == 0

    # The chat's History view: the same arrow in the same place, drawn the same with the pointer on it and off it.
    page.click('#f-tabs > [role="tab"][data-ftab="assistant"]')
    page.wait_for_selector("#f-body #as-convo .msg-user")
    page.fill("#as-input", "a half-written question")
    page.click("#as-history")
    page.wait_for_function("document.querySelector('#as-history-view').getClientRects().length > 0")
    chat, chat_hovered = arrow_seen(page, "#as-history-back", "#as-history-search")
    assert chat["name"] == ["Back to chat"] * 2
    assert chat["look"] == board["look"] and chat_hovered["look"] == board_hovered["look"], (chat, board)
    assert chat["place"] == {**board["place"], "level": chat["place"]["level"], "edge": chat["place"]["edge"]}, (chat, board)
    assert abs(chat["place"]["level"]) <= 0.5 and abs(chat["place"]["edge"]) <= 0.5, chat
    # It is the only way back that the view has: no button there has words about it.
    assert page.locator("#as-history-view button", has_text="Back").count() == 0

    # A click on it leaves the view for the conversation, with what was typed still in the box and the caret in it.
    page.click("#as-history-back")
    page.wait_for_function("document.querySelector('#as-history-view').hidden")
    assert page.is_visible("#f-body #as-convo") and page.is_visible("#as-form")
    assert page.text_content("#f-body #as-convo .msg-user") == "the project's own conversation"
    assert page.input_value("#as-input") == "a half-written question" and page.evaluate("document.activeElement.id") == "as-input"
    assert page.get_attribute("#as-history", "aria-expanded") == "false"
    assert errors == []
    page.close()
