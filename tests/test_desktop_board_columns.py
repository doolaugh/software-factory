"""The Board tab's columns are all the same width whatever text their cards hold, and a card's parts
stay inside it. The real index.html, styles.css, app.js and factory.js, laid out in a headless
Chromium with the Python side stubbed. Skipped where Playwright has no browser to run."""

import json
from pathlib import Path

import pytest

pytest.importorskip("playwright.sync_api")

UI = Path(__file__).parent.parent / "desktop" / "ui"
WIDTHS = [1300, 1000, 760]        # the main panel with the item panel closed
DRAWER_WIDTHS = [520, 340, 260]   # with the item panel open; 260px is the narrowest it gets (--board-min)
UNBREAKABLE = 200                 # px: the long words below are all wider than this
SIX = ["backlog", "queued", "working", "review", "attention", "done"]
SEVEN = ["backlog", "plans", "queued", "working", "review", "attention", "done"]

# What the cards say. "long" is the text that used to widen a column: an error and titles with no spaces in them.
TEXTS = {
    "short": {
        "error": "Checks failed",
        "review": "Fix the login page",
        "backlog": "For later",
        "plan": "Billing",
    },
    "long": {
        "error": "ReadTimeoutError: AWSHTTPSConnectionPool(host='bedrock-runtime.us-east-1.amazonaws.com', port=443): Read timed out. (read timeout=60)\nTraceback (most recent call last):",
        "review": "Rename FactoryWorkspaceCheckoutDirectoryResolverConfigurationError everywhere it is raised, caught or logged, and in the docs that mention it too",
        "backlog": "Drop desktop_factory_backlog_refresh_interval_seconds_override from the settings",
        "plan": "Split BillingInvoiceReconciliationSchedulerRegistryFactory into parts",
    },
}

# What app.js and factory.js ask the Python side for (window.pywebview.api); anything else answers {}.
BRIDGE = """
const item = (id, status, more = {}) => ({ item_id: id, title: `Item ${id}`, status, kind: "task", blocked_by: [], plan_issues: [],
                                           priority: 3, attempts: 0, created_at: 1700000000, updated_at: 1700000000, events: [], ...more });
const items = [item("1", "READY"), item("2", "RUNNING", { phase: "coding", claimed_at: 1700000000 }), item("3", "IN_REVIEW", { pr_number: 9 }), item("4", "DONE")];
if (TEXT) {
  items.push(
    item("11", "READY", { blocked_by: ["2", "PLATFORM-10482"] }),
    item("INFRASTRUCTURE-PLATFORM-10483", "READY"),
    item("12", "RUNNING", { phase: "publishing", attempts: 2, claimed_at: 1700000000, conflicted: true, pr_number: 31 }),
    item("13", "IN_REVIEW", { title: TEXT.review, pr_number: 12, conflicted: true, automerge: true, rework_exhausted: true }),
    item("14", "IN_REVIEW", { pr_number: 14, awaiting_approval: true }),
    item("PLATFORM-10482", "FAILED", { title: "Fix the flaky upload", error: TEXT.error }),
    item("16", "FAILED", { error: "Checks failed" }),
  );
  if (PLANS) items.push(item("PLATFORM-10501", "PLANNED", { kind: "prd", title: TEXT.plan, plan_issues: ["21", "22", "23"] }));
}
const issues = [{ id: "7", title: "For later" }];
if (TEXT) issues.push({ id: "8", title: TEXT.backlog }, { id: "PLATFORM-10511", title: TEXT.plan, prd: true });
const project = { id: "demo", repo_url: "https://github.com/acme/demo", tracker_type: "github", trigger_label: "agent", max_agents: 2,
                  busy: 1, paused: false, has_backlog: true, counts: { READY: 1, IN_REVIEW: 1, FAILED: 0 } };
window.asked = [];   // what the In review column's button asked the Python side for, in order
const backend = {
  get_settings: async () => ({ arn: "arn:aws:bedrock-agentcore:us-east-1:1:runtime/demo", region: "us-east-1", ui: {} }),
  list_sessions: async () => [], recent_repos: async () => [],
  check_connection: async () => ({ account: "1", runtime: { status: "READY" } }),
  factory_overview: async () => ({ connected: true, paused: false, projects: [project], working: [], needs: [] }),
  factory_board: async () => ({ items, hidden_done: 0 }),
  factory_backlog: async () => (BACKLOG_ERROR ? { supported: true, issues: [], error: BACKLOG_ERROR } : { supported: true, issues }),
  factory_merge_queue: async () => ({ merged: [], stopped: [] }),
  // "Stop merging" takes every pull request out of the queue. "Merge all" answers when the test says so (window.merged):
  // it merges the two oldest and leaves item 14 in review.
  factory_stop_merge_all: async (pid) => { asked.push(["stop", pid]); for (const i of items) i.automerge = false; return {}; },
  factory_merge_all: (pid, method) => new Promise((done) => {
    asked.push(["merge", pid, method]);
    window.merged = () => {
      for (const id of ["3", "13"]) items.find((i) => i.item_id === id).status = "DONE";
      done({ merged: ["3", "13"], fixing: [], waiting: [], stopped: [] });
    };
  }),
  factory_item: async (pid, id) => ({ ...items.find((i) => i.item_id === id), deps: [], deps_detail: [], plan_detail: [], plan: [], artifacts: [] }),
};
window.pywebview = { api: new Proxy(backend, { get: (target, name) => target[name] || (async () => ({})) }) };
"""

