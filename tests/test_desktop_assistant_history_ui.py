"""The chat's History view: the real styles.css and assistant.js in a headless Chromium with the app's bridge
stubbed, as a project's chat and as a work item's. Skipped where Playwright has no browser to run."""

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
EMPTY = "No past conversations yet. New chat saves the current one here."

# What assistant.js takes from app.js (window.CA) and from the Python side (api()). `window.asked` is every
# assistant_history call's arguments; `window.past` is what the next one answers with, or the error it fails with.
BRIDGE = """
window.asked = []; window.polls = 0; window.escaped = 0;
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
  factory_board: async () => ({ items: [] }),
};
window.CA = {
  $: (s) => document.querySelector(s), esc: (s) => String(s).replace(/[&<>"]/g, (c) => `&#${c.charCodeAt(0)};`),
  api: () => backend, call: (name, ...args) => backend[name](...args), toast() {}, errMsg: (e) => e?.message || String(e),
  ICONS: new Proxy({}, { get: () => "" }), autosize() {},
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
    heading: text(view, "h3"), back: text(view, "#as-history-back"),
    rows: [...view.querySelectorAll("[data-history-open]")].map((row) => ({
      id: row.dataset.historyOpen, tag: row.tagName, focusable: row.tabIndex >= 0 && !row.disabled,
      title: text(row, ".as-history-title"), date: text(row, ".as-history-date"), count: text(row, ".as-history-count"),
    })),
    text: document.querySelector("#as-history-list").innerText.trim(),
    spinner: !!view.querySelector(".loading .spinner"), error: text(view, ".dr-note.bad"),
  };
}"""


def open_chat(browser, item="", scheme="light", width=900):
    page = browser.new_page(viewport={"width": 1000, "height": 500}, color_scheme=scheme, locale="en-US", timezone_id="UTC")
    page.clock.set_fixed_time(NOW)
    page.set_content(f'<body style="margin:0"><div id="host" class="tab-panel" style="height:400px;width:{width}px"></div>')
    page.add_style_tag(path=str(UI / "styles.css"))
    page.add_script_tag(content=f"const INFO = {json.dumps(INFO)}, PAST = {json.dumps(PAST)}, ITEM_PAST = {json.dumps(ITEM_PAST)};{BRIDGE}")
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
    assert seen["heading"] == "History" and seen["back"] == "Back to chat"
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

    # Opening a conversation is another task's: a click on a row changes nothing and asks for nothing.
    page.click(f'[data-history-open="{PAST[1]["id"]}"]')
    assert page.evaluate(SEEN) == seen and page.evaluate("window.asked") == [["demo", ""]]
    page.close()


def test_a_narrow_panel_keeps_every_row_inside_it(browser):
    page = open_chat(browser, item="7", width=300)
    page.evaluate("() => { window.past = () => PAST; }")
    open_history(page, rows=3)
    boxes = page.evaluate("""() => [".as-history-head h3", "#as-history-back", ...PAST.map((c) => `[data-history-open="${c.id}"]`),
                                    ".as-history-date", ".as-history-count"].map((s) => {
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


@pytest.mark.parametrize("way_back", ["back", "escape", "history"])
def test_back_returns_to_the_conversation_with_the_composer_and_the_draft(browser, way_back):
    page = open_chat(browser)
    page.fill("#as-input", "a half-written question")
    open_history(page, rows=3)
    if way_back == "back":
        page.click("#as-history-back")
    elif way_back == "escape":
        page.keyboard.press("Escape")
    else:
        page.click("#as-history")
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
