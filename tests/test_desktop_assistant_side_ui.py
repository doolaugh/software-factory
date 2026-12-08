"""The chat's side chat: the real styles.css and assistant.js in a headless Chromium with the app's bridge
stubbed, as a project's chat and as a work item's. A side chat is opened by highlighting text in the conversation
and pressing the button that appears by it, and by nothing else. The stub keeps a main conversation and a side
chat apart, as the backend does, and records every call, so that what is checked is which of the two each thing
the person does reaches. Skipped where Playwright has no browser to run."""

import json
import re
from pathlib import Path

import pytest

pytest.importorskip("playwright.sync_api")

UI = Path(__file__).parent.parent / "desktop" / "ui"
INFO = {"workspace": "~/.cloudagent/workspaces/acme-storefront", "checked_out": True,
        "assistant_model_id": "", "default_model_id": "us.anthropic.claude-sonnet-4-5"}
ASKED = "what changed in the login redirect?"
# The main conversation: idle, with its answer whole, or answering, with the start of it on screen.
IDLE = [{"id": "e1", "type": "user", "v": 1, "at": 1748964000, "text": ASKED},
        {"id": "e2", "type": "text", "v": 2, "at": 1748964060, "text": "It now keeps the page you asked for."}]
STREAMING = [IDLE[0], {"id": "e2", "type": "text", "v": 2, "at": 1748964060, "text": "It now"}]
QUESTION = "what is a redirect?"
ANSWER = "Sending the browser on to another page."
CLOSED = "That side chat is closed. Open a new one from the main chat."
PICKED = "login redirect"      # words of the person's message, which are in the conversation whatever the answer has come to
EMPTY_QUOTE = "Ask about the highlighted text"
ASK_QUOTE = "Ask about the highlighted text…"

# What assistant.js takes from app.js (window.CA) and from the Python side (api()).
# `window.main` is the main conversation as the backend has it and `window.side` the side chat that is open on
# it, or null. `window.calls` is every call that changes or ends something, by which of the two it was for:
# ["main", "send", ...] and ["main", "stop", ...], and ["side", "open" | "send" | "stop" | "close", ...] with the
# arguments it was given, which for "open" end with the highlighted text. `window.polls`
# counts the polls of each. assistant_side_open keeps that text, trimmed, as the side chat's quote, and waits for
# `window.holdOpen` and fails with `window.refuse` when they are set. `window.told` is what toast() was given
# and what call() said about a call that failed, and `window.confirms` what confirmDialog() was asked.
# mainSays() and sideSays() are the model: they add to the answer that is arriving, or with `done` end it.
BRIDGE = """
window.calls = []; window.polls = { main: 0, side: 0 }; window.told = []; window.confirms = [];
window.main = { events: MAIN.map((e) => ({ ...e })), v: MAIN.length ? MAIN[MAIN.length - 1].v : 0, running: RUNNING };
window.side = null; window.sides = 0;
const since = (chat, v) => ({ events: chat.events.filter((e) => e.v > v).map((e) => ({ ...e })), v: chat.v, running: chat.running });
const says = (chat, text, done) => {
  const last = chat.events[chat.events.length - 1];
  if (last && last.type === "text" && chat.running) Object.assign(last, { text: last.text + text, v: ++chat.v });
  else chat.events.push({ id: `a${chat.v}`, type: "text", v: ++chat.v, at: 1748964100, text });
  chat.running = !done;
};
window.mainSays = (text, done = false) => says(window.main, text, done);
window.sideSays = (text, done = false) => says(window.side, text, done);
const theSide = (id) => { if (!window.side || window.side.id !== id) throw new Error(CLOSED); return window.side; };
const ask = (chat, text) => { chat.events.push({ id: `u${chat.v}`, type: "user", v: ++chat.v, at: 1748964090, text }); chat.running = true; };
const backend = {
  assistant_open: async () => ({ ...INFO, ...since(window.main, 0) }),
  assistant_poll: async (project, v) => { window.polls.main++; return since(window.main, v); },
  assistant_send: async (project, text, item) => { window.calls.push(["main", "send", project, text, item]); ask(window.main, text); return since(window.main, 0); },
  assistant_stop: async (project, item) => { window.calls.push(["main", "stop", project, item]); window.main.running = false; },
  assistant_reset: async (project, item) => { window.calls.push(["main", "reset", project, item]); window.main = { events: [], v: 0, running: false }; window.side = null; },
  assistant_models: async () => ({ models: [] }),
  assistant_history: async () => ({ conversations: [] }),
  assistant_side_open: async (project, item, ...selection) => {
    window.calls.push(["side", "open", project, item, ...selection]);
    if (window.holdOpen) await window.holdOpen;
    if (window.refuse) throw new Error(window.refuse);
    window.side = { id: `side-${++window.sides}`, events: [], v: 0, running: false, quote: String(selection[0] || "").trim() };
    return { id: window.side.id, parent: "conversation-1", quote: window.side.quote, ...since(window.side, 0) };
  },
  assistant_side_poll: async (project, id, v) => { window.polls.side++; return since(theSide(id), v); },
  assistant_side_send: async (project, id, text, item) => {
    window.calls.push(["side", "send", project, id, text, item]);
    ask(theSide(id), text);
    return since(window.side, 0);
  },
  assistant_side_stop: async (project, id, item) => { window.calls.push(["side", "stop", project, id, item]); theSide(id).running = false; },
  assistant_side_close: async (project, id, item) => { window.calls.push(["side", "close", project, id, item]); if (window.side?.id === id) window.side = null; },
  factory_board: async () => ({ items: [] }),
};
window.CA = {
  $: (s) => document.querySelector(s), $$: (s) => [...document.querySelectorAll(s)],
  esc: (s) => String(s).replace(/[&<>"]/g, (c) => `&#${c.charCodeAt(0)};`),
  api: () => backend, errMsg: (e) => e?.message || String(e), toast(text) { window.told.push(text); },
  call: async (name, ...args) => { try { return await backend[name](...args); } catch (e) { window.told.push(e.message); throw e; } },
  ICONS: new Proxy({}, { get: () => "" }), autosize() {},
  confirmDialog: async (asked) => { window.confirms.push(asked); return true; },
};
window.renderMarkdown = (text) => window.CA.esc(text);
"""