# Set the main panel's width, let the layout settle, and report where the board's columns and their cards are.
MEASURE = """async (width) => {
  const main = document.querySelector("#f-main");
  main.style.flex = "none"; main.style.width = `${width}px`;
  await new Promise((done) => requestAnimationFrame(() => requestAnimationFrame(done)));
  const box = (el) => {
    const b = el.getBoundingClientRect();
    return { left: b.left, right: b.right, top: b.top, bottom: b.bottom, width: b.width, height: b.height };
  };
  // The room inside an element's border and padding.
  const inner = (el) => {
    const b = box(el), s = getComputedStyle(el), edge = (side) => parseFloat(s[`border${side}Width`]) + parseFloat(s[`padding${side}`]);
    return { left: b.left + edge("Left"), right: b.right - edge("Right"), top: b.top + edge("Top"), bottom: b.bottom - edge("Bottom") };
  };
  // A piece of text: its lines, how many of them show, how far right any of them reaches, and its longest unbreakable piece.
  const words = (el) => {
    const range = document.createRange();
    range.selectNodeContents(el);
    const lines = [...range.getClientRects()].filter((r) => r.width), b = box(el);
    const tops = (rects) => new Set(rects.map((r) => Math.round(r.top))).size;
    const probe = document.createElement("span");
    probe.style.cssText = "position: absolute; visibility: hidden; white-space: nowrap; font: inherit";
    el.append(probe);
    const longest = Math.max(...el.textContent.split(/\\s+/).map((word) => { probe.textContent = word; return probe.getBoundingClientRect().width; }));
    probe.remove();
    return { ...b, text: el.textContent, lines: tops(lines), shown: tops(lines.filter((r) => r.top < b.bottom - 1)), reach: Math.max(...lines.map((r) => r.right)),
             longest, across: [el.clientWidth, el.scrollWidth], wrap: getComputedStyle(el).overflowWrap };
  };
  // Something that is one line: `cut` says its text is wider than the room it has, and `how` what is drawn where the text stops.
  // `holds` is what a chip has beside its text: a dot or an icon.
  const label = (el) => {
    const cut = [el, ...el.children].find((part) => part.scrollWidth > part.clientWidth);
    return { ...box(el), text: el.textContent, cut: !!cut, how: cut ? getComputedStyle(cut).textOverflow : "",
             holds: [...el.children].filter((part) => !part.matches(".f-chip-text")).map(box) };
  };
  // A column's action, if it has one: the button, what it is a child of, and the label (with its spinner) inside it.
  const action = (el) => {
    if (!el) return null;
    const range = document.createRange();
    range.selectNodeContents(el);
    return { ...box(el), text: el.textContent, parent: el.parentElement.className, size: getComputedStyle(el).fontSize,
             label: box(range), holds: [...el.children].map(box) };
  };
  const board = document.querySelector(".board"), style = getComputedStyle(board), column = getComputedStyle(board.querySelector(".col"));
  return {
    // The board, the gap between its columns, and the narrowest and widest a column gets (.col's flex-basis and max-width).
    frame: { ...box(board), inner: inner(board), across: [board.clientWidth, board.scrollWidth], gap: parseFloat(style.columnGap),
             narrowest: parseFloat(column.flexBasis), widest: parseFloat(column.maxWidth) },
    columns: [...board.querySelectorAll(".col")].map((col) => ({
      ...box(col), key: [...col.classList].find((name) => name.startsWith("c-")).slice(2),
      head: { ...box(col.querySelector(".col-head")), inner: inner(col.querySelector(".col-head")), holds: [...col.querySelectorAll(".col-head > *")].map(box) },
      body: { ...box(col.querySelector(".col-body")), across: [col.querySelector(".col-body").clientWidth, col.querySelector(".col-body").scrollWidth] },
      act: action(col.querySelector(".col-act")),
      more: { ...box(col.querySelector(".col-more")), size: getComputedStyle(col.querySelector(".col-more")).fontSize },
      empty: col.querySelector(".col-empty") && words(col.querySelector(".col-empty")),
      cards: [...col.querySelectorAll(".f-card")].map((card) => ({
        ...box(card), starts: box(card).top,   // `top` is the card's top row, so `starts` is its top edge
        id: card.dataset.item || card.dataset.backlogCard, inner: inner(card), across: [card.clientWidth, card.scrollWidth],
        rows: [...card.children].map((row) => ({ ...box(row), name: row.className })),
        top: [...card.querySelectorAll(".f-card-top > *")].map(label),   // the id, the PRD tag if it has one, and the age: nothing empty between them
        gap: parseFloat(getComputedStyle(card.querySelector(".f-card-top")).columnGap),   // between two parts of the top row
        title: words(card.querySelector(".f-card-title")),
        error: card.querySelector(".f-card-err") && words(card.querySelector(".f-card-err")),
        chips: [...card.querySelectorAll(".f-chip, .f-hand")].map(label),
        steps: [...card.querySelectorAll(".f-pipe i")].map(box),
      })),
    })),
  };
}"""


