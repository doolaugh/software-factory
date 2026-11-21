"""The top of the Board tab in a narrow main panel: the "describe a task" box and the column switches.
The real index.html, styles.css, app.js and factory.js, laid out in a headless Chromium with the
Python side stubbed. Skipped where Playwright has no browser to run."""

import json
from pathlib import Path

import pytest

sync_api = pytest.importorskip("playwright.sync_api")

UI = Path(__file__).parent.parent / "desktop" / "ui"
WIDTHS = [900, 640, 520, 460, 400, 340, 300, 260]   # the main panel; 260px is the narrowest it gets (--board-min)
TEXT_MIN = 180                                      # the text the box keeps beside its buttons
FIVE = ["Backlog", "Queued", "Working", "In review", "Done"]
SEVEN = ["Backlog", "Plans", "Queued", "Working", "In review", "Needs attention", "Done"]
# The two buttons as wide as the issue measured them in the app on macOS; the fonts here are narrower.
MAC_BUTTONS = '.f-describe [data-f="new-issue"] { min-width: 114px; } #f-describe-go { min-width: 91px; }'

# What app.js and factory.js ask the Python side for (window.pywebview.api); anything else answers {}.
BRIDGE = """
const item = (id, status, more = {}) => ({ item_id: id, title: `Item ${id}`, status, kind: "task", blocked_by: [], plan_issues: [],
                                           priority: 3, attempts: 0, created_at: 1700000000, updated_at: 1700000000, events: [], ...more });
const items = [item("1", "READY"), item("2", "RUNNING", { phase: "coding", claimed_at: 1700000000 }), item("3", "IN_REVIEW", { pr_number: 9 }), item("4", "DONE")];
if (OPTIONAL_COLUMNS) items.push(item("5", "PLANNED", { kind: "prd" }), item("6", "FAILED"));
const project = { id: "demo", repo_url: "https://github.com/acme/demo", tracker_type: "github", trigger_label: "agent", max_agents: 2,
                  busy: 1, paused: false, has_backlog: true, counts: { READY: 1, IN_REVIEW: 1, FAILED: 0 } };
window.saved = [];
const backend = {
  get_settings: async () => ({ arn: "arn:aws:bedrock-agentcore:us-east-1:1:runtime/demo", region: "us-east-1", ui: { hidden_columns: HIDDEN } }),
  list_sessions: async () => [], recent_repos: async () => [],
  check_connection: async () => ({ account: "1", runtime: { status: "READY" } }),
  factory_overview: async () => ({ connected: true, paused: false, projects: [project], working: [], needs: [] }),
  factory_board: async () => ({ items, hidden_done: 0 }),
  factory_backlog: async () => ({ supported: true, issues: [{ id: "7", title: "For later" }] }),
  factory_item: async (pid, id) => ({ ...items.find((i) => i.item_id === id), deps: [], deps_detail: [], plan_detail: [], plan: [], artifacts: [] }),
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
  const style = getComputedStyle(form), edge = (side) => parseFloat(style[`border${side}Width`]) + parseFloat(style[`padding${side}`]);
  return {
    main: box(main), form: box(form), inner: { left: box(form).left + edge("Left"), right: box(form).right - edge("Right") },
    text: box(form.querySelector("textarea")), write: box(form.querySelector('[data-f="new-issue"]')), draft: box(form.querySelector("#f-describe-go")),
    hint: box(form.querySelector("kbd")),
    row: box(row), switches: [...row.querySelectorAll('[role="switch"]')].map(box).filter(Boolean), pick: box(row.querySelector("[data-col-menu]")),
  };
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
    return page


def measure(page, width=0):
    return page.evaluate(MEASURE, width)


def rows(top):
    """How the describe box is laid out: 1 is everything on one row, 2 is the text above both buttons."""
    return 1 if top["write"]["top"] < top["text"]["bottom"] else 2


def assert_describe_is_tidy(top, width):
    text, write, draft, inner = top["text"], top["write"], top["draft"], top["inner"]
    assert write["top"] == draft["top"] and write["right"] <= draft["left"], (width, top)   # side by side, never one above the other
    for part in (text, write, draft):
        assert inner["left"] - 0.5 <= part["left"] and part["right"] <= inner["right"] + 0.5, (width, top)
    assert top["form"]["right"] <= top["main"]["right"] and top["form"]["left"] >= top["main"]["left"], (width, top)
    if rows(top) == 1:
        assert text["right"] <= write["left"] and text["width"] >= TEXT_MIN, (width, top)
    else:   # the text has the whole first row, and the buttons are on the right of the second
        assert text["bottom"] <= write["top"] and not top["hint"], (width, top)
        assert text["left"] == pytest.approx(inner["left"], abs=0.5) and text["right"] == pytest.approx(inner["right"], abs=0.5), (width, top)
        assert draft["right"] == pytest.approx(inner["right"], abs=0.5), (width, top)


def assert_toggles_are_one_row(top, width, columns):
    shown = top["switches"] or [top["pick"]]
    assert not (top["switches"] and top["pick"]), (width, top)            # the switches or the one control, never both
    assert len(top["switches"]) in (0, len(columns)), (width, top)
    assert len({part["top"] for part in shown}) == 1, (width, top)
    for left, right in zip(shown, shown[1:]):
        assert left["right"] <= right["left"] + 0.5, (width, top)
    assert top["row"]["left"] <= shown[0]["left"] and shown[-1]["right"] <= top["row"]["right"] <= top["main"]["right"], (width, top)


@pytest.mark.parametrize("scheme", ["light", "dark"])
def test_the_describe_box_is_one_row_or_the_text_above_both_buttons(browser, scheme):
    page = open_board(browser, scheme=scheme)
    tops = {w: measure(page, w) for w in WIDTHS}
    for width, top in tops.items():
        assert_describe_is_tidy(top, width)
        assert not top["hint"], (width, top)   # the item panel is open
    # Only two heights, one per layout: the box never has a third row.
    assert {top["form"]["height"] for top in tops.values() if rows(top) == 1} == {tops[900]["form"]["height"]}
    assert {top["form"]["height"] for top in tops.values() if rows(top) == 2} == {tops[260]["form"]["height"]}
    # The width decides, not the item panel being open: one row while the text keeps a usable width beside the buttons.
    assert [rows(tops[w]) for w in (900, 640, 520)] == [1, 1, 1] and [rows(tops[w]) for w in (340, 300, 260)] == [2, 2, 2]
    for top in tops.values():
        beside = top["inner"]["right"] - top["inner"]["left"] - top["write"]["width"] - top["draft"]["width"] - 20
        assert rows(top) == (1 if beside >= TEXT_MIN else 2), top

    # The text area grows with what is typed in both layouts.
    for width in (640, 300):
        before = measure(page, width)
        page.fill("#f-describe-input", "one\ntwo\nthree")
        after = measure(page, width)
        assert rows(after) == rows(before) and after["text"]["height"] > before["text"]["height"] * 2, (width, before, after)
        assert_describe_is_tidy(after, width)
        page.fill("#f-describe-input", "")
    assert page.errors == []
    page.close()


def test_buttons_as_wide_as_on_macos_still_share_a_row_in_the_narrowest_panel(browser):
    page = open_board(browser, css=MAC_BUTTONS)
    tops = {w: measure(page, w) for w in WIDTHS}
    for width, top in tops.items():
        assert_describe_is_tidy(top, width)
        assert (top["write"]["width"], top["draft"]["width"]) == (114, 91), (width, top)
    assert [rows(tops[w]) for w in WIDTHS] == [1, 1, 1, 2, 2, 2, 2, 2]
    assert {top["form"]["height"] for top in tops.values()} == {tops[900]["form"]["height"], tops[260]["form"]["height"]}
    # Only the narrowest panel draws the box tighter: smaller side margins, and less between the buttons.
    fits = {}
    for width in (300, 260):
        measure(page, width)
        fits[width] = page.get_attribute("#f-describe", "data-fit")
    assert fits == {300: "2", 260: "3"}
    assert tops[260]["form"]["left"] - tops[260]["main"]["left"] < tops[300]["form"]["left"] - tops[300]["main"]["left"]
    assert tops[260]["draft"]["left"] - tops[260]["write"]["right"] < tops[300]["draft"]["left"] - tops[300]["write"]["right"]
    page.close()


def test_with_the_item_panel_closed_the_box_and_the_switches_are_as_before(browser):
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
    assert styles == ["nowrap", "16px", "16px", "14px", "8px", "10px", "10px", "2px", "16px"]
    # Too narrow for the hint and 180px of text: the hint goes first, and the box is still one row.
    tight = next(top for top in (measure(page, w) for w in range(600, 380, -10)) if not top["hint"])
    assert rows(tight) == 1 and tight["text"]["width"] >= TEXT_MIN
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