# What the panel shows: which of its parts take room, and what is said in the main conversation and in the side chat.
SEEN = """() => {
  const shown = (s) => { const el = document.querySelector(s); return !!el && el.getClientRects().length > 0; };
  const said = (s) => [...document.querySelectorAll(`${s} .msg-user, ${s} .msg-agent`)].map((m) => m.textContent.trim());
  const text = (s) => document.querySelector(s)?.textContent.trim() ?? null;
  return {
    side: shown("#as-side-view"), convo: shown("#as-convo"), form: shown("#as-form"), history: shown("#as-history-view"),
    heading: text("#as-side-view h3"), back: text("#as-side-back"),
    status: shown("#as-side-main") ? text("#as-side-main") : null, spinner: shown("#as-side-main .spinner"),
    main: said("#as-convo"), said: said("#as-side-convo"), empty: text("#as-side-convo .as-empty h3"),
    send: text("#as-send"), sideSend: text("#as-side-send"), focus: document.activeElement?.id || "",
    loader: shown("#as-side-convo .orbit-loader"),
    pick: shown("#as-pick"), quote: shown("#as-side-quote") ? document.querySelector("#as-side-quote-text").textContent : null,
    ask: document.querySelector("#as-side-input").placeholder, selected: getSelection().toString(),
  };
}"""


def open_chat(browser, main=IDLE, running=False, item="", scheme="light", width=900):
    page = browser.new_page(viewport={"width": 1000, "height": 500}, color_scheme=scheme)
    page.set_content(f'<body style="margin:0"><div id="host" class="tab-panel" style="height:400px;width:{width}px"></div>')
    page.add_style_tag(path=str(UI / "styles.css"))
    page.add_script_tag(content=f"const INFO = {json.dumps(INFO)}, MAIN = {json.dumps(main)}, RUNNING = {json.dumps(running)}, "
                                f"CLOSED = {json.dumps(CLOSED)};{BRIDGE}")
    page.add_script_tag(path=str(UI / "assistant.js"))
    page.evaluate("(item) => window.Assistant.show('demo', document.querySelector('#host'), { item })", item)
    page.wait_for_function("document.querySelector('#as-ws').textContent")   # the chat has opened
    page.wait_for_function("document.activeElement?.id === 'as-input'")      # and has put the caret in its composer
    return page


# Text is highlighted as the person does it, with the mouse, or by setting the page's selection to the same thing,
# which is what a drag ends as: from the first character of `text` where it first appears in `scope` to its last.
PICK_SHOWN = "document.querySelector('#as-pick').getClientRects().length > 0"
PICK_HIDDEN = "document.querySelector('#as-pick').getClientRects().length === 0"
SELECT = """([scope, text, until]) => {
  const find = (wanted) => {
    const walker = document.createTreeWalker(document.querySelector(scope), NodeFilter.SHOW_TEXT);
    for (let node = walker.nextNode(); node; node = walker.nextNode()) {
      const at = node.data.indexOf(wanted);
      if (at >= 0) return [node, at];
    }
    throw new Error(`${wanted} is not in ${scope}`);
  };
  const [from, start] = find(text), [to, end] = until ? find(until) : [from, start];
  getSelection().setBaseAndExtent(from, start, to, end + (until || text).length);
}"""
# Each part's box, or null when it takes no room.
BOXES = """(parts) => Object.fromEntries(parts.map((s) => {
  const b = document.querySelector(s)?.getBoundingClientRect();
  return [s, b && b.width && b.height ? { left: b.left, right: b.right, top: b.top, bottom: b.bottom, width: b.width } : null];
}))"""


def highlight(page, text, scope="#as-convo", until=None, shown=True):
    """Highlight `text` in `scope`, or with `until` from `text` to the end of `until`, and wait for the action."""
    page.evaluate(SELECT, [scope, text, until])
    if shown:
        page.wait_for_function(PICK_SHOWN)


def open_about(page):
    """Press the action by the highlighted text, and wait for the side chat it opens."""
    page.click("#as-pick")
    page.wait_for_function("document.querySelector('#as-side-view').getClientRects().length > 0")
    return page.evaluate(SEEN)


def open_side(page, text=PICKED):
    """Open a side chat the one way there is: highlight `text` in the conversation and press the action by it."""
    highlight(page, text)
    return open_about(page)


def calls(page, of=None):
    return [call for call in page.evaluate("window.calls") if of is None or call[0] == of]


def nothing_opens(page):
    """With nothing highlighted: the action is not on screen, and a click that reached it all the same would open
    nothing and call nothing."""
    before = calls(page)
    page.evaluate("document.querySelector('#as-pick').click()")
    page.evaluate("() => new Promise((done) => requestAnimationFrame(() => setTimeout(done, 50)))")
    seen = page.evaluate(SEEN)
    return not seen["pick"] and not seen["side"] and calls(page) == before


def assert_the_composers_row_fits(page, width):
    """The main composer's bottom row: the screenshot button at the left and Send (or Stop) at the right, in one
    row and inside the panel, with the hint about the keys between them, on one line, where there is room for it."""
    bar = page.evaluate(BOXES, ["#as-attach", "#as-send", "#as-form .hint", "#as-form"])
    attach, send, hint, form = bar["#as-attach"], bar["#as-send"], bar["#as-form .hint"], bar["#as-form"]
    assert form["left"] <= attach["left"] and attach["right"] <= send["left"] and send["right"] <= form["right"] <= width, bar
    assert abs(attach["top"] - send["top"]) < 4 and abs(attach["bottom"] - send["bottom"]) < 4, bar
    assert (hint is not None) == (width >= 460), bar
    if hint:
        assert attach["right"] <= hint["left"] and hint["right"] <= send["left"], bar
        assert attach["top"] <= hint["top"] and hint["bottom"] <= attach["bottom"] and hint["bottom"] - hint["top"] < 24, bar
    assert page.evaluate("document.querySelector('#host').scrollWidth") <= width


