"""The labels under a project's title in a narrow main panel: they wrap onto further rows as whole
labels and never run under the illustration beside them. The real index.html, styles.css, app.js and
factory.js, laid out in a headless Chromium with the Python side stubbed. Skipped where Playwright
has no browser to run."""

import json
from pathlib import Path

import pytest

sync_api = pytest.importorskip("playwright.sync_api")

UI = Path(__file__).parent.parent / "desktop" / "ui"
# The main panel with the item panel closed. 624px is the narrowest it gets: the window's minimum
# width (900px, desktop/app.py) less the sidebar (264px) and the panel's right margin (12px).
WIDTHS = [1040, 900, 820, 760, 700, 624]
DRAWER_WIDTHS = [900, 640, 520, 460, 400, 340, 300, 260]   # with the item panel open; 260px is the narrowest (--board-min)
SCENE = (196, 147)                                          # the illustration
USAGE = {"month": "2025-06", "input_tokens": 60_000_000, "output_tokens": 2_700_000}
NO_LIMIT = {"usage": USAGE, "monthly_token_budget": None}
NO_LIMIT_TEXT = "62.7M tokens this month (no limit)"
# The tokens label at its longest: over budget, with a cost.
OVER = {"usage": {"month": "2025-06", "input_tokens": 90_000_000, "output_tokens": 10_000_000}, "monthly_token_budget": 100_000_000,
        "over_budget": True, "price_in": 3, "price_out": 14.25}
OVER_TEXT = "Budget reached: 100.0M of 100.0M tokens this month · ≈ $413"
# One label wider than the whole row beside the illustration.
LONG_REPO = "acme-storefront-engineering/storefront-checkout-and-payments-service-monorepo"

# What app.js and factory.js ask the Python side for (window.pywebview.api); anything else answers {}.
BRIDGE = """
const item = (id, status, more = {}) => ({ item_id: id, title: `Item ${id}`, status, kind: "task", blocked_by: [], plan_issues: [],
                                           priority: 3, attempts: 0, created_at: 1700000000, updated_at: 1700000000, events: [], ...more });
const items = [item("1", "READY"), item("2", "RUNNING", { phase: "coding", claimed_at: 1700000000 }), item("3", "IN_REVIEW", { pr_number: 9 }), item("4", "DONE")];
const project = { id: "demo", repo_url: "https://github.com/acme/demo", tracker_type: "github", trigger_label: "agent", max_agents: 2,
                  busy: 1, paused: false, has_backlog: true, counts: { READY: 1, IN_REVIEW: 1, FAILED: 0 }, ...PROJECT };
const backend = {
  get_settings: async () => ({ arn: "arn:aws:bedrock-agentcore:us-east-1:1:runtime/demo", region: "us-east-1", ui: {} }),
  list_sessions: async () => [], recent_repos: async () => [],
  check_connection: async () => ({ account: "1", runtime: { status: "READY" } }),
  factory_overview: async () => ({ connected: true, paused: false, projects: [project], working: [], needs: [] }),
  factory_board: async () => ({ items, hidden_done: 0 }),
  factory_backlog: async () => ({ supported: true, issues: [{ id: "7", title: "For later" }] }),
  factory_item: async (pid, id) => ({ ...items.find((i) => i.item_id === id), deps: [], deps_detail: [], plan_detail: [], plan: [], artifacts: [] }),
};
window.pywebview = { api: new Proxy(backend, { get: (target, name) => target[name] || (async () => ({})) }) };
"""

