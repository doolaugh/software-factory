"""The board's card, the item panel and the review view for an item that targets a branch other than its project's
base (a `base:<branch>` label), and for one whose label is bad: which branch is named, and why the item is not starting.
The real index.html, styles.css, app.js and factory.js in a headless Chromium with the Python side stubbed.
Skipped where Playwright has no browser to run."""

import json
from pathlib import Path

import pytest

pytest.importorskip("playwright.sync_api")

UI = Path(__file__).parent.parent / "desktop" / "ui"
REASON = "It has two target labels (base:a, base:b). Keep one."
AWKWARD = 'fix/<b>&"x'   # a valid branch name that is also markup
LONG = "feature/" + "-".join(["a-branch-name-far-longer-than-a-card-or-the-panel-is-wide"] * 3)   # 182 characters; a label may name 200

# What app.js and factory.js ask the Python side for (window.pywebview.api); anything else answers {}.
# The project's base branch is BASE (null: a project view without one). Its items:
#   1 queued, targets try-x                    2 queued, no target: target_branch and target_error are null
#   3 queued, "targets" the base branch itself  4 queued, its label is bad (REASON)
#   5 queued to resolve a conflict, targets try-x, pull request #7
#   6 an agent is resolving its conflict, no target
#   7 in review, targets try-x, pull request #9, which conflicts
#   8 in review with a target_error left behind: only an item that has not started says so
#   9 queued, as the Python side answered before there were targets: neither field at all
#   10 queued, targets AWKWARD                 11 a queued PRD, targets try-x
#   12 queued to resolve a conflict, targets LONG, pull request #11
BRIDGE = """
const item = (id, status, title, more = {}) => ({ item_id: id, title, status, kind: "task", blocked_by: [], plan_issues: [], labels: [],
                                                  priority: 3, attempts: 0, created_at: 1700000000, updated_at: 1700000000, events: [],
                                                  target_branch: null, target_error: null, ...more });
const items = [
  item("1", "READY", "Try the new parser", { target_branch: "try-x" }),
  item("2", "READY", "Plain task"),
  item("3", "READY", "Labelled with the base itself", { target_branch: "main" }),
  item("4", "READY", "Two targets", { target_error: REASON }),
  item("5", "READY", "Conflicts with its target", { target_branch: "try-x", conflicted: true, pr_number: 7, branch: "factory/5" }),
  item("6", "RUNNING", "Conflicts with the base", { conflicted: true, pr_number: 8, branch: "factory/6", phase: "working", claimed_at: 1700000000 }),
  item("7", "IN_REVIEW", "Parser in review", { target_branch: "try-x", conflicted: true, pr_number: 9, pr_url: "https://github.com/acme/demo/pull/9", branch: "factory/7" }),
  item("8", "IN_REVIEW", "Started before its label went bad", { target_error: REASON, pr_number: 10, branch: "factory/8" }),
  item("10", "READY", "A branch named like markup", { target_branch: AWKWARD }),
  item("11", "READY", "Plan the parser", { target_branch: "try-x", kind: "prd" }),
  item("12", "READY", "Conflicts with a long name", { target_branch: LONG, conflicted: true, pr_number: 11, branch: "factory/12" }),
];
const bare = item("9", "READY", "From before there were targets");
delete bare.target_branch; delete bare.target_error;
items.push(bare);
const project = { id: "demo", repo_url: "https://github.com/acme/demo", tracker_type: "github", trigger_label: "agent", max_agents: 2,
                  base_branch: BASE, resolve_conflicts: true, busy: 1, paused: false, has_backlog: false, can_depend: true,
                  counts: { READY: 8, IN_REVIEW: 2, FAILED: 0 } };
const backend = {
  get_settings: async () => ({ arn: "arn:aws:bedrock-agentcore:us-east-1:1:runtime/demo", region: "us-east-1", ui: {} }),
  list_sessions: async () => [], recent_repos: async () => [],
  check_connection: async () => ({ account: "1", runtime: { status: "READY" } }),
  factory_overview: async () => ({ connected: true, paused: false, projects: [project], working: [], needs: [] }),
  factory_board: async () => ({ items, hidden_done: 0 }),
  factory_backlog: async () => ({ supported: false, issues: [] }),
  factory_item: async (pid, id) => ({ ...items.find((i) => i.item_id === id), deps: [], deps_detail: [], plan_detail: [], plan: [], artifacts: [] }),
  factory_review: async () => REVIEW,
};
window.pywebview = { api: new Proxy(backend, { get: (target, name) => target[name] || (async () => ({})) }) };
"""

CARD = '.board .f-card[data-item="{}"]'