@pytest.mark.parametrize("item, width", [("", 900), ("", 460), ("", 260), ("7", 468), ("7", 300)])
def test_the_message_box_has_no_side_chat_button_and_nothing_opens_one_with_nothing_highlighted(browser, item, width):
    page = open_chat(browser, item=item, width=width)
    # The message box has the screenshot button and Send, and no button in the chat is named for a side chat.
    assert page.evaluate("[...document.querySelectorAll('#as-form button')].map((b) => b.id)") == ["as-attach", "as-send"]
    assert page.locator("#as-form").get_by_text("Side chat").count() == 0
    assert page.get_by_role("button", name=re.compile("side chat", re.I)).count() == 0
    assert_the_composers_row_fits(page, width)
    seen = page.evaluate(SEEN)
    assert not seen["pick"] and not seen["side"] and seen["convo"] and seen["form"] and calls(page) == []
    # The one thing that opens a side chat is the action by highlighted text, which is not there with none.
    assert nothing_opens(page) and page.evaluate("window.told") == []
    highlight(page, PICKED)
    assert page.get_by_role("button", name=re.compile("side chat", re.I)).count() == 1
    assert page.evaluate("document.querySelector('#as-pick').closest('form')") is None      # by the text, not in the message box
    assert_the_composers_row_fits(page, width)
    page.close()


@pytest.mark.parametrize("parent", ["streaming", "idle"])
@pytest.mark.parametrize("item", ["", "7"])
def test_a_follow_up_is_asked_and_answered_in_the_side_chat_and_back_returns_to_the_same_conversation(browser, parent, item):
    streaming = parent == "streaming"
    page = open_chat(browser, main=STREAMING if streaming else IDLE, running=streaming, item=item)
    before = page.evaluate(SEEN)
    assert before["main"] == [ASKED, "It now" if streaming else "It now keeps the page you asked for."]
    assert before["send"] == ("Stop" if streaming else "Send")
    page.fill("#as-input", "a half-written message")

    seen = open_side(page)
    # The header says what the main chat is doing: still answering, or nothing when it is idle.
    assert (seen["status"], seen["spinner"]) == (("The main chat is still answering.", True) if streaming else (None, False))

    # Asked in the side chat's own composer, with Enter.
    page.fill("#as-side-input", QUESTION)
    page.press("#as-side-input", "Enter")
    page.wait_for_function("document.querySelector('#as-side-convo .msg-user')")
    seen = page.evaluate(SEEN)
    assert seen["said"] == [QUESTION] and seen["sideSend"] == "Stop" and seen["loader"]
    assert page.input_value("#as-side-input") == ""
    # Its answer arrives in the side chat, in pieces, as the main chat's does there.
    page.evaluate("(text) => window.sideSays(text)", ANSWER[:10])
    page.wait_for_function("document.querySelector('#as-side-convo .msg-agent')")
    if streaming:   # and the main chat's own answer goes on arriving meanwhile, underneath
        page.evaluate("window.mainSays(' keeps the page')")
    page.evaluate("(text) => window.sideSays(text, true)", ANSWER[10:])
    page.wait_for_function("document.querySelector('#as-side-send').textContent === 'Send'")
    seen = page.evaluate(SEEN)
    assert seen["said"] == [QUESTION, ANSWER] and not seen["loader"]

    # The question went to the side chat, by its id, and nothing was sent to the main chat or stopped in it.
    assert calls(page) == [["side", "open", "demo", item, PICKED], ["side", "send", "demo", "side-1", QUESTION, item]]
    assert [e["text"] for e in page.evaluate("window.main.events")] == [ASKED, "It now keeps the page" if streaming else "It now keeps the page you asked for."]
    assert page.evaluate("window.main.running") is streaming

    if streaming:
        # The main chat was polled and drawn all along: its answer is there when it ends, and the header says so.
        page.wait_for_function("document.querySelector('#as-convo .msg-agent').textContent.trim() === 'It now keeps the page'")
        assert page.evaluate(SEEN)["status"] == "The main chat is still answering."
        page.evaluate("window.mainSays(' you asked for.', true)")
        page.wait_for_function("document.querySelector('#as-side-main').textContent === 'The main chat has finished answering.'")
        assert not page.evaluate(SEEN)["spinner"] and page.evaluate("window.polls.main") >= 2
    else:
        assert page.evaluate("window.polls.main") == 0 and page.evaluate(SEEN)["status"] is None
    # Neither transcript has anything of the other.
    seen = page.evaluate(SEEN)
    assert seen["main"] == [ASKED, "It now keeps the page you asked for."] and seen["said"] == [QUESTION, ANSWER]

    # Back: the same conversation, as it is now, with the composer and what was typed in it. The side chat is closed.
    page.click("#as-side-back")
    seen = page.evaluate(SEEN)
    assert not seen["side"] and seen["convo"] and seen["form"] and not seen["pick"]
    assert seen["main"] == [ASKED, "It now keeps the page you asked for."] and seen["said"] == []
    assert page.input_value("#as-input") == "a half-written message" and seen["focus"] == "as-input" and seen["send"] == "Send"
    assert calls(page)[-1] == ["side", "close", "demo", "side-1", item] and page.evaluate("window.side") is None
    assert calls(page, "main") == []

    # What is sent now goes to the main chat, as before.
    page.press("#as-input", "Enter")
    page.wait_for_function("document.querySelectorAll('#as-convo .msg-user').length === 2")
    assert calls(page, "main") == [["main", "send", "demo", "a half-written message", item]]
    assert page.evaluate(SEEN)["main"] == [ASKED, "It now keeps the page you asked for.", "a half-written message"]
    page.close()


def test_the_side_chat_can_be_closed_while_the_main_chat_is_still_answering(browser):
    page = open_chat(browser, main=STREAMING, running=True)
    open_side(page)
    page.fill("#as-side-input", QUESTION)
    page.click("#as-side-send")
    page.wait_for_function("document.querySelector('#as-side-convo .msg-user')")
    page.evaluate("window.mainSays(' keeps')")

    # Closed in the middle of both answers: the main chat is the one that goes on, on screen and in the backend.
    page.click("#as-side-back")
    page.wait_for_function("document.querySelector('#as-convo .msg-agent').textContent.trim() === 'It now keeps'")
    seen = page.evaluate(SEEN)
    assert not seen["side"] and seen["convo"] and seen["form"] and seen["send"] == "Stop" and seen["main"] == [ASKED, "It now keeps"]
    assert calls(page) == [["side", "open", "demo", "", PICKED], ["side", "send", "demo", "side-1", QUESTION, ""], ["side", "close", "demo", "side-1", ""]]
    assert page.evaluate("window.main.running") is True
    polled = page.evaluate("window.polls.side")
    page.evaluate("window.mainSays(' the page you asked for.', true)")
    page.wait_for_function("document.querySelector('#as-send').textContent === 'Send'")
    assert page.evaluate(SEEN)["main"] == [ASKED, "It now keeps the page you asked for."]
    assert page.evaluate("window.polls.side") == polled      # the closed side chat is not asked after any more
    page.close()