def open_board(browser, text=None, plans=False, scheme="light", drawer=False, backlog_error=""):
    """The app on its one project's Board tab. `text` names the TEXTS its extra cards hold; with none, the board
    has only a few plain cards. The item panel is open beside the board when `drawer` is on. With a
    `backlog_error` the tracker could not be read, and the Backlog column says so in place of its cards."""
    page = browser.new_page(viewport={"width": 1500, "height": 900}, color_scheme=scheme)
    page.errors = []
    page.on("pageerror", lambda e: page.errors.append(str(e)))
    page.add_init_script(f"const TEXT = {json.dumps(TEXTS.get(text))}, PLANS = {json.dumps(plans)}, BACKLOG_ERROR = {json.dumps(backlog_error)};{BRIDGE}")
    page.goto((UI / "index.html").as_uri())
    page.wait_for_selector(".board .c-backlog .f-card, .board .c-backlog .col-empty:not(:has(.spinner))")   # the board and the backlog have both loaded
    if drawer:
        page.click('.f-card[data-item="1"]')
        page.wait_for_selector("#view-factory.has-drawer #f-drawer:not([hidden])")
    page.mouse.move(2, 2)   # off the board: a card under the pointer lifts by a pixel
    return page


def measure(page, width):
    return page.evaluate(MEASURE, width)


def card(board, item):
    return next(c for col in board["columns"] for c in col["cards"] if c["id"] == item)


def same_line(left, right):
    """Whether two parts of a card's top row are side by side on one line, `left` before `right`."""
    return abs((left["top"] + left["bottom"]) / 2 - (right["top"] + right["bottom"]) / 2) <= 1.5 and left["right"] <= right["left"]


def assert_columns_are_equal(board, width, columns):
    """Every column is as wide as the others: the board's width shared between them, no narrower than the
    width they start from. Only columns that narrow make the board scroll sideways."""
    cols, frame = board["columns"], board["frame"]
    assert [col["key"] for col in cols] == columns, width
    gap, narrowest = frame["gap"], frame["narrowest"]
    assert gap > 0 and 0 < narrowest < frame["widest"], frame
    room = frame["inner"]["right"] - frame["inner"]["left"] - gap * (len(cols) - 1)
    share = max(narrowest, min(frame["widest"], room / len(cols)))
    for col in cols:
        assert col["width"] == pytest.approx(share, abs=0.5), (width, col["key"], [c["width"] for c in cols])
    for left, right in zip(cols, cols[1:]):
        assert right["left"] == pytest.approx(left["right"] + gap, abs=0.5), (width, left["key"], right["key"])
    if share > narrowest:
        assert board["frame"]["across"][1] == board["frame"]["across"][0], (width, board["frame"]["across"])


def assert_cards_hold_their_parts(board, width):
    """No card is wider than its column, nothing in a card is outside the card's padding, and the title
    and the error line wrap inside it: at most 3 and 2 lines, none of them reaching past the right edge."""
    for col in board["columns"]:
        where = (width, col["key"])
        assert col["body"]["across"][1] == col["body"]["across"][0], where       # nothing to scroll sideways to
        for part in [col["head"], col["body"], col["more"], *([col["act"]] if col["act"] else [])]:
            assert col["left"] - 0.5 <= part["left"] and part["right"] <= col["right"] + 0.5, (where, part)
        for part in col["head"]["holds"]:
            assert col["head"]["inner"]["left"] - 0.5 <= part["left"] and part["right"] <= col["head"]["inner"]["right"] + 0.5, (where, part)
        for c in col["cards"]:
            where = (width, col["key"], c["id"])
            assert col["body"]["left"] - 0.5 <= c["left"] and c["right"] <= col["body"]["right"] + 0.5, where
            assert c["across"][1] == c["across"][0], where
            inner = c["inner"]
            for part in c["rows"] + c["top"] + c["chips"] + c["steps"] + [c["title"]] + ([c["error"]] if c["error"] else []):
                assert inner["left"] - 0.5 <= part["left"] and part["right"] <= inner["right"] + 0.5, (where, part)
                assert inner["top"] - 0.5 <= part["top"] and part["bottom"] <= inner["bottom"] + 0.5, (where, part)
            for row, below in zip(c["rows"], c["rows"][1:]):
                assert row["bottom"] <= below["top"] + 0.5, (where, row, below)   # no row is drawn over the next
            for text, most in [(c["title"], 3), (c["error"], 2)]:
                if not text:
                    continue
                assert 1 <= text["shown"] <= most, (where, text)
                assert text["reach"] <= text["right"] + 0.5, (where, text)       # no line is cut off at the right edge
                assert text["across"][1] == text["across"][0], (where, text)
                assert text["wrap"] == "anywhere", (where, text)
            # The top row: each part is one line, in order or on a line below, and the id is all that is ever cut.
            for left, right in zip(c["top"], c["top"][1:]):
                assert left["right"] <= right["left"] + 0.5 or left["bottom"] <= right["top"] + 0.5, (where, c["top"])
            for part in c["top"]:
                assert part["height"] < 20, (where, part)
            for part in c["top"][1:]:
                assert not part["cut"], (where, part)
            # A chip is one line, and what it holds beside its text (a dot, an icon) keeps its place in it.
            for chip in c["chips"]:
                assert chip["height"] < 30, (where, chip)
                for held in chip["holds"]:
                    assert chip["left"] <= held["left"] and held["right"] <= chip["right"] and held["width"] >= 6, (where, chip)
            assert len(c["steps"]) in (0, 5), where
            assert all(step["width"] > 4 for step in c["steps"]), (where, c["steps"])   # the progress bar's steps still show


