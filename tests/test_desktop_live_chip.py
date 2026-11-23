"""The "live" chip and icon: a board card's phase chip is a pill like the chips beside it, and the
item panel's Live box keeps its own look. The real index.html, styles.css, app.js and factory.js,
laid out in a headless Chromium with the Python side stubbed. Skipped where Playwright has no
browser to run."""

import json
import time
from pathlib import Path

import pytest

sync_api = pytest.importorskip("playwright.sync_api")

UI = Path(__file__).parent.parent / "desktop" / "ui"
PILL = {"direction": "row", "padding": "1px 7px", "radius": "999px"}

# What app.js and factory.js ask the Python side for (window.pywebview.api); anything else answers {}.
# Item 2 is being worked on for the second time, and item 3 merges on its own once it can.
BRIDGE = """
const item = (id, status, more = {}) => ({ item_id: id, title: `Item ${id}`, status, kind: "task", blocked_by: [], plan_issues: [],
                                           priority: 3, attempts: 0, created_at: NOW - 900, updated_at: NOW - 300, events: [], ...more });
const items = [item("1", "READY"), item("2", "RUNNING", { phase: "coding", claimed_at: NOW - 120, attempts: 2, pr_number: 8 }),
               item("3", "IN_REVIEW", { pr_number: 9, automerge: true }), item("4", "DONE")];
const event = (kind, n) => ({ kind, message: `${kind} happened`, data: null, at: NOW - 60 * n, key: `e${n}`, item_id: "2", title: "Item 2" });
const project = { id: "demo", repo_url: "https://github.com/acme/demo", tracker_type: "github", trigger_label: "agent", max_agents: 2,
                  busy: 1, paused: false, has_backlog: true, counts: { READY: 1, IN_REVIEW: 1, FAILED: 0 } };
const backend = {
  get_settings: async () => ({ arn: "arn:aws:bedrock-agentcore:us-east-1:1:runtime/demo", region: "us-east-1", ui: {} }),
  list_sessions: async () => [], recent_repos: async () => [],
  check_connection: async () => ({ account: "1", runtime: { status: "READY" } }),
  factory_overview: async () => ({ connected: true, paused: false, projects: [project], working: [], needs: [] }),
  factory_board: async () => ({ items, hidden_done: 0 }),
  factory_backlog: async () => ({ supported: true, issues: [{ id: "7", title: "For later" }] }),
  factory_item: async (pid, id) => ({ ...items.find((i) => i.item_id === id), deps: [], deps_detail: [], plan_detail: [], plan: [], artifacts: [] }),
  factory_live: async () => ({ at: NOW - 5, steps: [{ type: "status", text: "Writing code" }, { type: "tool", name: "shell", input: '{"command":"pytest -q"}' },
                                                    { type: "text", text: "The tests pass." }] }),
  factory_activity: async () => [event("phase", 0), event("steered", 1), event("claimed", 2), event("published", 3), event("queued", 4)],
};
window.pywebview = { api: new Proxy(backend, { get: (target, name) => target[name] || (async () => ({})) }) };
"""

# How one element is laid out. `mark` is the dot or icon it starts with and `label` the text after it.
BOX = """(el) => {
  const rect = (r) => ({ left: r.left, right: r.right, top: r.top, bottom: r.bottom, width: r.width, height: r.height, middle: (r.top + r.bottom) / 2 });
  // A card's chip has its text in a span of its own (.f-chip-text), which is what is cut short in a narrow column.
  const style = getComputedStyle(el), text = [...(el.querySelector(".f-chip-text") || el).childNodes].find((n) => n.nodeType === Node.TEXT_NODE && n.textContent.trim());
  const range = document.createRange();
  if (text) range.selectNodeContents(text);
  return {
    ...rect(el.getBoundingClientRect()), display: style.display, direction: style.flexDirection, padding: style.padding, radius: style.borderRadius,
    gap: style.rowGap, size: style.fontSize, background: style.backgroundColor, color: style.color,
    mark: el.firstElementChild ? rect(el.firstElementChild.getBoundingClientRect()) : null,
    label: text ? rect(range.getBoundingClientRect()) : null, lines: text ? range.getClientRects().length : 0,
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


def open_board(browser, scheme="light"):
    """The app on its one project's Board tab."""
    page = browser.new_page(viewport={"width": 1500, "height": 700}, color_scheme=scheme)
    page.errors = []
    page.on("pageerror", lambda e: page.errors.append(str(e)))
    page.add_init_script(f"const NOW = {time.time()};{BRIDGE}")
    page.goto((UI / "index.html").as_uri())
    page.wait_for_selector('.f-card[data-item="2"] .f-chip.live')
    return page


def boxes(page, *selectors):
    """The first element each selector finds, all measured in the same frame: a new card is still sliding into place."""
    return page.evaluate(f"(selectors) => selectors.map((s) => ({BOX})(document.querySelector(s)))", list(selectors))


