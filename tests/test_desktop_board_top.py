"""The top of the Board tab in a narrow main panel: the "describe a task" box and the column switches.
The real index.html, styles.css, app.js and factory.js, laid out in a headless Chromium with the
Python side stubbed. Skipped where Playwright has no browser to run."""

import json
from pathlib import Path

import pytest

sync_api = pytest.importorskip("playwright.sync_api")

UI = Path(__file__).parent.parent / "desktop" / "ui"
WIDTHS = [1100, 900, 690, 640, 520, 460, 400, 340, 300, 260]   # the main panel; 260px is the narrowest it gets (--board-min)
TEXT_MIN = 180                                      # the text the box keeps beside the buttons
ONE_LINE = 51                                       # the box around one line of text
LINE, CAP = 21, 6                                   # a line of the text, and how many the box shows before it scrolls
LONG = "\n".join(f"Line {n}: remember which tab was open the last time, and come back to it." for n in range(1, 15))
TEXTS = {"empty": "", "one line": "Fix the login page", "past the cap": LONG}
FIVE = ["Backlog", "Queued", "Working", "In review", "Done"]
SEVEN = ["Backlog", "Plans", "Queued", "Working", "In review", "Needs attention", "Done"]
# The two buttons as wide as the issue measured them in the app on macOS; the fonts here are narrower.
MAC_BUTTONS = '.f-describe [data-f="new-issue"] { min-width: 114px; } #f-describe-go { min-width: 91px; }'
SHADOW = 3                                          # how far the shadow under the box, and under "Draft issue", reaches below them
SWITCHES_BELOW, BOARD_BELOW = 8, 30                 # the column switches and the board under the lowest of the box and the buttons

# What app.js and factory.js ask the Python side for (window.pywebview.api); anything else answers {}.
BRIDGE = """
const item = (id, status, more = {}) => ({ item_id: id, title: `Item ${id}`, status, kind: "task", blocked_by: [], plan_issues: [],
                                           priority: 3, attempts: 0, created_at: 1700000000, updated_at: 1700000000, events: [], ...more });
const items = [item("1", "READY"), item("2", "RUNNING", { phase: "coding", claimed_at: 1700000000 }), item("3", "IN_REVIEW", { pr_number: 9 }), item("4", "DONE")];
if (OPTIONAL_COLUMNS) items.push(item("5", "PLANNED", { kind: "prd" }), item("6", "FAILED"));
const project = { id: "demo", repo_url: "https://github.com/acme/demo", tracker_type: "github", trigger_label: "agent", max_agents: 2,
                  busy: 1, paused: false, has_backlog: true, counts: { READY: 1, IN_REVIEW: 1, FAILED: 0 } };
window.saved = [];
window.drafted = [];
window.reads = 0;
const backend = {
  get_settings: async () => ({ arn: "arn:aws:bedrock-agentcore:us-east-1:1:runtime/demo", region: "us-east-1", ui: { hidden_columns: HIDDEN } }),
  list_sessions: async () => [], recent_repos: async () => [],
  check_connection: async () => ({ account: "1", runtime: { status: "READY" } }),
  factory_overview: async () => ({ connected: true, paused: false, projects: [project], working: [], needs: [] }),
  factory_board: async () => { window.reads += 1; return { items, hidden_done: 0 }; },
  factory_backlog: async () => ({ supported: true, issues: [{ id: "7", title: "For later" }] }),
  factory_item: async (pid, id) => ({ ...items.find((i) => i.item_id === id), deps: [], deps_detail: [], plan_detail: [], plan: [], artifacts: [] }),
  assistant_draft_issue: async (pid, text) => { window.drafted.push(text); return { title: "Drafted", body: text, kind: "task", model_id: "a-model" }; },
  factory_create_issue: async () => ({ item_id: "8" }),
  save_ui_pref: async (key, value) => { window.saved.push([key, value]); },
};
window.pywebview = { api: new Proxy(backend, { get: (target, name) => target[name] || (async () => ({})) }) };
"""