@pytest.mark.parametrize("plans", [False, True])
def test_columns_are_the_same_width_whatever_their_cards_hold(browser, plans):
    columns = SEVEN if plans else SIX
    boards = {}
    for text in ("short", "long"):
        page = open_board(browser, text, plans)
        boards[text] = {width: measure(page, width) for width in WIDTHS}
        assert not page.errors
        page.close()

    for width in WIDTHS:
        short, long = boards["short"][width], boards["long"][width]
        # The cards hold what the issue describes: unbreakable text wider than 200px, and an In review card with at least three chips.
        failed, review = card(long, "PLATFORM-10482"), card(long, "13")
        assert failed["error"]["longest"] > UNBREAKABLE and review["title"]["longest"] > UNBREAKABLE, width
        assert card(long, "8")["title"]["longest"] > UNBREAKABLE, width
        assert len(review["chips"]) >= 3, width
        assert failed["error"]["text"].startswith("ReadTimeoutError") and "Traceback" not in failed["error"]["text"]

        for board in (short, long):
            assert_columns_are_equal(board, width, columns)
            assert_cards_hold_their_parts(board, width)
        assert long["frame"]["across"] == short["frame"]["across"], width
        assert [col["width"] for col in long["columns"]] == [col["width"] for col in short["columns"]], width

        # Long text is wrapped and then cut by the line clamp; short text is left on its one line.
        assert failed["error"]["shown"] == 2 and failed["error"]["lines"] > 2, (width, failed["error"])
        assert review["title"]["shown"] == 3 and review["title"]["lines"] > 3, (width, review["title"])
        assert card(short, "PLATFORM-10482")["error"]["lines"] == 1, width
        assert card(short, "13")["title"]["lines"] <= 2, width
        # The Backlog's cards are no different.
        later = card(long, "8")
        assert later["title"]["shown"] == 3 and later["title"]["lines"] > 3, (width, later["title"])
        assert [chip["text"] for chip in later["chips"]] == ["Hand to agents"] and not later["chips"][0]["cut"], (width, later["chips"])


def draws_an_ellipsis(found):
    """Whether what `found` locates looks different once its text is only clipped where it stops."""
    found.page.add_style_tag(content="* { animation: none !important; transition: none !important; }")   # a pulsing dot is no difference
    drawn = found.screenshot(animations="disabled")
    found.evaluate("(el) => { for (const part of [el, ...el.children]) part.style.textOverflow = 'clip'; }")
    return found.screenshot(animations="disabled") != drawn


def test_a_chip_too_long_for_its_column_ends_in_an_ellipsis_and_does_not_widen_it(browser):
    page = open_board(browser, "long")
    boards = {width: measure(page, width) for width in [1700, *WIDTHS]}
    wide, narrow = boards[1700], boards[760]
    assert wide["columns"][0]["width"] > narrow["columns"][0]["width"] == narrow["frame"]["narrowest"]

    def chip(board, item, text):
        return next(c for c in card(board, item)["chips"] if c["text"] == text)

    # In a wide column the chip is whole. In the narrowest it is as wide as the card has room for and its text ends
    # in an ellipsis, with the dot or icon it starts with still whole (assert_cards_hold_their_parts).
    long = [("13", "rework limit reached", 0), ("11", "waiting on #2, PLATFORM-10482", 1), ("12", "Opening pull request", 1)]
    for item, text, marks in long:
        whole, cut = chip(wide, item, text), chip(narrow, item, text)
        assert not whole["cut"] and len(whole["holds"]) == marks, whole
        inner = card(narrow, item)["inner"]
        assert cut["cut"] and cut["how"] == "ellipsis" and len(cut["holds"]) == marks, cut
        assert cut["left"] == pytest.approx(inner["left"], abs=0.5) and cut["right"] == pytest.approx(inner["right"], abs=0.5), cut
        assert cut["height"] == whole["height"], (cut, whole)
        if marks:
            assert cut["holds"][0]["width"] == whole["holds"][0]["width"], (cut, whole)
    for width, board in boards.items():
        # A chip that fits is left alone, at any width.
        for item, text in [("3", "PR #9"), ("12", "attempt 2"), ("13", "merging"), ("4", "merged")]:
            assert not chip(board, item, text)["cut"], (item, text)
        # So is the Backlog's control.
        for item, text in [("7", "Hand to agents"), ("8", "Hand to agents"), ("PLATFORM-10511", "Plan it")]:
            assert not chip(board, item, text)["cut"], (item, text)
        assert_cards_hold_their_parts(board, width)

    measure(page, 760)
    for item, text, _ in long:
        assert draws_an_ellipsis(page.locator(f'.f-card[data-item="{item}"] .f-chip').filter(has_text=text)), text
    assert not page.errors
    page.close()


