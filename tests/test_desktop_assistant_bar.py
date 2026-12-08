"""The Assistant's top bar in a narrow panel: the real styles.css and assistant.js, laid out in a
headless Chromium with the app's bridge stubbed. Skipped where Playwright has no browser to run."""

import json
from pathlib import Path

import pytest

pytest.importorskip("playwright.sync_api")

UI = Path(__file__).parent.parent / "desktop" / "ui"
WIDTHS = [900, 640, 520, 460, 400, 340, 300, 260]   # the panel; 260px is the narrowest it gets (--board-min)
FLOOR = 130
INFO = {"workspace": "~/.cloudagent/workspaces/acme-storefront", "checked_out": True, "events": [], "v": 0, "running": False,
        "assistant_model_id": "", "default_model_id": "us.anthropic.claude-sonnet-4-5"}
MODELS = [{"id": "us.anthropic.claude-sonnet-4-5", "name": "Claude Sonnet 4.5", "scope": "us"},
          {"id": "global.anthropic.claude-sonnet-4-5", "name": "Claude Sonnet 4.5", "scope": "global"},
          {"id": "us.anthropic.claude-3-5-haiku", "name": "Claude 3.5 Haiku", "legacy": True, "scope": "us"}]

# What assistant.js takes from app.js (window.CA) and from the Python side (api()).
BRIDGE = """
window.revealed = [];
const backend = {
  assistant_open: async () => INFO,
  assistant_models: async () => ({ models: MODELS }),
  assistant_set_model: async (id) => id,
  assistant_reveal: async (project) => { window.revealed.push(project); },
  factory_board: async () => ({ items: [] }),
};
window.CA = {
  $: (s) => document.querySelector(s), esc: (s) => String(s).replace(/[&<>"]/g, (c) => `&#${c.charCodeAt(0)};`),
  api: () => backend, call: (name, ...args) => backend[name](...args), toast() {}, errMsg: (e) => String(e),
  ICONS: new Proxy({}, { get: () => "" }), autosize() {},
};
// What is on top at a point of the page: the element a click there goes to.
window.hit = (x, y) => document.elementFromPoint(x, y)?.closest("button")?.id || "";
"""

# Each part's box, or null when it takes no room; `cut` says the path ends in an ellipsis. `history` also says
# what a click in its middle lands on (`hit`), whether it shows its word or only its icon, and its name.
HISTORY = """(box) => {
  const el = document.querySelector("#as-history"), b = el.getBoundingClientRect(), at = box("#as-history");
  const word = el.querySelector(".as-history-label").getBoundingClientRect(), icon = el.querySelector("svg").getBoundingClientRect();
  return at && { ...at, hit: window.hit((b.left + b.right) / 2, (b.top + b.bottom) / 2), word: word.width > 0, icon: icon.width > 0,
                 name: el.getAttribute("aria-label"), title: el.title };
}"""
MEASURE = """() => {
  const history = """ + HISTORY + """;
  const box = (s) => {
    const el = document.querySelector(s), b = el?.getBoundingClientRect();
    return b && b.width && b.height ? { left: b.left, right: b.right, width: b.width } : null;
  };
  const ws = document.querySelector("#as-ws");
  return { height: document.querySelector(".as-bar").getBoundingClientRect().height, cut: ws.scrollWidth > ws.clientWidth,
           label: box(".as-model label"), picker: box("#as-model"), input: box("#as-model-id"), path: box("#as-ws"),
           history: history(box), reset: box("#as-reset") };
}"""