# Set the main panel's width, let the layout settle, and report where everything at the top of the board is.
MEASURE = """async (width) => {
  const main = document.querySelector("#f-main");
  if (width) { main.style.flex = "none"; main.style.width = `${width}px`; }
  await new Promise((done) => requestAnimationFrame(() => requestAnimationFrame(done)));
  const box = (el) => {
    const b = el?.getBoundingClientRect();
    return b && b.width && b.height ? { left: b.left, right: b.right, top: b.top, bottom: b.bottom, width: b.width, height: b.height } : null;
  };
  const form = document.querySelector("#f-describe"), row = document.querySelector(".col-toggles");
  const frame = form.querySelector(".f-describe-box"), text = form.querySelector("textarea");
  const style = getComputedStyle(frame), edge = (side) => parseFloat(style[`border${side}Width`]) + parseFloat(style[`padding${side}`]);
  const pad = (side) => parseFloat(getComputedStyle(text)[`padding${side}`]);
  return {
    main: box(main), form: box(form), fit: form.dataset.fit,
    // The bordered box, what it holds, and the room inside its border and padding.
    box: box(frame), holds: [...frame.children].map((el) => el.tagName), inner: { left: box(frame).left + edge("Left"), right: box(frame).right - edge("Right") },
    // The text area: `room` is the width its lines have with no scrollbar, `shown` the height that shows, `whole` the height of all of it.
    text: { ...box(text), inset: [pad("Left"), pad("Right")], room: text.offsetWidth - pad("Left") - pad("Right"), across: text.clientWidth, shown: text.clientHeight, whole: text.scrollHeight },
    write: box(form.querySelector('[data-f="new-issue"]')), draft: box(form.querySelector("#f-describe-go")),
    hint: box(form.querySelector("kbd")),
    row: box(row), switches: [...row.querySelectorAll('[role="switch"]')].map(box).filter(Boolean), pick: box(row.querySelector("[data-col-menu]")),
  };
}"""

# The shadow under the box and under "Draft issue", once the main panel has risen into place and a hovered or pressed
# button has settled: neither is where it will be drawn while it is still moving. A shadow is no part of
# an element's box, so `under` is what each pixel row of the shadow lands on, at the element's middle: the form
# when the shadow is drawn there, and whatever else is painted over it when it is not. Chromium looks at the
# 1px square that starts at the point it is asked about, so the points are at the top of each row.
SHADOWS = """async () => {
  const form = document.querySelector("#f-describe"), row = document.querySelector(".col-toggles");
  const parts = { box: form.querySelector(".f-describe-box"), draft: form.querySelector("#f-describe-go") };
  await new Promise((done) => requestAnimationFrame(() => requestAnimationFrame(done)));
  const moves = Object.values(parts);
  for (let el = form; el; el = el.parentElement) moves.push(el);
  await Promise.all(moves.flatMap((el) => el.getAnimations().map((moving) => moving.finished)));
  const shown = [...row.querySelectorAll('[role="switch"], [data-col-menu]')].find((el) => el.offsetParent);
  const all = { form: form.getBoundingClientRect().bottom, first: shown.getBoundingClientRect().top, board: document.querySelector(".board").getBoundingClientRect().top };
  for (const [name, el] of Object.entries(parts)) {
    const b = el.getBoundingClientRect(), depth = parseFloat(getComputedStyle(el).boxShadow.match(/(-?[\\d.]+)px -?[\\d.]+px -?[\\d.]+px$/)[1]);
    const under = [];
    for (let line = 0; line < depth; line++) {
      const hit = document.elementFromPoint((b.left + b.right) / 2, b.bottom + line);
      under.push(form.contains(hit) ? "form" : row.contains(hit) ? "switches" : hit ? hit.tagName : "nothing");
    }
    all[name] = { bottom: b.bottom, depth, under };
  }
  return all;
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


def open_board(browser, optional_columns=False, hidden=(), scheme="light", drawer=True, css=""):
    """The app on its one project's Board tab, with the item panel open beside it unless `drawer` is off."""
    page = browser.new_page(viewport={"width": 1500, "height": 700}, color_scheme=scheme)
    page.errors = []
    page.on("pageerror", lambda e: page.errors.append(str(e)))
    page.add_init_script(f"const OPTIONAL_COLUMNS = {json.dumps(optional_columns)}, HIDDEN = {json.dumps(list(hidden))};{BRIDGE}")
    page.goto((UI / "index.html").as_uri())
    page.wait_for_selector(".col-toggles .col-toggle.t-backlog")   # the board and the backlog have both loaded
    if css:
        page.add_style_tag(content=css)
    if drawer:
        page.click('.f-card[data-item="1"]')
        page.wait_for_selector("#view-factory.has-drawer #f-drawer:not([hidden])")
        page.mouse.move(2, 2)   # off the board: a button under the pointer lifts by a pixel
    return page