def test_the_backlogs_control_is_never_wider_than_its_card(browser):
    page = open_board(browser, "long")
    # Text about 15% wider than this Chromium draws it, which is roughly what the app's fonts are on macOS.
    page.add_style_tag(content=".f-hand { letter-spacing: 0.085em; }")
    text = """() => [...document.querySelectorAll(".f-card-foot .f-hand")].map((el) => {
      const range = document.createRange();
      range.selectNodeContents(el);
      const pill = el.getBoundingClientRect(), words = range.getBoundingClientRect();
      return [el.textContent, pill.left, words.left, words.right, pill.right, range.getClientRects().length];
    })"""
    whole = 0
    for width in [1700, *WIDTHS]:
        board = measure(page, width)
        assert_columns_are_equal(board, width, SIX)
        assert_cards_hold_their_parts(board, width)     # the control is inside its card's padding
        found = card(board, "7")
        control, room = found["chips"][0], found["inner"]["right"] - found["inner"]["left"]
        whole = whole or control["width"]                # as wide as its text and padding where there is room: more than the narrowest card has
        assert control["width"] == pytest.approx(min(whole, room), abs=0.5), (width, control, room)
        assert (room < whole) == (width in (1000, 760)), (width, whole, room)   # more than the narrower cards have
        # All of its text is inside it, on one line, as far from one end as from the other.
        for label, left, start, end, right, lines in page.evaluate(text):
            assert left < start and end < right and lines == 1, (width, label)
            assert start - left == pytest.approx(right - end, abs=0.5), (width, label)
    assert not page.errors
    page.close()


def test_a_long_id_takes_a_line_of_its_own_and_one_wider_than_the_card_ends_in_an_ellipsis(browser):
    page = open_board(browser, "long", True)
    boards = {width: measure(page, width) for width in [1700, *WIDTHS]}
    wide, narrow = boards[1700], boards[760]
    assert narrow["columns"][0]["width"] == narrow["frame"]["narrowest"]

    for width, board in boards.items():
        for item in ("13", "PLATFORM-10482", "PLATFORM-10501", "PLATFORM-10511", "INFRASTRUCTURE-PLATFORM-10483"):
            found = card(board, item)
            top, inner = found["top"], found["inner"]
            assert [part["text"] for part in top] == [item if "-" in item else f"#{item}", *(["PRD"] if item in ("PLATFORM-10501", "PLATFORM-10511") else []),
                                                       *([] if item == "PLATFORM-10511" else ["Nov 14"])], (width, top)
            assert top[0]["left"] == pytest.approx(inner["left"], abs=0.5), (width, top)                 # the id starts the row
            if item != "PLATFORM-10511":
                assert top[-1]["right"] == pytest.approx(inner["right"], abs=0.5), (width, top)          # the age ends it, on whichever line it is
            if item == "13" or (width == 1700 and item.startswith("PLATFORM")):
                assert all(same_line(left, right) for left, right in zip(top, top[1:])), (width, top)   # one line where there is room, as before
                assert not top[0]["cut"], (width, top)

    # In the narrowest column an id from a tracker like Jira is whole on the first line, with the tag and the age under it.
    for item in ("PLATFORM-10482", "PLATFORM-10501", "PLATFORM-10511"):
        top = card(narrow, item)["top"]
        assert not top[0]["cut"] and top[0]["bottom"] <= top[1]["top"], top
        assert top[1]["top"] - top[0]["bottom"] <= 4, top
    tag, age = card(narrow, "PLATFORM-10501")["top"][1:]
    assert same_line(tag, age) and tag["left"] == pytest.approx(card(narrow, "PLATFORM-10501")["inner"]["left"], abs=0.5), (tag, age)
    assert card(narrow, "PLATFORM-10511")["top"][1]["left"] == pytest.approx(card(narrow, "PLATFORM-10511")["inner"]["left"], abs=0.5)

    # An id wider than the card is cut short on its line, as wide as the card has room for.
    found = card(narrow, "INFRASTRUCTURE-PLATFORM-10483")
    long = found["top"][0]
    assert long["cut"] and long["how"] == "ellipsis", long
    assert long["right"] == pytest.approx(found["inner"]["right"], abs=0.5), long
    assert not card(wide, "INFRASTRUCTURE-PLATFORM-10483")["top"][0]["cut"]
    measure(page, 760)
    assert draws_an_ellipsis(page.locator('.f-card[data-item="INFRASTRUCTURE-PLATFORM-10483"] .f-id'))
    assert not page.errors
    page.close()