def open_chat(browser, item="", scheme="light"):
    page = browser.new_page(viewport={"width": 1000, "height": 500}, color_scheme=scheme)
    page.set_content('<body style="margin:0"><div id="host" class="tab-panel" style="height:400px"></div>')
    page.add_style_tag(path=str(UI / "styles.css"))
    page.add_script_tag(content=f"const INFO = {json.dumps(INFO)}, MODELS = {json.dumps(MODELS)};{BRIDGE}")
    page.add_script_tag(path=str(UI / "assistant.js"))
    page.evaluate("(item) => window.Assistant.show('demo', document.querySelector('#host'), { item })", item)
    page.wait_for_function("document.querySelector('#as-ws').textContent && !document.querySelector('#as-ws').hidden")
    # The chat puts the cursor in its message box a moment after it opens (skeleton() in assistant.js), and the
    # cursor going there closes the picker's list: a test that opens the list waits for it first.
    page.wait_for_function("document.activeElement?.id === 'as-input'")
    if not item:
        # The model list has loaded: the default is named, where it was an id.
        page.wait_for_function("document.querySelector('#as-model-value').textContent === 'Default model (Claude Sonnet 4.5)'")
    return page


def measure(page, width):
    page.evaluate("(w) => { document.querySelector('#host').style.width = `${w}px`; }", width)
    return page.evaluate(MEASURE)


def assert_fits(bar, width):
    """One row, in order, nothing over anything else, nothing past the panel's right edge."""
    shown = [bar[part] for part in ("label", "picker", "input", "path", "history", "reset") if bar[part]]
    for left, right in zip(shown, shown[1:]):
        assert left["right"] <= right["left"] + 0.5, (width, bar)
    assert bar["reset"] and bar["reset"]["right"] <= width, (width, bar)
    assert_history_is_there(bar, width)


def assert_history_is_there(bar, width):
    """History is in the bar and takes a click, as its word or as an icon that is still named."""
    history = bar["history"]
    assert history and history["hit"] == "as-history" and history["width"] >= 24, (width, bar)
    assert history["word"] != history["icon"], (width, bar)
    assert history["name"] == "History" and history["title"].startswith("History"), (width, bar)


@pytest.mark.parametrize("scheme", ["light", "dark"])
def test_the_dropdown_keeps_its_floor_and_the_path_then_the_label_give_way(browser, scheme):
    page = open_chat(browser, scheme=scheme)
    bars = {w: measure(page, w) for w in WIDTHS}
    for width, bar in bars.items():
        assert_fits(bar, width)
        assert bar["picker"]["width"] >= FLOOR, (width, bar)
        assert bar["height"] == bars[900]["height"], (width, bar)
        # The path is the first to go: while any of it shows, the dropdown is as wide as with all the room.
        if bar["path"]:
            assert bar["picker"]["width"] == bars[900]["picker"]["width"], (width, bar)
        # The label goes only after the path has.
        assert bar["label"] or not bar["path"], (width, bar)
    assert bars[900]["path"] and not bars[900]["cut"] and bars[900]["label"]
    assert bars[900]["history"]["word"] and bars[260]["history"]["icon"]   # its word with all the room, an icon in the narrowest panel
    assert any(bar["path"] and bar["cut"] for bar in bars.values())
    assert not bars[400]["path"] and not bars[260]["path"] and not bars[260]["label"]
    assert page.get_by_role("button", name="Model", exact=True).count() == 1   # still named with its label hidden
    assert page.locator(".as-bar select").count() == 0   # the picker is a button and a list of the page's own

    measure(page, 640)
    page.click("#as-ws")
    assert page.evaluate("window.revealed") == ["demo"]
    assert page.get_attribute("#as-ws", "title") == "Show the local checkout in Finder"
    page.close()


def test_the_other_model_id_box_keeps_the_same_floor_and_new_chat_stays_in(browser):
    page = open_chat(browser)
    page.click("#as-model")
    page.click('#as-model-list [role="option"][data-value="__other"]')
    page.fill("#as-model-id", "us.anthropic.claude-sonnet-5-5")
    bars = {w: measure(page, w) for w in WIDTHS}
    for width, bar in bars.items():
        assert_fits(bar, width)
        assert bar["height"] == bars[900]["height"], (width, bar)
        # Two 130px fields and "New chat" need about 390px; below that the fields share what there is.
        floor = FLOOR if width >= 400 else 56
        assert bar["picker"]["width"] >= floor and bar["input"]["width"] >= floor, (width, bar)
    page.close()