def test_every_side_chat_starts_empty(browser):
    page = open_chat(browser)
    open_side(page)
    page.fill("#as-side-input", QUESTION)
    page.press("#as-side-input", "Enter")
    page.wait_for_function("document.querySelector('#as-side-convo .msg-user')")
    page.evaluate("(text) => window.sideSays(text, true)", ANSWER)
    page.wait_for_function("document.querySelector('#as-side-convo .msg-agent')")
    page.fill("#as-side-input", "an unsent thought")
    page.click("#as-side-back")

    seen = open_side(page)
    assert seen["said"] == [] and seen["empty"] == EMPTY_QUOTE and page.input_value("#as-side-input") == ""
    assert [call[1:] for call in calls(page, "side")] == [["open", "demo", "", PICKED], ["send", "demo", "side-1", QUESTION, ""],
                                                          ["close", "demo", "side-1", ""], ["open", "demo", "", PICKED]]
    # What is asked now goes to the new one.
    page.fill("#as-side-input", "and again?")
    page.press("#as-side-input", "Enter")
    page.wait_for_function("document.querySelector('#as-side-convo .msg-user')")
    assert calls(page)[-1] == ["side", "send", "demo", "side-2", "and again?", ""]
    assert page.evaluate(SEEN)["said"] == ["and again?"]
    page.close()


def test_stop_in_the_side_chat_stops_the_side_chat_alone(browser):
    page = open_chat(browser, main=STREAMING, running=True)
    open_side(page)
    page.fill("#as-side-input", QUESTION)
    page.press("#as-side-input", "Enter")
    page.wait_for_function("document.querySelector('#as-side-send').textContent === 'Stop'")
    page.click("#as-side-send")
    page.wait_for_function("document.querySelector('#as-side-send').textContent === 'Send'")
    assert calls(page)[-1] == ["side", "stop", "demo", "side-1", ""] and calls(page, "main") == []
    seen = page.evaluate(SEEN)
    assert seen["status"] == "The main chat is still answering." and page.evaluate("window.main.running") is True
    # An empty message is not sent, to either.
    page.press("#as-side-input", "Enter")
    assert [call[1] for call in calls(page)] == ["open", "send", "stop"]
    page.close()


def test_the_header_says_when_the_main_chat_waits_for_an_ok(browser):
    waiting = [*STREAMING, {"id": "e3", "type": "tool", "v": 3, "at": 1748964070, "name": "run_command", "summary": "npm test", "state": "pending",
                            "output": "", "ask": {"title": "Run this command?", "code": "npm test", "ok": "Run", "no": "Don't", "always": True}}]
    page = open_chat(browser, main=waiting, running=True)
    # The question is at the foot of this short panel, with the person's message scrolled out above it: they
    # scroll up to the words they highlight.
    page.evaluate("() => { document.querySelector('#as-convo').scrollTop = 0; }")
    seen = open_side(page)
    assert seen["status"] == "The main chat is waiting for your OK. Go back to answer it." and not seen["spinner"]
    # Back in the main chat, the question is where it was, to be answered there.
    page.click("#as-side-back")
    assert page.locator("#as-convo [data-approve='once']").is_visible()
    page.close()


def test_a_side_chat_that_cannot_be_opened_leaves_the_main_chat_showing(browser):
    page = open_chat(browser)
    page.evaluate("() => { window.refuse = 'Unknown project.'; }")
    highlight(page, PICKED)
    page.click("#as-pick")
    page.wait_for_function("window.told.length === 1")
    seen = page.evaluate(SEEN)
    assert page.evaluate("window.told") == ["Unknown project."] and not seen["side"] and seen["convo"] and seen["form"]
    # And one that the backend has closed meanwhile says so when it is asked, and stays to be read.
    page.evaluate("() => { window.refuse = ''; }")
    open_side(page)
    page.evaluate("() => { window.side = null; }")
    page.fill("#as-side-input", QUESTION)
    page.press("#as-side-input", "Enter")
    page.wait_for_function("window.told.length === 2")
    assert page.evaluate("window.told[1]") == CLOSED and page.input_value("#as-side-input") == QUESTION
    assert page.evaluate(SEEN)["side"]
    page.close()


@pytest.mark.parametrize("way", ["history", "new chat", "another chat", "leave", "prefill"])
def test_whatever_takes_the_person_elsewhere_closes_the_side_chat(browser, way):
    page = open_chat(browser)
    open_side(page)
    if way == "history":
        page.click("#as-history")
        page.wait_for_function("document.querySelector('#as-history-view').getClientRects().length > 0")
    elif way == "new chat":
        page.click("#as-reset")
        page.wait_for_function("document.querySelector('#as-convo').getClientRects().length > 0")
    elif way == "another chat":
        page.evaluate("() => window.Assistant.show('demo', document.querySelector('#host'), { item: '7' })")
        page.wait_for_function("document.querySelector('#as-convo .msg-user')")
    elif way == "leave":
        page.evaluate("() => window.Assistant.hide()")
    else:
        page.evaluate("() => window.Assistant.prefill('demo', 'look at item 7')")
    # Closed in the chat it was opened from, whichever chat is showing by then.
    assert ["side", "close", "demo", "side-1", ""] in calls(page)
    seen = page.evaluate(SEEN)
    assert not seen["side"] and seen["history"] == (way == "history")
    assert seen["convo"] == (way != "history") and seen["form"] == (way != "history")
    if way == "new chat":
        assert seen["main"] == [] and page.evaluate("window.confirms.length") == 1
    if way == "prefill":
        assert page.input_value("#as-input") == "look at item 7" and seen["focus"] == "as-input"
    page.close()


