"""The chat's side chat: the real styles.css and assistant.js in a headless Chromium with the app's bridge
stubbed, as a project's chat and as a work item's. The stub keeps a main conversation and a side chat apart, as
the backend does, and records every call, so that what is checked is which of the two each thing the person
does reaches. Skipped where Playwright has no browser to run."""

import json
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
EMPTY = "Ask a follow-up"

# What assistant.js takes from app.js (window.CA) and from the Python side (api()).
# `window.main` is the main conversation as the backend has it and `window.side` the side chat that is open on
# it, or null. `window.calls` is every call that changes or ends something, by which of the two it was for:
# ["main", "send", ...] and ["main", "stop", ...], and ["side", "open" | "send" | "stop" | "close", ...] with the
# arguments it was given. `window.polls` counts the polls of each. assistant_side_open waits for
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
  assistant_side_open: async (project, item) => {
    window.calls.push(["side", "open", project, item]);
    if (window.holdOpen) await window.holdOpen;
    if (window.refuse) throw new Error(window.refuse);
    window.side = { id: `side-${++window.sides}`, events: [], v: 0, running: false };
    return { id: window.side.id, parent: "conversation-1", ...since(window.side, 0) };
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
    button: shown("#as-side"), heading: text("#as-side-view h3"), back: text("#as-side-back"),
    status: shown("#as-side-main") ? text("#as-side-main") : null, spinner: shown("#as-side-main .spinner"),
    main: said("#as-convo"), said: said("#as-side-convo"), empty: text("#as-side-convo .as-empty h3"),
    send: text("#as-send"), sideSend: text("#as-side-send"), focus: document.activeElement?.id || "",
    loader: shown("#as-side-convo .orbit-loader"),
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


def open_side(page):
    page.click("#as-side")
    page.wait_for_function("document.querySelector('#as-side-view').getClientRects().length > 0")
    return page.evaluate(SEEN)


def calls(page, of=None):
    return [call for call in page.evaluate("window.calls") if of is None or call[0] == of]


@pytest.mark.parametrize("item", ["", "7"])
def test_a_button_in_the_composer_opens_a_side_chat_of_the_conversation(browser, item):
    page = open_chat(browser, item=item)
    # One button, named, in the composer beside the one for screenshots. Nothing is opened until it is pressed.
    assert page.get_by_role("button", name="Side chat", exact=True).count() == 1
    assert page.evaluate("document.querySelector('#as-side').closest('form').id") == "as-form"
    assert page.get_attribute("#as-side", "title").startswith("Side chat: ask a follow-up about this conversation")
    seen = page.evaluate(SEEN)
    assert seen["button"] and not seen["side"] and seen["convo"] and seen["form"] and calls(page) == []

    seen = open_side(page)
    assert calls(page) == [["side", "open", "demo", item]]
    # It takes the conversation's place, under a header that names it and has the way back, and starts empty.
    assert seen["side"] and not seen["convo"] and not seen["form"] and not seen["button"]
    assert (seen["heading"], seen["back"], seen["empty"], seen["said"]) == ("Side chat", "Back to main chat", EMPTY, [])
    assert seen["status"] is None and seen["sideSend"] == "Send"
    assert seen["focus"] == "as-side-input"      # ready to type the follow-up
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
    assert calls(page) == [["side", "open", "demo", item], ["side", "send", "demo", "side-1", QUESTION, item]]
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
    assert not seen["side"] and seen["convo"] and seen["form"] and seen["button"]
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
    assert calls(page) == [["side", "open", "demo", ""], ["side", "send", "demo", "side-1", QUESTION, ""], ["side", "close", "demo", "side-1", ""]]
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
    assert seen["said"] == [] and seen["empty"] == EMPTY and page.input_value("#as-side-input") == ""
    assert [call[1:] for call in calls(page, "side")] == [["open", "demo", ""], ["send", "demo", "side-1", QUESTION, ""],
                                                          ["close", "demo", "side-1", ""], ["open", "demo", ""]]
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
    seen = open_side(page)
    assert seen["status"] == "The main chat is waiting for your OK. Go back to answer it." and not seen["spinner"]
    # Back in the main chat, the question is where it was, to be answered there.
    page.click("#as-side-back")
    assert page.locator("#as-convo [data-approve='once']").is_visible()
    page.close()


def test_a_conversation_with_nothing_said_has_no_side_chat_to_open(browser):
    page = open_chat(browser, main=[])
    page.click("#as-side")
    assert page.evaluate("window.told") == ["There's nothing to follow up on yet. Ask in this chat first, then open a side chat."]
    seen = page.evaluate(SEEN)
    assert calls(page) == [] and not seen["side"] and seen["convo"] and seen["form"]
    page.close()


def test_a_side_chat_that_cannot_be_opened_leaves_the_main_chat_showing(browser):
    page = open_chat(browser)
    page.evaluate("() => { window.refuse = 'Unknown project.'; }")
    page.click("#as-side")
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
    page.click("#as-side")
    page.click("#as-side")      # a second press while the first is on its way opens nothing more
    page.evaluate("() => window.Assistant.show('demo', document.querySelector('#host'), { item: '7' })")
    page.wait_for_function("document.querySelector('#as-convo .msg-user')")
    page.evaluate("window.release()")
    page.wait_for_function("window.calls.length === 2")
    assert calls(page) == [["side", "open", "demo", ""], ["side", "close", "demo", "side-1", ""]]
    seen = page.evaluate(SEEN)
    assert not seen["side"] and seen["convo"] and seen["form"]
    page.close()


# Each part's box, or null when it takes no room.
BOXES = """(parts) => Object.fromEntries(parts.map((s) => {
  const b = document.querySelector(s)?.getBoundingClientRect();
  return [s, b && b.width && b.height ? { left: b.left, right: b.right, top: b.top, bottom: b.bottom, width: b.width } : null];
}))"""


@pytest.mark.parametrize("scheme", ["light", "dark"])
@pytest.mark.parametrize("item, width", [("", 900), ("", 460), ("", 260), ("7", 468), ("7", 300)])   # down to the narrowest panel of each
def test_the_button_and_the_side_chat_fit_a_narrow_panel(browser, scheme, item, width):
    page = open_chat(browser, main=STREAMING, running=True, item=item, scheme=scheme, width=width)
    # In the composer: the screenshot button, Side chat, then Stop at the right, in one row and inside the panel.
    bar = page.evaluate(BOXES, ["#as-attach", "#as-side", "#as-send", "#as-form .hint", "#as-side .as-side-label", "#as-form"])
    attach, side, send, form = bar["#as-attach"], bar["#as-side"], bar["#as-send"], bar["#as-form"]
    assert attach["right"] <= side["left"] and side["right"] <= send["left"] and send["right"] <= form["right"] <= width, bar
    assert attach["left"] >= form["left"] and abs(side["top"] - send["top"]) < 4 and side["width"] >= 28, bar
    hint = bar["#as-form .hint"]
    assert (hint is not None) == (width >= 460) and (hint is None or side["right"] <= hint["left"] and hint["right"] <= send["left"]), bar
    assert bar["#as-side .as-side-label"] is not None or width < 300, bar      # its word wherever there is room for it
    assert page.evaluate("document.elementFromPoint(...((b) => [(b.left + b.right) / 2, (b.top + b.bottom) / 2])(document.querySelector('#as-side').getBoundingClientRect())).closest('button').id") == "as-side"

    open_side(page)
    page.fill("#as-side-input", QUESTION)
    page.press("#as-side-input", "Enter")
    page.wait_for_function("document.querySelector('#as-side-convo .msg-user')")
    view = page.evaluate(BOXES, ["#as-side-view h3", "#as-side-main", "#as-side-back", "#as-side-convo .msg-user", "#as-side-form", "#as-side-send", "#as-side-input"])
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