def test_the_age_is_on_the_first_line_when_it_fits_there_with_one_gap_before_it(browser):
    page = open_board(browser, "short", True)
    item = "PLATFORM-10501"                             # a PRD: an id, the tag and the age
    wide = measure(page, 1700)
    found = card(wide, item)
    top, gap = found["top"], found["gap"]
    assert [part["text"] for part in top] == [item, "PRD", "Nov 14"] and all(same_line(left, right) for left, right in zip(top, top[1:])), top
    parts = sum(part["width"] for part in top)
    assert gap > 0 and found["inner"]["right"] - found["inner"]["left"] > parts + 3 * gap, (gap, top)   # room to spare

    def at(room):
        """The board with its columns just wide enough for the card's top row to be `room` wide, and that card."""
        columns = len(wide["columns"])
        width = round(1700 - columns * (found["inner"]["right"] - found["inner"]["left"] - room))   # the columns share the board's width
        board = measure(page, width)
        assert_columns_are_equal(board, width, SEVEN)
        assert_cards_hold_their_parts(board, width)
        here = card(board, item)
        assert here["inner"]["right"] - here["inner"]["left"] == pytest.approx(room, abs=0.5), (width, here["inner"])
        return here

    # Room for the three parts and the two gaps between them, and less than another gap to spare: one line, the age at its end.
    fits = parts + 2 * gap + gap / 2
    here = at(fits)
    top, inner = here["top"], here["inner"]
    assert [part["text"] for part in top] == [item, "PRD", "Nov 14"] and not any(part["cut"] for part in top), top
    assert all(same_line(left, right) for left, right in zip(top, top[1:])), top
    assert top[0]["left"] == pytest.approx(inner["left"], abs=0.5) and top[2]["right"] == pytest.approx(inner["right"], abs=0.5), top
    assert top[2]["left"] - top[1]["right"] >= gap - 0.5, top

    # Half a gap short of that, the age is on the next line, still at the right, under the id and the tag.
    here = at(parts + 2 * gap - gap / 2)
    (name, tag, age), inner = here["top"], here["inner"]
    assert same_line(name, tag) and not name["cut"] and tag["bottom"] <= age["top"], here["top"]
    assert name["left"] == pytest.approx(inner["left"], abs=0.5) and age["right"] == pytest.approx(inner["right"], abs=0.5), here["top"]

    # An empty spacer before the age, as the row used to have, is a third gap: with it the row that fitted does not.
    page.evaluate("""(item) => { const spacer = document.createElement("span"); spacer.className = "spacer";
      document.querySelector(`.f-card[data-item="${item}"] .f-age`).before(spacer); }""", item)
    name, tag, _, age = at(fits)["top"]
    assert same_line(name, tag) and tag["bottom"] <= age["top"], (name, tag, age)
    assert not page.errors
    page.close()


def assert_the_action_is_a_row_under_the_title(board, width, text):
    """The In review column's button is a row of its own between the title row and the cards: as wide as the cards
    and "See all", the size of "See all", with its label in the middle. The title row is what it is in any column."""
    cols = {col["key"]: col for col in board["columns"]}
    col, plain = cols["review"], cols["queued"]
    head, act, cards, more = col["head"], col["act"], col["cards"], col["more"]
    where = (width, text, act)
    assert act and act["text"] == text, where
    assert act["parent"].split()[0] == "col", where     # the column's own: not in the title row, and not in what scrolls
    # The title row is the mark and the count on one row, as tall as in a column with no action and laid out the same.
    assert len(head["holds"]) == len(plain["head"]["holds"]) == 2 and head["height"] == plain["head"]["height"], (width, head)
    assert [part["top"] - head["top"] for part in head["holds"]] == [part["top"] - plain["head"]["top"] for part in plain["head"]["holds"]], (width, head)
    # Under the title row and never beside it; as far above the first card as one card is above the next.
    assert head["bottom"] <= act["top"] and act["bottom"] <= col["body"]["top"], where
    assert len(cards) >= 2, where
    assert cards[0]["starts"] - act["bottom"] == pytest.approx(cards[1]["starts"] - cards[0]["bottom"], abs=0.5) == pytest.approx(8, abs=0.5), where
    for part in (cards[0], more):
        assert act["left"] == pytest.approx(part["left"], abs=0.5) and act["right"] == pytest.approx(part["right"], abs=0.5), (where, part)
    assert act["height"] == more["height"] and act["size"] == more["size"], (where, more)
    # The label, with the spinner before it if there is one, is on one line in the middle of the button.
    label = act["label"]
    assert act["left"] < label["left"] and label["right"] < act["right"] and label["height"] < act["height"], where
    assert label["left"] - act["left"] == pytest.approx(act["right"] - label["right"], abs=0.5), where
    for held in act["holds"]:
        assert label["left"] == pytest.approx(held["left"], abs=0.5) and held["width"] == held["height"] > 0, where   # the spinner starts the label