def test_a_side_chat_that_arrives_after_the_person_left_is_closed_unseen(browser):
    page = open_chat(browser)
    page.evaluate("() => { window.holdOpen = new Promise((done) => { window.release = done; }); }")
    highlight(page, PICKED)
    page.click("#as-pick")
    page.click("#as-pick")      # a second press while the first is on its way opens nothing more
    page.evaluate("() => window.Assistant.show('demo', document.querySelector('#host'), { item: '7' })")
    page.wait_for_function("document.querySelector('#as-convo .msg-user')")
    page.evaluate("window.release()")
    page.wait_for_function("window.calls.length === 2")
    assert calls(page) == [["side", "open", "demo", "", PICKED], ["side", "close", "demo", "side-1", ""]]
    seen = page.evaluate(SEEN)
    assert not seen["side"] and seen["convo"] and seen["form"]
    page.close()


@pytest.mark.parametrize("scheme", ["light", "dark"])
@pytest.mark.parametrize("item, width", [("", 900), ("", 460), ("", 260), ("7", 468), ("7", 300)])   # down to the narrowest panel of each
def test_the_composers_row_and_the_side_chat_fit_a_narrow_panel(browser, scheme, item, width):
    page = open_chat(browser, main=STREAMING, running=True, item=item, scheme=scheme, width=width)
    # In the composer: the screenshot button, then Stop at the right, in one row and inside the panel.
    assert_the_composers_row_fits(page, width)

    open_side(page)
    page.fill("#as-side-input", QUESTION)
    page.press("#as-side-input", "Enter")
    page.wait_for_function("document.querySelector('#as-side-convo .msg-user')")
    view = page.evaluate(BOXES, ["#as-side-view h3", "#as-side-main", "#as-side-back", "#as-side-quote", "#as-side-convo .msg-user", "#as-side-form", "#as-side-send", "#as-side-input"])
    for name, box in view.items():
        assert box and box["left"] >= 0 and box["right"] <= width, (name, view)
    assert view["#as-side-view h3"]["bottom"] <= view["#as-side-convo .msg-user"]["top"] <= view["#as-side-form"]["top"], view
    assert view["#as-side-back"]["bottom"] <= view["#as-side-convo .msg-user"]["top"], view
    assert page.evaluate("document.querySelector('#host').scrollWidth") <= width
    # The header reads in either scheme: its words stand out from the panel behind them.
    ink, behind = page.evaluate("""() => [getComputedStyle(document.querySelector("#as-side-view h3")).color,
      getComputedStyle(document.body).backgroundColor].map((c) => c.match(/[\\d.]+/g).slice(0, 3).map(Number))""")
    assert (sum(ink) > 384) == (scheme == "dark") and abs(sum(ink) - sum(behind)) > 300, (ink, behind)
    page.close()


# ---- the passage a side chat is about --------------------------------------------------------------------------

ANSWERED = "It now keeps the page you asked for."
# Where the highlighted text, the action and the conversation are on screen.
PLACED = """() => {
  const box = (b) => ({ left: b.left, right: b.right, top: b.top, bottom: b.bottom });
  return { selection: box(getSelection().getRangeAt(0).getBoundingClientRect()),
           pick: box(document.querySelector("#as-pick").getBoundingClientRect()),
           convo: box(document.querySelector("#as-convo").getBoundingClientRect()) };
}"""


@pytest.mark.parametrize("item", ["", "7"])
def test_highlighting_text_in_an_answer_offers_a_side_chat_about_it_beside_the_selection(browser, item):
    page = open_chat(browser, item=item)
    assert not page.evaluate(SEEN)["pick"]      # nothing is offered with nothing highlighted

    highlight(page, "keeps the page", "#as-convo .msg-agent")
    # One small action, named for what it does, right above the highlighted words and inside the conversation.
    assert page.get_by_role("button", name="Side chat about the highlighted text", exact=True).count() == 1
    assert page.get_by_role("button", name=re.compile("side chat", re.I)).count() == 1      # and no other opens a side chat
    assert page.inner_text("#as-pick") == "Side chat" and page.get_attribute("#as-pick", "title").startswith("Side chat about the highlighted text")
    at = page.evaluate(PLACED)
    assert 0 <= at["selection"]["top"] - at["pick"]["bottom"] <= 10, at
    assert abs(at["pick"]["left"] - at["selection"]["left"]) <= 1, at
    assert at["convo"]["top"] <= at["pick"]["top"] and at["pick"]["right"] <= at["convo"]["right"], at
    assert page.evaluate("""() => { const b = document.querySelector("#as-pick").getBoundingClientRect();
      return document.elementFromPoint((b.left + b.right) / 2, (b.top + b.bottom) / 2).closest("button").id; }""") == "as-pick"
    assert calls(page) == []      # nothing is opened until it is pressed

    seen = open_about(page)
    # The side chat is opened with that text, and quotes exactly that under its header, above its transcript.
    assert calls(page) == [["side", "open", "demo", item, "keeps the page"]]
    assert seen["side"] and not seen["convo"] and not seen["form"] and not seen["pick"]
    assert seen["quote"] == "keeps the page" and seen["heading"] == "Side chat" and seen["said"] == []
    assert (seen["back"], seen["status"], seen["sideSend"]) == ("Back to main chat", None, "Send")
    assert page.inner_text("#as-side-quote figcaption").lower() == "highlighted in the main chat"
    view = page.evaluate(BOXES, ["#as-side-view h3", "#as-side-quote", "#as-side-convo", "#as-side-form"])
    assert view["#as-side-view h3"]["bottom"] <= view["#as-side-quote"]["top"], view
    assert view["#as-side-quote"]["bottom"] <= view["#as-side-convo"]["top"] <= view["#as-side-form"]["top"], view
    # The empty state and the composer say that the question is about the highlighted text.
    assert (seen["empty"], seen["ask"], seen["focus"]) == (EMPTY_QUOTE, ASK_QUOTE, "as-side-input")
    assert "is about the text you highlighted" in page.inner_text("#as-side-convo .as-empty p")

    # A question is asked as in any side chat, and the quote stays above it and its answer.
    page.fill("#as-side-input", "what does this mean?")
    page.press("#as-side-input", "Enter")
    page.wait_for_function("document.querySelector('#as-side-convo .msg-user')")
    page.evaluate("(text) => window.sideSays(text, true)", ANSWER)
    page.wait_for_function("document.querySelector('#as-side-convo .msg-agent')")
    seen = page.evaluate(SEEN)
    assert seen["quote"] == "keeps the page" and seen["said"] == ["what does this mean?", ANSWER]
    assert calls(page)[-1] == ["side", "send", "demo", "side-1", "what does this mean?", item] and calls(page, "main") == []

    # Back: the same conversation, with nothing highlighted in it and nothing offered.
    page.click("#as-side-back")
    seen = page.evaluate(SEEN)
    assert seen["convo"] and seen["form"] and not seen["side"] and seen["main"] == [ASKED, ANSWERED]
    assert (seen["pick"], seen["quote"], seen["selected"]) == (False, None, "")
    assert [e["text"] for e in page.evaluate("window.main.events")] == [ASKED, ANSWERED]
    page.close()