# The open list's box and the picker's, the window's size, and what is on top just inside the middle of each of the
# list's edges and at its middle: "list" where that is the list itself.
LIST = """() => {
  const list = document.querySelector("#as-model-list"), b = list.getBoundingClientRect(), at = document.querySelector("#as-model").getBoundingClientRect();
  const on = (x, y) => (document.elementFromPoint(x, y)?.closest("#as-model-list") ? "list" : "other");
  const x = (b.left + b.right) / 2, y = (b.top + b.bottom) / 2;
  return { left: b.left, right: b.right, top: b.top, bottom: b.bottom, under: at.bottom, picker: { left: at.left, width: at.width },
           window: [innerWidth, innerHeight], scrolls: list.scrollHeight > list.clientHeight,
           on: [on(x, b.top + 3), on(x, b.bottom - 3), on(b.left + 3, y), on(b.right - 3, y), on(x, y)] };
}"""


@pytest.mark.parametrize("scheme", ["light", "dark"])
def test_the_open_list_is_under_the_picker_and_neither_the_bar_nor_the_panel_clips_it(browser, scheme):
    page = open_chat(browser, scheme=scheme)
    # A panel that clips what is in it, as the app's does (.f-body), and is shorter than the list.
    page.evaluate("() => Object.assign(document.querySelector('#host').style, { overflow: 'hidden', height: '120px' })")
    for width in (900, 260):
        closed = measure(page, width)
        page.click("#as-model")
        at = page.evaluate(LIST)
        assert at["under"] <= at["top"] <= at["under"] + 8, (width, at)
        assert at["bottom"] > 120 and at["on"] == ["list"] * 5, (width, at)   # past the panel's bottom edge, and all of it on top
        assert at["left"] >= 0 and at["right"] <= at["window"][0] and at["bottom"] <= at["window"][1], (width, at)
        assert at["left"] == pytest.approx(at["picker"]["left"], abs=0.5) and at["right"] - at["left"] >= at["picker"]["width"], (width, at)
        if width == 260:
            assert at["right"] > 260, at   # wider than the narrowest panel, and whole
        assert not at["scrolls"], at   # five rows: all of them showing
        # The bar is as it was with the list open, and again once it has closed.
        assert measure(page, width) == closed
        page.keyboard.press("Escape")
        assert page.locator("#as-model-list").count() == 0 and measure(page, width) == closed
    page.close()


# An item's compact bar: the path, any buttons after it, History, "New chat". No model picker.
ITEM_WIDTHS = [640, 520, 468, 400, 340, 300]   # the item panel; 300px is the narrowest it gets (--drawer-min)
HIDE_AT = 72   # with this much room or less the path says nothing worth showing
# Stands in for a second button in the bar, should it get one: 122px wide whatever the fonts here are.
SECOND_BUTTON = '<button class="btn btn-secondary btn-sm" id="as-second" style="width:122px;padding:0;justify-content:center">A second button</button>'
# `inner` is the bar inside its padding, `room` what the buttons leave for the path.
ITEM_MEASURE = """() => {
  const history = """ + HISTORY + """;
  const box = (s) => {
    const el = document.querySelector(s), b = el?.getBoundingClientRect();
    return b && b.width && b.height ? { left: b.left, right: b.right, width: b.width, height: b.height } : null;
  };
  const el = document.querySelector(".as-bar.compact"), bar = el.getBoundingClientRect(), style = getComputedStyle(el);
  const ws = document.querySelector("#as-ws");
  return { height: bar.height, inner: { left: bar.left + parseFloat(style.paddingLeft), right: bar.right - parseFloat(style.paddingRight) },
           room: document.querySelector(".as-ws-slot").getBoundingClientRect().width, cut: ws.scrollWidth > ws.clientWidth,
           path: box("#as-ws"), second: box("#as-second"), history: history(box), reset: box("#as-reset") };
}"""


def measure_item(page, width):
    page.evaluate("(w) => { document.querySelector('#host').style.width = `${w}px`; }", width)
    return page.evaluate(ITEM_MEASURE)