def assert_is_a_pill(chip, like):
    """Laid out as the plain chip `like` beside it is: one row of the same height, padding and corners."""
    assert {key: chip[key] for key in PILL} == PILL == {key: like[key] for key in PILL}, (chip, like)
    assert chip["height"] == like["height"] and chip["size"] == like["size"], (chip, like)
    assert chip["lines"] == 1, chip


def assert_mark_leads_the_label(chip):
    """The dot or icon sits to the left of the text, on its line and centred on it."""
    mark, label = chip["mark"], chip["label"]
    assert mark["width"] and mark["right"] <= label["left"], chip
    assert abs(mark["middle"] - label["middle"]) <= 1 and abs(mark["middle"] - chip["middle"]) <= 0.5, chip


@pytest.mark.parametrize("scheme", ["light", "dark"])
def test_a_cards_phase_chip_is_a_pill_with_its_dot_beside_the_text(browser, scheme):
    page = open_board(browser, scheme)
    foot = '.f-card[data-item="2"] .f-card-foot'
    live, warn = boxes(page, f"{foot} .f-chip.live", f"{foot} .f-chip.warn")
    assert page.locator(f"{foot} .f-chip.live").inner_text() == "Writing code"
    assert page.locator(f"{foot} .f-chip.warn").inner_text() == "attempt 2"
    assert_is_a_pill(live, warn)
    assert live["height"] < 24 and live["top"] == warn["top"], (live, warn)   # side by side, one line of small text high
    assert_mark_leads_the_label(live)
    assert live["mark"]["width"] == live["mark"]["height"] == 6   # the pulsing dot
    # Still told apart from the chips beside it by its colours, which are the accent's in either scheme.
    assert live["background"] != warn["background"] and live["color"] != warn["color"]
    assert page.errors == []
    page.close()


def test_the_merging_chip_is_a_pill_like_the_pull_request_chip_beside_it(browser):
    page = open_board(browser)
    foot = '.f-card[data-item="3"] .f-card-foot'
    live, pr = boxes(page, f"{foot} .f-chip.live", f"{foot} .f-chip.pr")
    assert page.locator(f"{foot} .f-chip.live").inner_text() == "merging"
    assert_is_a_pill(live, pr)
    assert_mark_leads_the_label(live)
    page.close()


def test_the_status_chip_in_a_see_all_row_is_a_pill(browser):
    page = open_board(browser)
    page.click('[data-see-all="working"]')
    row = '.f-all-row[data-item="2"]'
    page.wait_for_selector(f"{row} .st .f-chip.live")
    live, pr = boxes(page, f"{row} .st .f-chip.live", f"{row} .pr .f-chip.pr")
    assert_is_a_pill(live, pr)
    assert_mark_leads_the_label(live)
    assert page.errors == []
    page.close()


def test_a_live_icon_in_the_activity_feed_is_the_size_of_the_others(browser):
    page = open_board(browser)
    page.click('[data-ftab="activity"]')
    page.wait_for_selector(".f-feed-row .ev-icon.ok")
    (ok,) = boxes(page, ".f-feed .ev-icon.ok")
    lives = page.locator(".f-feed .ev-icon.live").evaluate_all(f"(all) => all.map({BOX})")
    assert len(lives) == 3   # claimed, phase and steered
    for live in lives:
        assert (live["width"], live["height"]) == (22, 22) == (ok["width"], ok["height"]), live
        assert (live["display"], live["padding"], live["radius"]) == ("grid", "0px", "7px") == (ok["display"], ok["padding"], ok["radius"]), live
    page.close()


@pytest.mark.parametrize("scheme", ["light", "dark"])
def test_the_item_panels_live_box_looks_as_before(browser, scheme):
    page = open_board(browser, scheme)
    page.click('.f-card[data-item="2"]')
    page.wait_for_selector("#f-drawer .dr-live .lv.say")
    (live,) = boxes(page, "#f-drawer .dr-live")
    assert [live[key] for key in ("display", "direction", "gap", "padding", "radius", "size")] == ["flex", "column", "5px", "10px 12px", "12px", "12px"]
    subtle = page.evaluate("""() => {
      const probe = document.body.appendChild(document.createElement("i"));
      probe.style.background = "var(--bg-subtle)";
      const colour = getComputedStyle(probe).backgroundColor;
      probe.remove();
      return colour;
    }""")
    assert live["background"] == subtle != "rgba(0, 0, 0, 0)"
    # Its steps are a column, one under the other, as wide as the box lets them be.
    steps = page.locator("#f-drawer .dr-live > .lv").evaluate_all("(all) => all.map((el) => el.getBoundingClientRect()).map((b) => [b.top, b.bottom, b.width])")
    assert len(steps) == 3 and all(above[1] <= below[0] for above, below in zip(steps, steps[1:])), steps
    assert len({width for _, _, width in steps}) == 1 and steps[0][2] == live["width"] - 24, (steps, live)
    assert page.locator("#f-drawer .live-state").inner_text().strip().startswith("Working.")   # the status line above the steps says how fresh they are
    assert page.locator('#f-drawer [class="live"]').count() == 0   # nothing is left with the bare class the chips share
    assert page.errors == []
    page.close()