# Set the main panel's width, let the layout settle, and report where everything in its header is.
# A label's `lines` is how many lines its text is on, and `cut` whether it ends in an ellipsis.
MEASURE = """async (width) => {
  const main = document.querySelector("#f-main");
  if (width) { main.style.flex = "none"; main.style.width = `${width}px`; }
  await new Promise((done) => requestAnimationFrame(() => requestAnimationFrame(done)));
  const box = (el) => {
    const b = el?.getBoundingClientRect();
    return b && b.width && b.height ? { left: b.left, right: b.right, top: b.top, bottom: b.bottom, width: b.width, height: b.height } : null;
  };
  const lines = (el) => {
    const walk = document.createTreeWalker(el, NodeFilter.SHOW_TEXT), tops = new Set();
    for (let node; (node = walk.nextNode());) {
      const range = document.createRange();
      range.selectNodeContents(node);
      for (const rect of range.getClientRects()) if (rect.width) tops.add(Math.round(rect.top));
    }
    return tops.size;
  };
  const header = main.querySelector(".session-header"), meta = main.querySelector("#f-meta"), style = getComputedStyle(meta);
  return {
    main: box(main), header: box(header), title: box(main.querySelector("#f-title")), scene: box(header.querySelector(".band-scene")),
    wrap: style.flexWrap, gap: style.rowGap,
    labels: [...meta.children].map((el) => ({ text: el.textContent.trim(), ...box(el), lines: lines(el), cut: el.scrollWidth > el.clientWidth })),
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


def open_project(browser, project=NO_LIMIT, scheme="light", drawer=False, home=False):
    """The app on its one project's Board tab, or on Home; the item panel is open beside it when `drawer` is on."""
    page = browser.new_page(viewport={"width": 1500, "height": 700}, color_scheme=scheme)
    page.errors = []
    page.on("pageerror", lambda e: page.errors.append(str(e)))
    page.add_init_script(f"const PROJECT = {json.dumps(project)};{BRIDGE}")
    page.goto((UI / "index.html").as_uri())
    page.wait_for_selector(".col-toggles .col-toggle.t-backlog")   # the board and the backlog have both loaded
    if drawer:
        page.click('.f-card[data-item="1"]')
        page.wait_for_selector("#view-factory.has-drawer #f-drawer:not([hidden])")
    if home:
        page.click('.session-item[data-project=""]')
        page.wait_for_selector("#f-body .f-overview")
    return page


def measure(page, width=0):
    return page.evaluate(MEASURE, width)


def rows(head):
    """The labels row by row, each row left to right."""
    found = []
    for label in sorted(head["labels"], key=lambda l: ((l["top"] + l["bottom"]) / 2, l["left"])):
        middle = (label["top"] + label["bottom"]) / 2
        if found and abs(middle - found[-1][0]) < 4:
            found[-1][1].append(label)
        else:
            found.append((middle, [label]))
    return [row for _, row in found]


def assert_labels_are_whole(head, width):
    """Every label is on one line, inside the header, beside the others in its row and clear of the illustration."""
    header, scene = head["header"], head["scene"]
    edge = scene["left"] if scene else header["right"]
    assert head["labels"], (width, head)
    for label in head["labels"]:
        assert label["lines"] <= 1, (width, label)   # the dots between labels and the pips have no more than one line either
        assert header["left"] <= label["left"] and label["right"] <= edge + 0.5, (width, label, edge)
        assert header["top"] <= label["top"] and label["bottom"] <= header["bottom"], (width, label, header)
    for row in rows(head):
        for left, right in zip(row, row[1:]):
            assert left["right"] <= right["left"] + 0.5, (width, left, right)
    assert head["title"]["right"] <= edge and header["right"] <= head["main"]["right"], (width, head)


def assert_the_illustration_stays_put(heads):
    """Shown at its size in the same corner at every width, in a header that is always the same height."""
    for width, head in heads.items():
        header, scene = head["header"], head["scene"]
        assert scene and (scene["width"], scene["height"]) == SCENE, (width, scene)
        first = next(iter(heads.values()))
        assert header["right"] - scene["right"] == pytest.approx(first["header"]["right"] - first["scene"]["right"], abs=0.5), (width, head)
        assert header["bottom"] - scene["bottom"] == pytest.approx(first["header"]["bottom"] - first["scene"]["bottom"], abs=0.5), (width, head)
    assert len({head["header"]["height"] for head in heads.values()}) == 1, {w: head["header"]["height"] for w, head in heads.items()}