@pytest.mark.parametrize("scheme", ["light", "dark"])
@pytest.mark.parametrize("second_button", [False, True])
def test_an_items_compact_bar_cuts_the_path_at_its_end_and_never_at_the_left(browser, scheme, second_button):
    page = open_chat(browser, item="7", scheme=scheme)
    assert page.locator("#as-model-box, #as-model, #as-model-list").count() == 0   # an item's chat has no model picker
    # The bar's own buttons are History and "New chat". It is measured as it is, and with a stand-in for a
    # second button before them, whose width doesn't depend on the fonts here.
    assert page.locator(".as-bar #as-issues").count() == 0   # "Turn conversation into issues" is above the message box
    if second_button:
        page.evaluate("(html) => document.querySelector('#as-history').insertAdjacentHTML('beforebegin', html)", SECOND_BUTTON)
    bars = {w: measure_item(page, w) for w in ITEM_WIDTHS}
    wide = bars[640]
    whole = wide["path"]["width"]
    assert not wide["cut"] and bool(wide["second"]) == second_button
    for width, bar in bars.items():
        inner = bar["inner"]
        assert inner == {"left": 12, "right": width - 12}, (width, bar)
        assert bar["height"] == wide["height"], (width, bar)
        # One row, in order, nothing over anything else, all of it inside the bar's padding.
        shown = [bar[part] for part in ("path", "second", "history", "reset") if bar[part]]
        for left, right in zip(shown, shown[1:]):
            assert left["right"] <= right["left"] + 0.5, (width, bar)
        assert shown[0]["left"] >= inner["left"] - 0.5, (width, bar)
        assert_history_is_there(bar, width)
        assert bar["history"]["icon"], (width, bar)   # an icon at every width: the compact bar's buttons don't change size
        # The buttons are where they are with all the room: full width, against the right edge.
        assert bar["reset"]["right"] == pytest.approx(inner["right"], abs=0.5), (width, bar)
        for part in ("second", "history", "reset"):
            if wide[part]:
                assert bar[part]["width"] == wide[part]["width"], (width, bar)
                assert width - bar[part]["right"] == pytest.approx(640 - wide[part]["right"], abs=0.5), (width, bar)
        # The path starts at the left padding and has what the buttons leave: all of it, cut at its end, or gone.
        if bar["room"] <= HIDE_AT:
            assert not bar["path"], (width, bar)
            continue
        assert bar["path"]["left"] == pytest.approx(inner["left"], abs=0.5), (width, bar)
        assert bar["path"]["width"] == pytest.approx(min(whole, bar["room"]), abs=0.5), (width, bar)
        assert bar["path"]["height"] == wide["path"]["height"], (width, bar)   # still one line
        if bar["room"] >= whole:
            assert not bar["cut"], (width, bar)
        elif bar["room"] < whole - 1:
            assert bar["cut"], (width, bar)
    # The narrowest panel cuts the path short beside "New chat" alone, and has no room for it beside two buttons.
    if second_button:
        assert not bars[300]["path"] and any(bar["path"] and bar["cut"] for bar in bars.values())
    else:
        assert bars[300]["path"] and bars[300]["cut"]
    styles = page.evaluate("""() => {
      const bar = getComputedStyle(document.querySelector(".as-bar")), ws = getComputedStyle(document.querySelector("#as-ws"));
      return [bar.containerType, bar.columnGap, ws.overflow, ws.textOverflow, ws.whiteSpace];
    }""")
    assert styles == ["normal", "14px", "hidden", "ellipsis", "nowrap"]   # not an as-bar container: those rules are the model picker's

    # Cut short or not, a click on the path shows the checkout.
    for width in (640, min(w for w, bar in bars.items() if bar["path"] and bar["cut"])):
        measure_item(page, width)
        page.click("#as-ws")
    assert page.evaluate("window.revealed") == ["demo", "demo"]
    assert page.get_attribute("#as-ws", "title") == "Show the local checkout in Finder"
    page.close()