def test_the_action_waits_for_the_mouse_to_be_let_go_and_leaves_when_the_selection_is_cleared(browser):
    page = open_chat(browser)
    words = page.evaluate("""() => { const r = document.createRange(); r.selectNodeContents(document.querySelector("#as-convo .msg-agent .md"));
      const b = r.getBoundingClientRect(); return { left: b.left, right: b.right, y: (b.top + b.bottom) / 2 }; }""")
    # Dragged over the answer from its first letter to past its last: while the button is down nothing gets in the way.
    page.mouse.move(words["left"] + 1, words["y"])
    page.mouse.down()
    page.mouse.move(words["right"] + 40, words["y"], steps=6)
    page.wait_for_function("getSelection().toString().trim() === 'It now keeps the page you asked for.'")
    assert not page.evaluate(SEEN)["pick"]
    page.mouse.up()
    page.wait_for_function(PICK_SHOWN)
    # A click elsewhere in the conversation clears the selection, and the action goes with it.
    page.mouse.click(words["left"] + 300, words["y"] + 120)
    page.wait_for_function(PICK_HIDDEN)
    assert page.evaluate(SEEN)["selected"] == ""

    # Highlighted again, this time a whole paragraph with three clicks, and opened: the quote is what was dragged over.
    page.click("#as-convo .msg-agent .md", click_count=3)
    page.wait_for_function(PICK_SHOWN)
    assert open_about(page)["quote"] == ANSWERED
    assert calls(page) == [["side", "open", "demo", "", ANSWERED]]
    page.close()


def test_the_persons_own_message_a_steps_output_and_several_messages_can_be_highlighted(browser):
    step = {"id": "e3", "type": "tool", "v": 3, "at": 1748964070, "name": "run_command", "summary": "npm test", "state": "done",
            "output": "> jest\n12 tests passed"}
    page = open_chat(browser, main=[*IDLE, step, {"id": "e4", "type": "text", "v": 4, "at": 1748964080, "text": "The tests pass."}])
    highlight(page, "login redirect", "#as-convo .msg-user")
    assert open_about(page)["quote"] == "login redirect"
    page.click("#as-side-back")

    # A step's output, once its row is opened.
    page.click("#as-convo .tool-head")
    highlight(page, "12 tests passed", "#as-convo .tool-body pre")
    assert open_about(page)["quote"] == "12 tests passed"
    page.click("#as-side-back")

    # From the middle of the person's message to the middle of the last answer: the text that is highlighted, in order.
    highlight(page, "login redirect?", until="The tests")
    quote = open_about(page)["quote"]
    assert quote.startswith("login redirect?") and quote.endswith("The tests") and ANSWERED in quote and "12 tests passed" in quote
    assert calls(page)[-1] == ["side", "open", "demo", "", quote]
    page.close()


def test_nothing_is_offered_for_whitespace_or_for_text_outside_the_main_conversation(browser):
    page = open_chat(browser)
    page.fill("#as-input", "keeps the page, typed by me")
    # Each time the action is first got on screen by highlighting an answer, so that its leaving is what is seen.
    # The space between two words is not a passage.
    highlight(page, "keeps")
    highlight(page, " ", "#as-convo .msg-agent", shown=False)
    page.wait_for_function(PICK_HIDDEN)
    assert page.evaluate("getSelection().toString()") == " "
    # Nor is what is selected in the composer.
    highlight(page, "keeps")
    page.focus("#as-input")
    page.evaluate("document.querySelector('#as-input').select()")
    page.wait_for_function(PICK_HIDDEN)
    # Nor a selection that only begins in the conversation and ends outside it.
    highlight(page, "keeps")
    page.evaluate("getSelection().setBaseAndExtent(document.querySelector('#as-convo .msg-agent .md').firstChild, 3, document.querySelector('#as-form .hint').firstChild, 4)")
    page.wait_for_function(PICK_HIDDEN)
    # Clearing the selection takes the action away, and with it the way to open a side chat.
    highlight(page, "keeps")
    page.evaluate("getSelection().removeAllRanges()")
    page.wait_for_function(PICK_HIDDEN)
    assert nothing_opens(page) and calls(page) == []

    # In a side chat's own transcript nothing is offered, and what is highlighted there is not taken along.
    assert open_side(page)["quote"] == PICKED
    page.fill("#as-side-input", QUESTION)
    page.press("#as-side-input", "Enter")
    page.evaluate("(text) => window.sideSays(text, true)", ANSWER)
    page.wait_for_function("document.querySelector('#as-side-convo .msg-agent')")
    highlight(page, "another page", "#as-side-convo .msg-agent", shown=False)
    page.wait_for_function("getSelection().toString() === 'another page'")
    page.evaluate("() => new Promise((done) => requestAnimationFrame(() => setTimeout(done, 50)))")
    assert not page.evaluate(SEEN)["pick"]
    page.click("#as-side-back")
    assert nothing_opens(page) and calls(page)[-1] == ["side", "close", "demo", "side-1", ""]

    # Opening History puts the action away with the conversation, and nothing in that view brings it back.
    highlight(page, "keeps")
    page.click("#as-history")
    page.wait_for_function("document.querySelector('#as-history-view').getClientRects().length > 0")
    assert not page.evaluate(SEEN)["pick"]
    page.fill("#as-history-search", "keeps the page")
    page.evaluate("document.querySelector('#as-history-search').select()")
    page.evaluate("getSelection().selectAllChildren(document.querySelector('#as-history-view'))")
    page.evaluate("() => new Promise((done) => requestAnimationFrame(() => setTimeout(done, 50)))")
    assert not page.evaluate(SEEN)["pick"]
    page.click("#as-history-back")
    seen = page.evaluate(SEEN)
    assert seen["convo"] and not seen["pick"]
    assert nothing_opens(page) and [call[1] for call in calls(page)] == ["open", "send", "close"]
    page.close()


