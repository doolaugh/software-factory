"""The Assistant's top bar in a narrow panel: the real styles.css and assistant.js, laid out in a
headless Chromium with the app's bridge stubbed. Skipped where Playwright has no browser to run."""

import json
from pathlib import Path

import pytest

sync_api = pytest.importorskip("playwright.sync_api")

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
"""

# Each part's box, or null when it takes no room; `cut` says the path ends in an ellipsis.
MEASURE = """() => {
  const box = (s) => {
    const el = document.querySelector(s), b = el?.getBoundingClientRect();
    return b && b.width && b.height ? { left: b.left, right: b.right, width: b.width } : null;
  };
  const ws = document.querySelector("#as-ws");
  return { height: document.querySelector(".as-bar").getBoundingClientRect().height, cut: ws.scrollWidth > ws.clientWidth,
           label: box(".as-model label"), select: box("#as-model"), input: box("#as-model-id"), path: box("#as-ws"), reset: box("#as-reset") };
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


def open_chat(browser, item="", scheme="light"):
    page = browser.new_page(viewport={"width": 1000, "height": 500}, color_scheme=scheme)
    page.set_content('<body style="margin:0"><div id="host" class="tab-panel" style="height:400px"></div>')
    page.add_style_tag(path=str(UI / "styles.css"))
    page.add_script_tag(content=f"const INFO = {json.dumps(INFO)}, MODELS = {json.dumps(MODELS)};{BRIDGE}")
    page.add_script_tag(path=str(UI / "assistant.js"))
    page.evaluate("(item) => window.Assistant.show('demo', document.querySelector('#host'), { item })", item)
    page.wait_for_function("document.querySelector('#as-ws').textContent && !document.querySelector('#as-ws').hidden")
    if not item:
        page.wait_for_function("document.querySelector('#as-model').options.length > 3")   # the model list has loaded
    return page


def measure(page, width):
    page.evaluate("(w) => { document.querySelector('#host').style.width = `${w}px`; }", width)
    return page.evaluate(MEASURE)


def assert_fits(bar, width):
    """One row, in order, nothing over anything else, nothing past the panel's right edge."""
    shown = [bar[part] for part in ("label", "select", "input", "path", "reset") if bar[part]]
    for left, right in zip(shown, shown[1:]):
        assert left["right"] <= right["left"] + 0.5, (width, bar)
    assert bar["reset"] and bar["reset"]["right"] <= width, (width, bar)


@pytest.mark.parametrize("scheme", ["light", "dark"])
def test_the_dropdown_keeps_its_floor_and_the_path_then_the_label_give_way(browser, scheme):
    page = open_chat(browser, scheme=scheme)
    bars = {w: measure(page, w) for w in WIDTHS}
    for width, bar in bars.items():
        assert_fits(bar, width)
        assert bar["select"]["width"] >= FLOOR, (width, bar)
        assert bar["height"] == bars[900]["height"], (width, bar)
        # The path is the first to go: while any of it shows, the dropdown is as wide as with all the room.
        if bar["path"]:
            assert bar["select"]["width"] == bars[900]["select"]["width"], (width, bar)
        # The label goes only after the path has.
        assert bar["label"] or not bar["path"], (width, bar)
    assert bars[900]["path"] and not bars[900]["cut"] and bars[900]["label"]
    assert any(bar["path"] and bar["cut"] for bar in bars.values())
    assert not bars[400]["path"] and not bars[260]["path"] and not bars[260]["label"]
    assert page.get_by_role("combobox", name="Model").count() == 1   # still named with its label hidden

    measure(page, 640)
    page.click("#as-ws")
    assert page.evaluate("window.revealed") == ["demo"]
    assert page.get_attribute("#as-ws", "title") == "Show the local checkout in Finder"
    page.close()


def test_the_other_model_id_box_keeps_the_same_floor_and_new_chat_stays_in(browser):
    page = open_chat(browser)
    page.select_option("#as-model", "__other")
    page.fill("#as-model-id", "us.anthropic.claude-sonnet-5-5")
    bars = {w: measure(page, w) for w in WIDTHS}
    for width, bar in bars.items():
        assert_fits(bar, width)
        assert bar["height"] == bars[900]["height"], (width, bar)
        # Two 130px fields and "New chat" need about 390px; below that the fields share what there is.
        floor = FLOOR if width >= 400 else 56
        assert bar["select"]["width"] >= floor and bar["input"]["width"] >= floor, (width, bar)
    page.close()


def test_an_items_compact_bar_is_laid_out_as_before(browser):
    page = open_chat(browser, item="7")
    assert page.evaluate("[...document.querySelector('.as-bar.compact').children].map((el) => el.id || el.className)") == ["as-ws", "spacer", "as-reset"]
    styles = page.evaluate("""() => {
      const bar = getComputedStyle(document.querySelector(".as-bar")), ws = getComputedStyle(document.querySelector("#as-ws"));
      return [bar.containerType, bar.paddingLeft, bar.columnGap, ws.overflow, ws.textOverflow, ws.minWidth];
    }""")
    assert styles == ["normal", "12px", "14px", "visible", "clip", "auto"]
    page.close()