def measure(page, width=0, text=None):
    """Lay the top of the board out in a main panel `width` wide, with `text` typed into the box when one is given."""
    if text is not None:
        page.fill("#f-describe-input", text)
    return page.evaluate(MEASURE, width)


def rows(top):
    """Where the buttons are: 1 is beside the box, on its right, 2 is on a row of their own under it."""
    return 1 if top["write"]["top"] < top["box"]["bottom"] else 2


def place(top):
    """Where the buttons are from the top left corner of the form, which is also the box's."""
    return [(round(top[b]["left"] - top["form"]["left"], 1), round(top[b]["top"] - top["form"]["top"], 1)) for b in ("write", "draft")]


def assert_describe_is_tidy(top, width):
    form, box, text, write, draft, inner = top["form"], top["box"], top["text"], top["write"], top["draft"], top["inner"]
    assert top["holds"] == ["TEXTAREA"], (width, top)   # the bordered box holds the text and nothing else
    assert write["top"] == draft["top"] and write["right"] <= draft["left"], (width, top)   # side by side, never one above the other
    assert top["main"]["left"] <= form["left"] and form["right"] <= top["main"]["right"], (width, top)
    # The box starts the row and the buttons end it.
    assert box["left"] == pytest.approx(form["left"], abs=0.5) and box["top"] == pytest.approx(form["top"], abs=0.5), (width, top)
    assert draft["right"] == pytest.approx(form["right"], abs=0.5), (width, top)
    # The text fills the box from edge to edge, so its scrollbar is at the box's right edge, and is inset the same on both sides.
    assert text["left"] == pytest.approx(inner["left"], abs=0.5) and text["right"] == pytest.approx(inner["right"], abs=0.5), (width, top)
    assert text["top"] > box["top"] and text["bottom"] < box["bottom"], (width, top)
    assert text["inset"][0] == text["inset"][1] > 0, (width, top)
    if rows(top) == 1:   # outside the box, on its right, centred on its first line however tall it is
        assert box["right"] < write["left"] and text["room"] >= TEXT_MIN, (width, top)
        for button in (write, draft):
            assert (button["top"] + button["bottom"]) / 2 == pytest.approx(box["top"] + ONE_LINE / 2, abs=0.5), (width, top)
    else:   # the box has the whole first row, and the buttons are on the right of the second
        assert box["bottom"] < write["top"] and not top["hint"], (width, top)
        assert box["right"] == pytest.approx(form["right"], abs=0.5), (width, top)


def assert_toggles_are_one_row(top, width, columns):
    shown = top["switches"] or [top["pick"]]
    assert not (top["switches"] and top["pick"]), (width, top)            # the switches or the one control, never both
    assert len(top["switches"]) in (0, len(columns)), (width, top)
    assert len({part["top"] for part in shown}) == 1, (width, top)
    for left, right in zip(shown, shown[1:]):
        assert left["right"] <= right["left"] + 0.5, (width, top)
    assert top["row"]["left"] <= shown[0]["left"] and shown[-1]["right"] <= top["row"]["right"] <= top["main"]["right"], (width, top)


@pytest.mark.parametrize("scheme", ["light", "dark"])
def test_the_buttons_are_outside_the_box_beside_it_or_on_a_row_under_it(browser, scheme):
    page = open_board(browser, scheme=scheme)
    tops = {w: measure(page, w) for w in WIDTHS}
    for width, top in tops.items():
        assert_describe_is_tidy(top, width)
        assert not top["hint"], (width, top)   # the item panel is open
        assert top["box"]["height"] == pytest.approx(ONE_LINE, abs=0.1), (width, top)   # the placeholder is one line at every width
    # The width decides, not the item panel being open: beside the box while the text keeps a usable width there.
    assert [rows(tops[w]) for w in (1100, 900, 690, 640, 520)] == [1] * 5 and [rows(tops[w]) for w in (400, 340, 300, 260)] == [2] * 4
    for width, top in tops.items():
        beside = top["form"]["width"] - top["write"]["width"] - top["draft"]["width"] - 20 - (top["box"]["width"] - top["text"]["room"])
        assert rows(top) == (1 if beside >= TEXT_MIN else 2), (width, top)
    # The box, and not the form around it and the buttons, has the border, the background and the shadow.
    look = page.evaluate("""() => ["#f-describe", ".f-describe-box", "#f-describe-input"].map((s) => { const c = getComputedStyle(document.querySelector(s));
      return [c.borderTopWidth, c.boxShadow === "none", c.backgroundColor === "rgba(0, 0, 0, 0)"]; })""")
    assert look == [["0px", True, True], ["2px", False, False], ["0px", True, True]]
    assert page.errors == []
    page.close()