def test_a_conversation_with_nothing_said_offers_nothing_for_its_introduction(browser):
    page = open_chat(browser, main=[])
    page.evaluate("getSelection().selectAllChildren(document.querySelector('#as-convo .as-empty p'))")
    page.wait_for_function("getSelection().toString().trim() !== ''")
    page.evaluate("() => new Promise((done) => requestAnimationFrame(() => setTimeout(done, 50)))")
    assert not page.evaluate(SEEN)["pick"] and calls(page) == []
    # Nor is anything opened, or said, should a click reach the action all the same.
    assert nothing_opens(page) and page.evaluate("window.told") == []
    page.close()


def test_the_passage_stays_highlighted_and_is_the_one_quoted_while_the_answer_goes_on_arriving(browser):
    page = open_chat(browser, main=STREAMING, running=True)
    highlight(page, "It now", "#as-convo .msg-agent")
    # The answer grows, and the conversation is drawn again with it: the same words are still highlighted, and
    # the action is still by them.
    for more in (" keeps", " the page"):
        page.evaluate("(text) => window.mainSays(text)", more)
    page.wait_for_function("document.querySelector('#as-convo .msg-agent').textContent.trim() === 'It now keeps the page'")
    seen = page.evaluate(SEEN)
    assert seen["selected"] == "It now" and seen["pick"]
    at = page.evaluate(PLACED)
    assert 0 <= at["selection"]["top"] - at["pick"]["bottom"] <= 10 and abs(at["pick"]["left"] - at["selection"]["left"]) <= 1, at

    seen = open_about(page)
    assert seen["quote"] == "It now" and seen["status"] == "The main chat is still answering."
    assert calls(page) == [["side", "open", "demo", "", "It now"]]
    # The main chat's answer keeps arriving underneath, it was sent nothing, and nothing was stopped in it.
    page.fill("#as-side-input", "what does this mean?")
    page.press("#as-side-input", "Enter")
    page.wait_for_function("document.querySelector('#as-side-convo .msg-user')")
    page.evaluate("window.mainSays(' you asked for.', true)")
    page.wait_for_function("document.querySelector('#as-side-main').textContent === 'The main chat has finished answering.'")
    assert page.evaluate(SEEN)["quote"] == "It now"
    assert calls(page, "main") == [] and [e["text"] for e in page.evaluate("window.main.events")] == [ASKED, ANSWERED]
    page.click("#as-side-back")
    seen = page.evaluate(SEEN)
    assert seen["main"] == [ASKED, ANSWERED] and not seen["pick"] and seen["selected"] == ""
    page.close()


def test_a_passage_that_a_repaint_took_off_the_screen_is_still_the_one_quoted(browser):
    page = open_chat(browser, main=STREAMING, running=True)
    highlight(page, "It now", "#as-convo .msg-agent")
    # The answer is drawn again without those words where they were: nothing is highlighted any more, but the
    # passage that was is kept, and the action with it.
    page.evaluate("() => { const main = window.main; Object.assign(main.events[1], { text: 'Since the fix it keeps', v: ++main.v }); }")
    page.wait_for_function("document.querySelector('#as-convo .msg-agent').textContent.trim() === 'Since the fix it keeps'")
    page.evaluate("() => new Promise((done) => requestAnimationFrame(() => setTimeout(done, 50)))")
    seen = page.evaluate(SEEN)
    assert seen["selected"] == "" and seen["pick"]
    seen = open_about(page)
    assert seen["quote"] == "It now" and calls(page) == [["side", "open", "demo", "", "It now"]]
    assert calls(page, "main") == [] and page.evaluate("window.main.running") is True
    page.close()


def test_a_kept_passage_is_let_go_of_by_a_press_elsewhere(browser):
    page = open_chat(browser, main=STREAMING, running=True)
    highlight(page, "It now", "#as-convo .msg-agent")
    page.evaluate("() => { const main = window.main; Object.assign(main.events[1], { text: 'Since the fix it keeps', v: ++main.v }); }")
    page.wait_for_function("document.querySelector('#as-convo .msg-agent').textContent.trim() === 'Since the fix it keeps'")
    assert page.evaluate(SEEN)["pick"]
    page.click("#as-input")
    page.wait_for_function(PICK_HIDDEN)
    assert nothing_opens(page) and calls(page) == []
    page.close()


def test_a_press_that_collapses_the_selection_does_not_lose_the_passage(browser):
    page = open_chat(browser)
    highlight(page, "keeps the page", "#as-convo .msg-agent")
    # A webview that drops the selection as soon as the button is pressed, before the click arrives.
    page.evaluate("() => document.addEventListener('mousedown', () => getSelection().removeAllRanges())")
    box = page.evaluate(BOXES, ["#as-pick"])["#as-pick"]
    page.mouse.move((box["left"] + box["right"]) / 2, (box["top"] + box["bottom"]) / 2)
    page.mouse.down()
    page.wait_for_function("getSelection().toString() === ''")
    page.evaluate("() => new Promise((done) => requestAnimationFrame(() => setTimeout(done, 50)))")
    page.mouse.up()
    page.wait_for_function("document.querySelector('#as-side-view').getClientRects().length > 0")
    assert page.evaluate(SEEN)["quote"] == "keeps the page" and calls(page) == [["side", "open", "demo", "", "keeps the page"]]
    page.close()


def test_a_side_chat_that_cannot_be_opened_keeps_the_text_highlighted_to_try_again(browser):
    page = open_chat(browser)
    highlight(page, "keeps the page", "#as-convo .msg-agent")
    page.evaluate("() => { window.refuse = 'Unknown project.'; }")
    page.click("#as-pick")
    page.wait_for_function("window.told.length === 1")
    seen = page.evaluate(SEEN)
    assert not seen["side"] and seen["convo"] and seen["pick"] and seen["selected"] == "keeps the page"
    page.evaluate("() => { window.refuse = ''; }")
    assert open_about(page)["quote"] == "keeps the page"
    page.close()


# Whether the answer that reads `text` is wholly on screen in the conversation.
IN_VIEW = """(text) => { const box = document.querySelector("#as-convo").getBoundingClientRect();
  const at = [...document.querySelectorAll("#as-convo .msg-agent")].find((m) => m.textContent.trim() === text).getBoundingClientRect();
  return at.top > box.top + 60 && at.bottom < box.bottom; }"""