def assert_no_column_has_an_action(board, width):
    """With no action a column has no row for one: its cards start right under its title row, level with the next column's."""
    cols = {col["key"]: col for col in board["columns"]}
    for col in board["columns"]:
        assert not col["act"] and col["body"]["top"] == pytest.approx(col["head"]["bottom"], abs=0.5), (width, col["key"])
    assert cols["review"]["head"]["height"] == cols["queued"]["head"]["height"], width
    assert cols["review"]["cards"][0]["starts"] == cols["queued"]["cards"][0]["starts"], width


def test_a_columns_action_is_a_row_of_its_own_under_its_title_as_wide_as_the_cards(browser):
    page = open_board(browser, "short")
    page.add_style_tag(content="* { animation: none !important; transition: none !important; }")   # a spinner that turns has no one width
    review = page.locator(".c-review")
    act = review.locator("> .col-act")                  # between .col-head and .col-body, a child of neither
    assert review.locator(".col-head .col-act, .col-body .col-act").count() == 0

    def assert_laid_out(text):
        page.mouse.move(2, 2)                           # a button under the pointer lifts by a pixel
        for width in [1700, *WIDTHS]:
            board = measure(page, width)
            assert_columns_are_equal(board, width, SIX)
            assert_cards_hold_their_parts(board, width)     # the button is inside its column, too
            if text:
                assert_the_action_is_a_row_under_the_title(board, width, text)
            else:
                assert_no_column_has_an_action(board, width)

    assert act.inner_text() == "Stop merging"           # item 13 merges on its own
    assert_laid_out("Stop merging")

    # "Stop merging" still stops: nothing is left queued, and with three pull requests to merge the button offers them all.
    act.click()
    page.wait_for_selector(".c-review > .col-act[data-merge-all]")
    assert page.evaluate("asked") == [["stop", "demo"]]
    assert_laid_out("Merge all")

    # "Merge all" still asks first and then merges; while it does, the button says so beside a spinner and can't be pressed.
    act.click()
    page.wait_for_selector("#confirm-modal:not([hidden])")
    assert page.evaluate("asked") == [["stop", "demo"]]
    page.click("#confirm-ok")
    page.wait_for_selector(".c-review > .col-act:disabled")
    assert page.evaluate("asked") == [["stop", "demo"], ["merge", "demo", "squash"]]
    assert act.locator(".spinner").count() == 1
    assert_laid_out("Merging…")

    # Two of the three merged, so one pull request is left: no button, and no gap where it was.
    page.evaluate("merged()")
    page.wait_for_selector(".c-review:not(:has(.col-act))", state="attached")
    assert [c["id"] for c in next(col for col in measure(page, 1300)["columns"] if col["key"] == "review")["cards"]] == ["14"]
    assert_laid_out(None)
    assert not page.errors
    page.close()


def test_a_columns_action_stays_put_while_its_cards_scroll(browser):
    page = open_board(browser, "short")
    page.set_viewport_size({"width": 1500, "height": 620})   # too short for the column's three cards
    scroll = """(by) => { const body = document.querySelector(".c-review .col-body"); body.scrollTop = by; return body.scrollTop; }"""
    for width in [1700, *WIDTHS]:
        assert page.evaluate(scroll, 0) == 0
        before = next(col for col in measure(page, width)["columns"] if col["key"] == "review")
        by = page.evaluate(scroll, 60)
        after = next(col for col in measure(page, width)["columns"] if col["key"] == "review")
        assert by > 0 and after["cards"][0]["starts"] == pytest.approx(before["cards"][0]["starts"] - by, abs=0.5), (width, by)
        # The cards went up behind the button, which is where it was, like the title row above it and "See all" below.
        for part in ("act", "head", "more"):
            assert {side: after[part][side] for side in ("left", "right", "top", "bottom")} == {side: before[part][side] for side in ("left", "right", "top", "bottom")}, (width, part)
        assert after["cards"][0]["starts"] < after["body"]["top"] and after["act"]["bottom"] <= after["body"]["top"], width
    assert not page.errors
    page.close()


def test_a_long_error_in_place_of_the_backlogs_cards_wraps_inside_the_column(browser):
    error = "HTTPSConnectionPool(host='api.github.com', port=443): Max retries exceeded with url: /repos/acme/demo/issues?state=open&per_page=100&labels=agent"
    page = open_board(browser, "long", backlog_error=error)
    for width in WIDTHS:
        board = measure(page, width)
        assert_columns_are_equal(board, width, SIX)
        assert_cards_hold_their_parts(board, width)
        backlog = board["columns"][0]
        empty = backlog["empty"]
        assert not backlog["cards"] and empty["text"] == f"Couldn't read the tracker: {error}" and empty["longest"] > UNBREAKABLE, width
        assert backlog["left"] <= empty["left"] and empty["right"] <= backlog["right"], (width, empty)
        assert empty["reach"] <= empty["right"] + 0.5 and empty["across"][1] == empty["across"][0], (width, empty)
        assert empty["shown"] == empty["lines"] > 3, (width, empty)     # all of it is there to read
    assert not page.errors
    page.close()