def open_board(browser, base="main", review=None):
    """The app on its one project's Board tab, with the board loaded. `review` is what factory_review answers."""
    page = browser.new_page(viewport={"width": 1500, "height": 900})
    page.errors = []
    page.on("pageerror", lambda e: page.errors.append(str(e)))
    consts = {"BASE": base, "REASON": REASON, "AWKWARD": AWKWARD, "LONG": LONG, "REVIEW": review or {}}
    page.add_init_script("".join(f"const {name} = {json.dumps(value)};" for name, value in consts.items()) + BRIDGE)
    page.goto((UI / "index.html").as_uri())
    page.wait_for_selector(CARD.format("1"))
    return page


def chips(page, item, kind=""):
    """The chips on an item's card (those of one `kind`): [text, title] each."""
    found = page.locator(f"{CARD.format(item)} .f-chip{kind}")
    return found.evaluate_all("chips => chips.map((c) => [c.innerText.trim(), c.getAttribute('title')])")


def open_panel(page, item):
    """Open an item's panel from its card, once it shows what factory_item answered."""
    if page.is_visible("#f-drawer"):
        page.click('#f-drawer [data-item-action="close"]')
        page.wait_for_selector("#f-drawer", state="hidden")
    page.click(f"{CARD.format(item)} .f-card-title")
    page.wait_for_selector("#f-drawer:not([hidden]) .dr-actions")
    title = page.inner_text(f"{CARD.format(item)} .f-card-title")
    page.wait_for_function("title => document.querySelector('#f-drawer h3')?.innerText === title", arg=title)


def facts(page):
    """The panel's facts, by name."""
    return page.evaluate("""() => Object.fromEntries([...document.querySelectorAll("#f-drawer .dr-facts dt")]
                                                     .map((dt) => [dt.innerText, dt.nextElementSibling.innerText.trim()]))""")


def notes(page):
    return page.locator("#f-drawer .dr-note").all_inner_texts()


def done(page):
    assert page.errors == []
    page.close()


def test_an_item_that_targets_another_branch_names_it_on_its_card_and_in_its_panel(browser):
    page = open_board(browser)
    assert chips(page, "1", ".target") == [["→ try-x", "Its pull request goes into try-x"]]
    assert chips(page, "11", ".target") == [["→ try-x", "Its sub-tasks’ pull requests go into try-x"]]   # a PRD opens none of its own
    assert chips(page, "7", ".target") == [["→ try-x", "Its pull request goes into try-x"]]   # whatever state the item is in
    assert [text for text, _ in chips(page, "7")] == ["PR #9", "merge conflict", "→ try-x"]

    open_panel(page, "1")
    assert facts(page) == {"Target branch": "try-x"} and notes(page) == []
    open_panel(page, "7")
    assert facts(page)["Branch"] == "factory/7" and facts(page)["Target branch"] == "try-x"
    assert list(facts(page)).index("Target branch") == list(facts(page)).index("Branch") + 1
    done(page)


def test_an_item_on_the_projects_base_branch_shows_nothing_about_a_target(browser):
    page = open_board(browser)
    bare = """(card) => {
      const copy = card.cloneNode(true);
      copy.removeAttribute("data-item");
      for (const own of copy.querySelectorAll(".f-id, .f-card-title")) own.textContent = "";
      return copy.outerHTML;
    }"""
    for item in ("2", "3", "9"):                              # no target, the base branch itself, and neither field at all
        assert chips(page, item) == []
        assert page.locator(f"{CARD.format(item)} .f-card-foot").count() == 0   # nor an empty row where chips would be
    # But for its number and its title, the card of an item with neither field is the card of one where both are null.
    assert page.locator(CARD.format("9")).evaluate(bare) == page.locator(CARD.format("2")).evaluate(bare)
    assert chips(page, "6", ".target") == [] and chips(page, "8", ".target") == []

    for item in ("2", "3", "9"):
        open_panel(page, item)
        assert page.locator("#f-drawer .dr-facts").count() == 0 and notes(page) == []
    open_panel(page, "6")
    assert "Target branch" not in facts(page)
    done(page)


def test_without_a_base_branch_to_compare_with_the_target_is_still_named(browser):
    page = open_board(browser, base=None)
    assert chips(page, "1", ".target") == [["→ try-x", "Its pull request goes into try-x"]]
    assert chips(page, "3", ".target") == [["→ main", "Its pull request goes into main"]]
    assert chips(page, "2") == []
    done(page)


def test_a_branch_name_that_is_markup_is_shown_as_text(browser):
    page = open_board(browser)
    assert chips(page, "10", ".target") == [[f"→ {AWKWARD}", f"Its pull request goes into {AWKWARD}"]]
    assert page.locator(f"{CARD.format('10')} .f-chip b").count() == 0
    open_panel(page, "10")
    assert facts(page) == {"Target branch": AWKWARD}
    done(page)