LONG = [e for n in range(1, 13) for e in ({"id": f"u{n}", "type": "user", "v": 2 * n - 1, "at": 1748964000 + n, "text": f"question number {n}?"},
                                          {"id": f"t{n}", "type": "text", "v": 2 * n, "at": 1748964000 + n, "text": f"Answer number {n} is here."})]


def test_back_returns_to_where_the_conversation_was_scrolled_with_nothing_highlighted_for_the_next_side_chat(browser):
    page = open_chat(browser, main=LONG)
    top = "document.querySelector('#as-convo').scrollTop"
    page.evaluate(f"{top} = 180")
    assert page.evaluate(top) == 180 and page.evaluate("(c => c.scrollHeight - c.scrollTop - c.clientHeight)(document.querySelector('#as-convo'))") > 80
    # Something that is in view there.
    visible = page.evaluate("""() => { const box = document.querySelector("#as-convo").getBoundingClientRect();
      return [...document.querySelectorAll("#as-convo .msg-agent")].find((m) => m.getBoundingClientRect().top > box.top + 60).textContent.trim(); }""")
    highlight(page, visible)
    # The action follows the text as the conversation is scrolled, and has no place when the text is out of sight.
    before = page.evaluate(PLACED)
    page.evaluate(f"{top} = 200")
    page.wait_for_function("(was) => Math.abs(document.querySelector('#as-pick').getBoundingClientRect().top - (was - 20)) < 1", arg=before["pick"]["top"])
    page.evaluate(f"{top} = 0")
    page.wait_for_function(PICK_HIDDEN)
    page.evaluate(f"{top} = 180")
    page.wait_for_function(PICK_SHOWN)
    assert abs(page.evaluate(PLACED)["pick"]["top"] - before["pick"]["top"]) < 1

    assert open_about(page)["quote"] == visible
    page.click("#as-side-back")
    assert page.evaluate(top) == 180 and page.evaluate(SEEN)["main"] == [e["text"] for e in LONG]
    # The passage went with the side chat that had it: nothing is highlighted now, so there is none to open.
    assert nothing_opens(page) and page.evaluate(SEEN)["selected"] == ""
    assert [call[1:] for call in calls(page)] == [["open", "demo", "", visible], ["close", "demo", "side-1", ""]]
    # The next one is opened from a new selection, and quotes that alone.
    other = next(e["text"] for e in LONG if e["type"] == "text" and e["text"] != visible and page.evaluate(IN_VIEW, e["text"]))
    seen = open_side(page, other)
    assert (seen["quote"], seen["empty"], seen["ask"]) == (other, EMPTY_QUOTE, ASK_QUOTE)
    assert calls(page)[-1] == ["side", "open", "demo", "", other]
    page.click("#as-side-back")
    assert page.evaluate(top) == 180
    page.close()


@pytest.mark.parametrize("scheme", ["light", "dark"])
@pytest.mark.parametrize("item, width", [("", 900), ("", 260), ("7", 300)])
def test_a_long_passage_is_quoted_in_a_few_lines_that_scroll_and_the_side_chat_keeps_its_shape(browser, scheme, item, width):
    # Many lines of words, and one "word" far wider than the panel.
    long = "\n".join(f"line {n} of the log, which goes on for a while" for n in range(1, 60)) + "\n" + "x" * 600
    step = {"id": "e3", "type": "tool", "v": 3, "at": 1748964070, "name": "run_command", "summary": "npm test", "state": "done", "output": long}
    page = open_chat(browser, main=[*IDLE, step], item=item, scheme=scheme, width=width)
    page.click("#as-convo .tool-head")
    page.evaluate("getSelection().selectAllChildren(document.querySelector('#as-convo .tool-body pre'))")
    page.wait_for_function(PICK_SHOWN)
    at = page.evaluate(PLACED)      # the action is inside the conversation however tall and wide the selection is
    assert at["convo"]["left"] <= at["pick"]["left"] and at["pick"]["right"] <= at["convo"]["right"] <= width, at
    assert at["convo"]["top"] <= at["pick"]["top"] and at["pick"]["bottom"] <= at["convo"]["bottom"], at

    seen = open_about(page)
    assert seen["quote"] == long and calls(page) == [["side", "open", "demo", item, long]]
    page.fill("#as-side-input", QUESTION)
    page.press("#as-side-input", "Enter")
    page.wait_for_function("document.querySelector('#as-side-convo .msg-user')")
    # The quote is a few lines tall and scrolls to its end; nothing is wider than the panel.
    quote = page.evaluate("""() => { const q = document.querySelector("#as-side-quote-text");
      return { height: q.clientHeight, inner: q.scrollHeight, width: q.clientWidth, across: q.scrollWidth, focusable: q.tabIndex === 0 }; }""")
    assert 40 <= quote["height"] <= 100 < quote["inner"] and quote["across"] <= quote["width"] and quote["focusable"], quote
    page.evaluate("document.querySelector('#as-side-quote-text').scrollTop = 1e6")
    assert page.evaluate("(q => q.scrollTop + q.clientHeight >= q.scrollHeight - 1)(document.querySelector('#as-side-quote-text'))")
    view = page.evaluate(BOXES, ["#as-side-view h3", "#as-side-back", "#as-side-quote", "#as-side-convo", "#as-side-convo .msg-user", "#as-side-form", "#as-side-send"])
    for name, box in view.items():
        assert box and box["left"] >= 0 and box["right"] <= width, (name, view)
    assert view["#as-side-back"]["bottom"] <= view["#as-side-quote"]["top"], view
    assert view["#as-side-quote"]["bottom"] <= view["#as-side-convo"]["top"] < view["#as-side-convo"]["bottom"] <= view["#as-side-form"]["top"], view
    assert view["#as-side-form"]["bottom"] <= 400 and page.evaluate("document.querySelector('#host').scrollWidth") <= width, view
    # The quote reads in either scheme.
    ink, behind = page.evaluate("""() => [getComputedStyle(document.querySelector("#as-side-quote-text")).color,
      getComputedStyle(document.body).backgroundColor].map((c) => c.match(/[\\d.]+/g).slice(0, 3).map(Number))""")
    assert (sum(ink) > 384) == (scheme == "dark") and abs(sum(ink) - sum(behind)) > 300, (ink, behind)
    page.close()