@pytest.mark.parametrize("scheme", ["light", "dark"])
@pytest.mark.parametrize("drawer", [True, False], ids=["item panel open", "item panel closed"])
def test_the_box_grows_downward_to_six_lines_and_the_buttons_stay_where_they_were(browser, scheme, drawer):
    page = open_board(browser, scheme=scheme, drawer=drawer)
    for width in WIDTHS:
        tops = {name: measure(page, width, text) for name, text in TEXTS.items()}
        empty, one, capped = tops.values()
        for top in tops.values():
            assert_describe_is_tidy(top, width)
        # Typing never moves the buttons to another row, nor sideways.
        assert len({rows(top) for top in tops.values()}) == 1 and len({top["fit"] for top in tops.values()}) == 1, (width, tops)
        assert len({(top["write"]["left"], top["draft"]["left"]) for top in tops.values()}) == 1, (width, tops)
        # Nothing or one line is one line tall. Past the cap exactly 6 whole lines show, and the rest scrolls.
        assert [top["box"]["height"] for top in (empty, one)] == pytest.approx([ONE_LINE] * 2, abs=0.1), (width, tops)
        assert empty["text"]["shown"] == one["text"]["shown"] == LINE and one["text"]["whole"] == LINE, (width, tops)
        assert capped["text"]["shown"] == CAP * LINE and capped["text"]["whole"] > capped["text"]["shown"], (width, tops)
        assert capped["box"]["height"] == pytest.approx(ONE_LINE + (CAP - 1) * LINE, abs=0.1), (width, tops)
        if rows(empty) == 1:   # beside the box: exactly where they were, level with the first line
            assert place(empty) == place(one) == place(capped), (width, tops)
            assert capped["write"]["bottom"] < capped["box"]["bottom"] - 3 * LINE, (width, tops)
        else:   # under the box: as far under it as they were
            assert len({round(top["write"]["top"] - top["box"]["bottom"], 1) for top in tops.values()}) == 1, (width, tops)
    # Fewer lines than the cap are all shown, and clearing the box brings it back to one line.
    some = measure(page, 690, "one\ntwo\nthree")
    assert some["text"]["shown"] == some["text"]["whole"] == 3 * LINE and rows(some) == 1
    assert measure(page, 690, "")["box"]["height"] == pytest.approx(ONE_LINE, abs=0.1)
    assert page.errors == []
    page.close()


def test_what_is_typed_never_decides_where_the_buttons_are_even_with_a_scrollbar(browser):
    """Playwright hides scrollbars. In the app a text past the cap brings one, which takes 10px of the text's width."""
    chromium = browser.browser_type.launch(ignore_default_args=["--hide-scrollbars"])
    try:
        page = open_board(chromium)
        sweep = list(range(560, 380, -4))   # across the width where the buttons go under the box
        fits = {}
        for name in ("empty", "past the cap"):
            page.fill("#f-describe-input", TEXTS[name])
            measure(page, 700)
            fits[name] = [(top["fit"], rows(top)) for top in (measure(page, w) for w in sweep)]
        assert fits["empty"] == fits["past the cap"]
        assert {r for _, r in fits["empty"]} == {1, 2} and fits["empty"] == sorted(fits["empty"])   # one switch, from beside to under
        capped = measure(page, 690, LONG)
        assert capped["text"]["across"] < capped["text"]["width"] - 5   # there is a scrollbar, and it is where the text ends:
        assert_describe_is_tidy(capped, 690)                             # at the box's right edge
        assert capped["text"]["shown"] == CAP * LINE
        assert page.errors == []
        page.close()
    finally:
        chromium.close()