def test_a_branch_name_too_long_for_its_card_is_cut_short_there_and_read_whole_in_the_panel(browser):
    page = open_board(browser)
    inside = """([outer, inner]) => {
      const [a, b] = [document.querySelector(outer), document.querySelector(inner)].map((el) => el.getBoundingClientRect());
      return b.width > 0 && a.left <= b.left && b.right <= a.right;
    }"""
    card = CARD.format("12")
    assert chips(page, "12", ".target") == [[f"→ {LONG}", f"Its pull request goes into {LONG}"]]   # all of it is in the title
    assert page.evaluate(inside, [card, f"{card} .f-chip.target"])
    assert page.locator(f"{card} .f-chip.target .f-chip-text").evaluate("el => el.scrollWidth > el.clientWidth")   # it ends in an ellipsis

    open_panel(page, "12")
    assert facts(page)["Target branch"] == LONG and LONG in notes(page)[0]
    for named in ("#f-drawer .dr-facts .branch.wraps", "#f-drawer .dr-note .branch"):
        assert page.evaluate(inside, ["#f-drawer .dr-body", named])
        assert page.locator(named).evaluate("el => el.scrollWidth <= el.clientWidth")   # wrapped, with nothing cut off
    done(page)


def test_a_queued_item_with_a_bad_target_label_says_so_on_its_card_and_why_in_its_panel(browser):
    page = open_board(browser)
    assert chips(page, "4") == [["bad target label", REASON]]
    assert "warn" in page.get_attribute(f"{CARD.format('4')} .f-chip", "class").split()
    assert chips(page, "8") == [["PR #10", None]]             # it started before the label went bad: nothing is held up

    open_panel(page, "4")
    assert notes(page) == [f"Bad target label. {REASON} An agent will not start on this until the label is fixed."]
    assert "warn" in page.get_attribute("#f-drawer .dr-note", "class").split()
    assert "Target branch" not in facts(page)
    open_panel(page, "8")
    assert notes(page) == []
    done(page)


def test_the_see_all_list_says_which_queued_item_has_a_bad_target_label(browser):
    page = open_board(browser)
    page.click('.c-queued [data-see-all="queued"]')
    page.wait_for_selector('.f-all-row[data-item="4"]')
    state = lambda item: page.locator(f'.f-all-row[data-item="{item}"] .st .f-chip').evaluate(   # noqa: E731
        "c => [c.innerText.trim(), c.getAttribute('title'), c.classList.contains('warn')]")
    assert state("4") == ["bad target label", REASON, True]
    assert state("2") == ["queued", None, False] and state("1") == ["queued", None, False]
    chip, cell = (page.locator(f'.f-all-row[data-item="4"] .st{inner}').bounding_box() for inner in (" .f-chip", ""))
    assert chip["x"] + chip["width"] <= cell["x"] + cell["width"] + 0.5   # the chip fits the list's state column
    done(page)


def test_a_conflict_note_names_the_branch_the_pull_request_goes_into(browser):
    page = open_board(browser)
    open_panel(page, "5")                                     # its own target
    assert notes(page) == ["Merge conflict. Pull request #7 no longer merges cleanly. It is queued for an agent to merge try-x in and re-run the checks."]
    open_panel(page, "6")                                     # no target: the project's base branch
    assert notes(page) == ["Merge conflict. An agent is merging main into this branch and resolving the conflicts."]
    assert page.inner_text("#f-drawer .dr-note .branch") == "main"
    done(page)


def test_a_conflict_note_keeps_its_old_words_when_no_branch_is_known(browser):
    page = open_board(browser, base=None)
    open_panel(page, "6")
    assert notes(page) == ["Merge conflict. An agent is merging the base branch into this branch and resolving the conflicts."]
    open_panel(page, "5")                                     # the item's own target needs no project to be named
    assert "to merge try-x in and re-run the checks" in notes(page)[0]
    done(page)


@pytest.mark.parametrize("base, title", [("try-x", "It conflicts with try-x"), (AWKWARD, f"It conflicts with {AWKWARD}"),
                                         ("", "It conflicts with the base branch")])
def test_the_review_views_merge_button_names_the_branch_the_pull_request_conflicts_with(browser, base, title):
    review = {"diff": "", "base": base, "checks": [], "state": "open", "pr_number": 9, "mergeable": False, "source": "pull request"}
    page = open_board(browser, review=review)
    open_panel(page, "7")
    page.click('#f-drawer [data-item-action="review"]')
    merge = '#f-review-foot [data-rv="merge"]'
    page.wait_for_selector(merge)
    assert page.is_disabled(merge) and page.get_attribute(merge, "title") == title
    done(page)


def test_a_pull_request_that_merges_cleanly_has_a_merge_button_that_says_nothing_of_a_conflict(browser):
    review = {"diff": "", "base": "try-x", "checks": [], "state": "open", "pr_number": 9, "mergeable": True, "source": "pull request"}
    page = open_board(browser, review=review)
    open_panel(page, "7")
    page.click('#f-drawer [data-item-action="review"]')
    merge = '#f-review-foot [data-rv="merge"]'
    page.wait_for_selector(merge)
    assert page.is_enabled(merge) and page.get_attribute(merge, "title") is None
    assert "pull request #9 into try-x" in page.inner_text("#f-review-meta")
    done(page)