@pytest.mark.parametrize("scheme", ["light", "dark"])
@pytest.mark.parametrize("project, tokens", [(NO_LIMIT, NO_LIMIT_TEXT), (OVER, OVER_TEXT)], ids=["no limit", "budget reached"])
def test_the_labels_wrap_as_whole_labels_beside_the_illustration(browser, scheme, project, tokens):
    page = open_project(browser, project, scheme)
    heads = {w: measure(page, w) for w in WIDTHS}
    for width, head in heads.items():
        assert_labels_are_whole(head, width)
        assert [label["text"] for label in head["labels"]] == ["Working", "acme/demo", "·", "GitHub Issues · label “agent”", "·", "1/2 agents", "·", tokens]
        assert not any(label["cut"] for label in head["labels"]), (width, head)   # each fits a row, so each is shown in full
    assert_the_illustration_stays_put(heads)
    # Narrower panels take more rows, never fewer, and the narrowest the window allows needs more than one.
    counts = [len(rows(heads[w])) for w in WIDTHS]
    assert counts == sorted(counts) and counts[-1] > 1, counts
    if project is NO_LIMIT:
        assert counts[0] == 1, counts
    assert page.errors == []
    page.close()


def test_a_label_wider_than_the_row_is_cut_short_instead_of_running_under_the_illustration(browser):
    page = open_project(browser, {**OVER, "repo_url": f"https://github.com/{LONG_REPO}"})
    heads = {w: measure(page, w) for w in WIDTHS}
    for width, head in heads.items():
        assert_labels_are_whole(head, width)
        assert (head["scene"]["width"], head["scene"]["height"]) == SCENE, (width, head)
    repo = lambda head: next(label for label in head["labels"] if label["text"] == LONG_REPO)
    assert not repo(heads[1040])["cut"]
    narrow = heads[624]
    assert repo(narrow)["cut"] and repo(narrow)["right"] == pytest.approx(narrow["scene"]["left"] - 16, abs=0.5), narrow   # the row's whole width, up to the gap
    assert [label["text"] for label in narrow["labels"] if label["cut"]] == [LONG_REPO]
    assert page.evaluate("getComputedStyle(document.querySelector('#f-meta [data-f=\"open-repo\"]')).textOverflow") == "ellipsis"
    page.close()


@pytest.mark.parametrize("scheme", ["light", "dark"])
def test_the_home_header_follows_the_same_rules(browser, scheme):
    page = open_project(browser, scheme=scheme, home=True)
    heads = {w: measure(page, w) for w in WIDTHS}
    for width, head in heads.items():
        assert_labels_are_whole(head, width)
        assert [label["text"] for label in head["labels"]] == ["Idle", "1 project", "·", "0 agents at work", "·", "CloudWatch dashboard"]
        assert not any(label["cut"] for label in head["labels"]), (width, head)
        assert (head["wrap"], head["gap"]) == ("wrap", "4px"), (width, head)
    assert_the_illustration_stays_put(heads)
    assert page.locator("#f-title").inner_text() == "Nothing needs you"
    assert page.errors == []
    page.close()


@pytest.mark.parametrize("project", [NO_LIMIT, OVER], ids=["no limit", "budget reached"])
def test_with_the_item_panel_open_there_is_no_illustration_and_the_labels_wrap(browser, project):
    page = open_project(browser, project, drawer=True)
    heads = {w: measure(page, w) for w in DRAWER_WIDTHS}
    for width, head in heads.items():
        assert not head["scene"], (width, head)
        assert (head["wrap"], head["gap"]) == ("wrap", "4px"), (width, head)
        assert_labels_are_whole(head, width)
        assert head["labels"][0]["left"] == head["title"]["left"], (width, head)
    counts = [len(rows(heads[w])) for w in DRAWER_WIDTHS]
    assert counts == sorted(counts) and counts[-1] > 2, counts
    assert page.errors == []
    page.close()


def test_the_session_views_header_is_left_as_it_was(browser):
    page = open_project(browser)
    styles = page.evaluate("""() => {
      const meta = getComputedStyle(document.querySelector("#view-session .session-meta")), repo = getComputedStyle(document.querySelector("#s-repo"));
      const scene = getComputedStyle(document.querySelector("#view-session .band-scene"));
      return [meta.flexWrap, meta.rowGap, repo.whiteSpace, repo.maxWidth, repo.overflow, repo.flexShrink, scene.width, scene.height];
    }""")
    assert styles == ["nowrap", "8px", "normal", "none", "visible", "1", "196px", "147px"]
    page.close()