def test_buttons_as_wide_as_on_macos_are_beside_the_box_down_to_520px_and_under_it_from_460px(browser):
    page = open_board(browser, css=MAC_BUTTONS)
    tops = {w: measure(page, w) for w in WIDTHS}
    for width, top in tops.items():
        assert_describe_is_tidy(top, width)
        assert (top["write"]["width"], top["draft"]["width"]) == (114, 91), (width, top)
        assert top["box"]["height"] == pytest.approx(ONE_LINE, abs=0.1), (width, top)
    assert {w: rows(top) for w, top in tops.items()} == {1100: 1, 900: 1, 690: 1, 640: 1, 520: 1, 460: 2, 400: 2, 340: 2, 300: 2, 260: 2}
    for top in tops.values():   # beside the box the text has what the buttons, the two gaps and the box's own edges leave
        assert rows(top) == 2 or top["text"]["room"] == pytest.approx(top["form"]["width"] - 114 - 91 - 2 * 10 - 2 * (2 + 14), abs=0.5), top
    # Both buttons fit side by side under the box in the narrowest panel as it is.
    assert {w: tops[w]["fit"] for w in (300, 260)} == {300: "2", 260: "2"}
    page.close()


def test_buttons_too_wide_for_the_narrowest_panel_still_share_a_row_under_a_box_drawn_tighter(browser):
    page = open_board(browser, css='.f-describe [data-f="new-issue"] { min-width: 124px; } #f-describe-go { min-width: 101px; }')
    tops = {w: measure(page, w) for w in (300, 260)}
    for width, top in tops.items():
        assert_describe_is_tidy(top, width)
        assert rows(top) == 2, (width, top)
    # Only the narrowest panel draws it tighter: smaller side margins, and less between the buttons.
    assert {w: top["fit"] for w, top in tops.items()} == {300: "2", 260: "3"}
    assert tops[260]["form"]["left"] - tops[260]["main"]["left"] < tops[300]["form"]["left"] - tops[300]["main"]["left"]
    assert tops[260]["draft"]["left"] - tops[260]["write"]["right"] < tops[300]["draft"]["left"] - tops[300]["write"]["right"]
    page.close()


def assert_shadows_show(look, width):
    """Both shadows are drawn inside the form, on the form: nothing after it can be painted over them."""
    for part in ("box", "draft"):
        assert look[part]["under"] == ["form"] * look[part]["depth"], (width, part, look)
        assert look[part]["bottom"] + look[part]["depth"] <= look["form"] + 0.01, (width, part, look)


@pytest.mark.parametrize("scheme", ["light", "dark"])
@pytest.mark.parametrize("drawer", [True, False], ids=["item panel open", "item panel closed"])
def test_nothing_covers_the_shadow_under_the_box_or_under_draft_issue(browser, scheme, drawer):
    page = open_board(browser, scheme=scheme, drawer=drawer, css=MAC_BUTTONS)
    under = {}
    for width in (900, 640, 460, 400, 340, 300, 260):
        top = measure(page, width)
        under[width] = rows(top)
        rest = page.evaluate(SHADOWS)
        assert (rest["box"]["depth"], rest["draft"]["depth"]) == (SHADOW, SHADOW), (width, rest)
        assert_shadows_show(rest, width)
        # The lowest of the two has exactly its shadow's room, and what is below is where it was: the switches 8px under it, then the board.
        lowest = rest["box" if rows(top) == 1 else "draft"]["bottom"]
        assert lowest == max(rest["box"]["bottom"], rest["draft"]["bottom"]), (width, rest)
        assert rest["form"] == pytest.approx(lowest + SHADOW, abs=0.01), (width, rest)
        assert rest["first"] == pytest.approx(lowest + SWITCHES_BELOW, abs=0.01), (width, rest)
        assert rest["board"] == pytest.approx(lowest + BOARD_BELOW, abs=0.01), (width, rest)
        # Under the pointer the button lifts by a pixel over a deeper shadow, and pressed it sinks into a shallower one: the shadow ends where it did.
        page.hover("#f-describe-go")
        hovered = page.evaluate(SHADOWS)
        page.mouse.down()
        pressed = page.evaluate(SHADOWS)
        page.mouse.up()       # the box is empty, so there is nothing to draft
        page.mouse.move(2, 2)
        assert (hovered["draft"]["depth"], pressed["draft"]["depth"]) == (SHADOW + 1, SHADOW - 2), (width, hovered, pressed)
        for look in (hovered, pressed):
            assert look["draft"]["bottom"] + look["draft"]["depth"] == pytest.approx(rest["draft"]["bottom"] + SHADOW, abs=0.01), (width, look)
            assert_shadows_show(look, width)
            assert (look["form"], look["first"], look["board"]) == (rest["form"], rest["first"], rest["board"]), (width, look)
    assert under == {900: 1, 640: 1, 460: 2, 400: 2, 340: 2, 300: 2, 260: 2}   # the box is the lowest at the first two, "Draft issue" at the rest
    # A box grown to its 6 lines beside the buttons is still the lowest, with its shadow showing.
    measure(page, 640, LONG)
    tall = page.evaluate(SHADOWS)
    assert tall["box"]["bottom"] > tall["draft"]["bottom"] + 3 * LINE and tall["form"] == pytest.approx(tall["box"]["bottom"] + SHADOW, abs=0.01), tall
    assert_shadows_show(tall, 640)
    assert page.evaluate("window.drafted") == [] and page.errors == []
    page.close()