@pytest.mark.parametrize("text", ["short", "long"])
def test_columns_are_equal_at_their_narrowest_beside_the_item_panel(browser, text):
    page = open_board(browser, text, True, drawer=True)
    for width in DRAWER_WIDTHS:
        board = measure(page, width)
        assert_columns_are_equal(board, width, SEVEN)
        frame, last = board["frame"], board["columns"][-1]
        assert all(col["width"] == frame["narrowest"] for col in board["columns"]), width
        # It scrolls sideways across seven narrow columns, and no further than the last one and the board's own padding.
        assert frame["across"][1] == pytest.approx(last["right"] - board["columns"][0]["left"] + 2 * (frame["inner"]["left"] - frame["left"]), abs=0.5), width
        assert_cards_hold_their_parts(board, width)
    assert not page.errors
    page.close()


def test_a_board_of_plain_cards_is_laid_out_as_it_was(browser):
    page = open_board(browser)
    for width in WIDTHS:   # five columns: there is no failed item
        board = measure(page, width)
        assert_columns_are_equal(board, width, [key for key in SIX if key != "attention"])
        assert_cards_hold_their_parts(board, width)
        assert_no_column_has_an_action(board, width)   # one pull request is in review: there is nothing to merge "all" of
        for col in board["columns"]:
            assert col["head"]["height"] == board["columns"][0]["head"]["height"], (width, col["key"])
            for c in col["cards"]:
                where = (width, c["id"])
                assert c["title"]["lines"] == 1 and not any(part["cut"] for part in c["top"] + c["chips"]), where
                # The top row is one line, with the id at the card's left and the age at its right.
                assert c["rows"][0]["height"] < 20 and c["top"][0]["left"] == pytest.approx(c["inner"]["left"], abs=0.5), where
                if col["key"] != "backlog":
                    assert len(c["top"]) == 2 and c["top"][1]["right"] == pytest.approx(c["inner"]["right"], abs=0.5), where
    assert not page.errors
    page.close()


# What a "See all" button's text was drawn in while the button had an outline: the colour of the column's own text.
SEE_ALL_INK = {"light": "rgb(35, 47, 62)", "dark": "rgb(241, 244, 249)"}
# How a button is drawn around its text: nothing at all, for one that is plain text to click.
CHROME = """(el) => { const c = getComputedStyle(el);
  return { text: el.textContent, color: c.color, background: c.backgroundColor, shadow: c.boxShadow, outline: c.outlineStyle,
           border: ["Top", "Right", "Bottom", "Left"].map((side) => c[`border${side}Color`]), cursor: c.cursor,
           column: getComputedStyle(el.closest(".col")).color }; }"""
NOTHING = "rgba(0, 0, 0, 0)"


@pytest.mark.parametrize("scheme", ["light", "dark"])
def test_every_see_all_is_plain_text_to_click_as_stop_merging_is_in_the_colour_it_had(browser, scheme):
    page = open_board(browser, "short", scheme=scheme)
    page.add_style_tag(content="* { animation: none !important; transition: none !important; }")
    page.mouse.move(2, 2)                               # a button under the pointer is drawn as hovered
    stop = page.locator(".c-review > .col-act[data-stop-merge-all]").evaluate(CHROME)
    more = page.locator(".board .col-more").evaluate_all(f"(all) => all.map({CHROME})")
    assert len(more) == page.locator(".board .col").count() == len(SIX)   # one under every column, the Backlog's included
    for button in more:
        assert button["text"].startswith("See all"), button
        # No background, border, shadow or outline: what "Stop merging" has around it, which is nothing.
        assert button["background"] == stop["background"] == NOTHING, button
        assert button["border"] == stop["border"] == [NOTHING] * 4, button
        assert button["shadow"] == stop["shadow"] == "none" and button["outline"] == stop["outline"] == "none", button
        assert button["cursor"] == "pointer", button
        # The text is the colour it was, the column's own, and not the muted one of "Stop merging".
        assert button["color"] == button["column"] == SEE_ALL_INK[scheme] != stop["color"], button

    # Under the pointer it is what "Stop merging" is there: a tint behind the same text, and still no border.
    hovered = {}
    for name, selector in (("more", ".c-queued > .col-more"), ("stop", ".c-review > .col-act")):
        page.hover(selector)
        hovered[name] = page.locator(selector).evaluate(CHROME)
    assert hovered["more"]["background"] == hovered["stop"]["background"] != NOTHING, hovered
    assert hovered["more"]["color"] == hovered["stop"]["color"] == SEE_ALL_INK[scheme], hovered
    assert hovered["more"]["border"] == [NOTHING] * 4 and hovered["more"]["shadow"] == "none", hovered

    # A click still opens the column's items as a list, and the arrow there still leads back to the board.
    for key, title in (("queued", "Queued"), ("backlog", "Backlog")):
        page.click(f".c-{key} > .col-more")
        page.wait_for_selector(".f-all-head h3")
        assert page.locator(".f-all-head h3").inner_text() == title and page.locator(".board").count() == 0, key
        page.click(".f-all-back")
        page.wait_for_selector(".board .c-queued .f-card")
    assert not page.errors
    page.close()