def test_with_the_item_panel_closed_the_hint_shows_and_goes_before_the_buttons_do(browser):
    page = open_board(browser, drawer=False)
    for width in (0, 900, 620):   # as the window lays it out, then down to about the narrowest the panel gets with nothing beside it
        top = measure(page, width)
        assert_describe_is_tidy(top, width)
        assert rows(top) == 1 and top["hint"] and len(top["switches"]) == 5 and not top["pick"], (width, top)
    styles = page.evaluate("""() => {
      const form = getComputedStyle(document.querySelector("#f-describe")), acts = getComputedStyle(document.querySelector(".f-describe-acts"));
      const row = getComputedStyle(document.querySelector(".col-toggles"));
      return [form.flexWrap, form.marginLeft, form.marginRight, form.paddingLeft, form.paddingRight, form.columnGap, acts.columnGap, row.columnGap, row.paddingLeft];
    }""")
    assert styles == ["nowrap", "16px", "16px", "0px", "0px", "10px", "10px", "2px", "16px"]
    # Too narrow for the hint and 180px of text: the hint goes first, and the buttons are still beside the box.
    tight = next(top for top in (measure(page, w) for w in range(600, 380, -10)) if not top["hint"])
    assert rows(tight) == 1 and tight["fit"] == "1" and tight["text"]["room"] >= TEXT_MIN
    assert_describe_is_tidy(tight, "tight")
    page.close()


def test_a_placeholder_that_fits_on_one_line_is_picked_for_the_width(browser):
    page = open_board(browser, drawer=False)
    said = {}
    for width in WIDTHS + WIDTHS[::-1]:   # narrowing, then widening again
        top = measure(page, width)
        assert top["text"]["shown"] == top["text"]["whole"] == LINE, (width, top)
        said.setdefault(width, []).append(page.get_attribute("#f-describe-input", "placeholder"))
    assert all(a == b for a, b in said.values()), said   # the width decides, whichever side it is reached from
    whole = "Describe what you want built or fixed, in your own words…"
    assert said[1100][0] == said[900][0] == whole
    for (hint,) in map(set, said.values()):   # shorter ones are the start of the whole one
        assert hint == whole or (hint.endswith("…") and whole.startswith(hint[:-1])), said
    assert len({hint for hint, _ in said.values()}) > 1
    assert page.get_by_role("textbox", name=whole).count() == 1   # and it is still what names the box
    page.close()


@pytest.mark.parametrize("scheme", ["light", "dark"])
def test_the_accent_border_shows_while_the_text_has_the_keyboard(browser, scheme):
    page = open_board(browser, scheme=scheme, drawer=False)
    look = """() => { const c = getComputedStyle(document.querySelector(".f-describe-box")); return [c.borderTopColor, c.boxShadow]; }"""
    settled = "(was) => { const c = getComputedStyle(document.querySelector('.f-describe-box')); return c.borderTopColor === was[0] && c.boxShadow === was[1]; }"
    accent = page.evaluate("""() => { const probe = document.createElement("i"); probe.style.color = "var(--accent)"; document.body.append(probe);
      const color = getComputedStyle(probe).color; probe.remove(); return color; }""")
    plain = page.evaluate(look)
    assert plain[0] != accent
    page.focus("#f-describe-input")
    page.wait_for_function(f"(accent) => getComputedStyle(document.querySelector('.f-describe-box')).borderTopColor === accent", arg=accent)
    assert page.evaluate(look)[1] != plain[1]
    # A button having the keyboard is not the text having it.
    page.focus("#f-describe-go")
    page.wait_for_function(settled, arg=plain)
    # A click on the box's own padding, beside the text, lands in the text.
    top = measure(page)
    page.mouse.click(top["box"]["left"] + 30, top["box"]["top"] + 5)
    assert page.evaluate("document.activeElement.id") == "f-describe-input"
    page.wait_for_function(f"(accent) => getComputedStyle(document.querySelector('.f-describe-box')).borderTopColor === accent", arg=accent)
    assert page.errors == []
    page.close()


def test_drafting_from_the_box_works_as_before(browser):
    page = open_board(browser, drawer=False)
    measure(page, 690)
    modal, text = page.locator("#f-issue-modal"), page.locator("#f-describe-input")
    drafted = lambda: page.evaluate("window.drafted")
    assert page.evaluate("document.querySelector('#f-describe-go').form.id") == "f-describe"   # still the form's submit button

    # ⌘N puts the keyboard in the box; Shift+Enter adds a line and Enter drafts.
    page.keyboard.press("Meta+n")
    page.wait_for_function("document.activeElement.id === 'f-describe-input'")
    page.keyboard.type("Remember the open tab")
    page.keyboard.press("Shift+Enter")
    page.keyboard.type("and come back to it")
    assert drafted() == [] and measure(page)["text"]["shown"] == 2 * LINE
    page.keyboard.press("Enter")
    modal.wait_for(state="visible")
    assert drafted() == ["Remember the open tab\nand come back to it"]
    assert page.input_value("#f-issue-name") == "Drafted" and page.input_value("#f-issue-body") == drafted()[0]
    page.keyboard.press("Escape")
    modal.wait_for(state="hidden")

    # What was typed is still there after the board is read again, and the button drafts it too.
    reads = page.evaluate("window.reads")
    page.click('[data-f="sync"]')
    page.wait_for_function("(reads) => window.reads > reads", arg=reads)
    assert text.input_value() == drafted()[0] and measure(page)["text"]["shown"] == 2 * LINE
    page.click("#f-describe-go")
    modal.wait_for(state="visible")
    assert len(drafted()) == 2

    # Filing the issue empties the box, which is one line again.
    page.click("#f-issue-submit")
    modal.wait_for(state="hidden")
    assert text.input_value() == ""
    top = measure(page)
    assert top["box"]["height"] == pytest.approx(ONE_LINE, abs=0.1) and top["text"]["shown"] == LINE

    # "Write it myself" opens the same form with nothing drafted.
    page.click('#f-describe [data-f="new-issue"]')
    modal.wait_for(state="visible")
    assert len(drafted()) == 2 and page.input_value("#f-issue-name") == "" and page.input_value("#f-issue-body") == ""
    assert page.errors == []
    page.close()


@pytest.mark.parametrize("scheme", ["light", "dark"])
@pytest.mark.parametrize("columns", [FIVE, SEVEN], ids=["5 columns", "7 columns"])
def test_the_column_switches_stay_on_one_row_and_fold_into_one_control(browser, scheme, columns):
    page = open_board(browser, optional_columns=columns is SEVEN, scheme=scheme)
    tops = {w: measure(page, w) for w in WIDTHS}
    for width, top in tops.items():
        assert_toggles_are_one_row(top, width, columns)
        assert top["row"]["height"] == tops[900]["row"]["height"], (width, top)
    assert tops[900]["switches"] and tops[260]["pick"]
    # Once folded they stay folded at every narrower width.
    folded = [bool(tops[w]["pick"]) for w in WIDTHS]
    assert folded == sorted(folded)
    # The same width gives the same answer whichever side it is reached from, so nothing flickers while the panel's edge is dragged.
    sweep = list(range(700, 250, -18))
    narrowing = [bool(measure(page, w)["pick"]) for w in sweep]
    widening = [bool(measure(page, w)["pick"]) for w in reversed(sweep)]
    assert narrowing == widening[::-1] and narrowing == sorted(narrowing) and {False, True} == set(narrowing)

    measure(page, 900)
    assert page.locator(".col-toggles [role=switch]").all_inner_texts() == columns
    assert page.locator(".col-pick .menu").is_hidden()
    assert page.errors == []
    page.close()


def test_every_column_can_be_hidden_and_shown_from_the_columns_menu(browser):
    page = open_board(browser, optional_columns=True)
    measure(page, 300)
    pick, menu, entries = page.locator("[data-col-menu]"), page.locator(".col-pick .menu"), page.locator(".col-pick .menu [role=menuitemcheckbox]")
    shown = lambda: page.evaluate("[...document.querySelectorAll('.board .col')].map((col) => col.className.replace('col c-', ''))")
    keys = ["backlog", "plans", "queued", "working", "review", "attention", "done"]
    assert pick.inner_text() == "Columns" and pick.get_attribute("aria-expanded") == "false" and menu.is_hidden()
    assert shown() == keys

    pick.click()
    assert menu.is_visible() and pick.get_attribute("aria-expanded") == "true"
    assert entries.all_inner_texts() == SEVEN
    assert entries.evaluate_all("(all) => all.map((entry) => entry.getAttribute('aria-checked'))") == ["true"] * 7
    # Each entry carries its column's colour mark, the same one as the column's head.
    marks = "(all) => all.map((el) => { const mark = getComputedStyle(el.querySelector('.mark')); return mark.backgroundColor + mark.boxShadow; })"
    assert len(set(entries.evaluate_all(marks))) == 7
    for name, key in zip(SEVEN, keys):   # the menu stays open, so one after another goes
        page.get_by_role("menuitemcheckbox", name=name, exact=True).click()
        assert menu.is_visible() and key not in shown()
        assert page.get_by_role("menuitemcheckbox", name=name, exact=True).get_attribute("aria-checked") == "false"
    assert shown() == [] and page.locator(".board-empty").is_visible()
    assert pick.inner_text() == "Columns · 7 hidden"
    assert page.evaluate("window.saved").pop() == ["hidden_columns", keys]   # remembered the way the switches' changes are
    for name in SEVEN[:-1]:
        page.get_by_role("menuitemcheckbox", name=name, exact=True).click()
    assert shown() == keys[:-1] and pick.inner_text() == "Columns · 1 hidden"
    assert page.evaluate("window.saved").pop() == ["hidden_columns", ["done"]]
    top = measure(page, 300)
    assert_toggles_are_one_row(top, 300, SEVEN)
    assert menu.is_visible()   # still open: nothing but a click elsewhere, Escape or the switches coming back closes it

    # A click anywhere else closes it.
    page.click("#f-title")
    assert menu.is_hidden() and pick.get_attribute("aria-expanded") == "false"

    # Widening the panel brings the switches back, in the state the menu left them; they work as before.
    pick.click()
    top = measure(page, 900)
    assert len(top["switches"]) == 7 and not top["pick"] and menu.is_hidden()
    switches = page.locator(".col-toggles [role=switch]")
    assert switches.evaluate_all("(all) => all.map((s) => s.getAttribute('aria-checked'))") == ["true"] * 6 + ["false"]
    page.get_by_role("switch", name="Done").click()
    assert shown() == keys and page.evaluate("window.saved").pop() == ["hidden_columns", []]
    assert measure(page, 300)["pick"] and pick.inner_text() == "Columns" and menu.is_hidden()
    assert page.errors == []
    page.close()


def test_the_columns_menu_works_from_the_keyboard_and_remembers_what_was_hidden(browser):
    page = open_board(browser, hidden=["working"])   # switched off the last time the app ran
    measure(page, 300)
    pick, menu = page.locator("[data-col-menu]"), page.locator(".col-pick .menu")
    focused = lambda: page.evaluate("document.activeElement.textContent.trim()")
    assert pick.inner_text() == "Columns · 1 hidden" and page.locator(".board .c-working").count() == 0
    assert page.get_by_role("button", name="Columns · 1 hidden").count() == 1

    pick.focus()
    page.keyboard.press("Enter")
    assert menu.is_visible() and focused() == "Backlog"
    page.keyboard.press("ArrowDown")
    page.keyboard.press("ArrowDown")
    assert focused() == "Working"
    assert page.get_by_role("menuitemcheckbox", name="Working", checked=False).count() == 1
    page.keyboard.press("Space")   # the board is repainted under it; the keyboard stays on the entry
    assert menu.is_visible() and focused() == "Working" and page.locator(".board .c-working").count() == 1
    assert page.get_by_role("menuitemcheckbox", name="Working", checked=True).count() == 1
    page.keyboard.press("ArrowUp")
    page.keyboard.press("ArrowUp")
    page.keyboard.press("ArrowUp")
    assert focused() == "Done"   # the arrows wrap around
    page.keyboard.press("Enter")
    assert menu.is_visible() and focused() == "Done" and page.locator(".board .c-done").count() == 0
    page.keyboard.press("Escape")
    assert menu.is_hidden() and focused() == "Columns · 1 hidden"
    assert page.locator("#view-factory.has-drawer").count() == 1   # Escape closed the menu, not the item panel
    assert page.evaluate("window.saved") == [["hidden_columns", []], ["hidden_columns", ["done"]]]
    assert page.errors == []
    page.close()
