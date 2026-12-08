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
# And the ones that wait for another item (`blocked_by`), some of them only because a finished blocker was merged into
# another branch than theirs (`blocked_on`: blocker -> that branch). 14, 18, 20 and 22 are merged: into try-x, AWKWARD,
# LONG and try-x.
#   13 no target, waits for 14                 15 waits for 7, which is in review: blocked_on is {}
#   16 as 15, as the Python side answered before there was a blocked_on: no such field at all
#   17 targets release, waits for 2 (queued) and for 14, 22 and 18
#   19 no target, waits for 20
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
const merged = (id, title, branch) => item(id, "DONE", title, { target_branch: branch, merged: true });
const dep = (id, landed) => {
  const { title, status } = items.find((i) => i.item_id === id);
  return { item_id: id, title, status, url: "", open: null, ...(landed ? { landed_on: landed } : {}) };
};
items.push(merged("14", "Parser core", "try-x"), merged("18", "Parser fix", AWKWARD), merged("20", "Parser on a long branch", LONG),
           merged("22", "Parser tokens", "try-x"));
items.push(
  item("13", "READY", "Use the parser", { blocked_by: ["14"], blocked_on: { 14: "try-x" } }),
  item("15", "READY", "Waits for a review", { blocked_by: ["7"], blocked_on: {} }),
  item("16", "READY", "Waits for a review, as it was", { blocked_by: ["7"] }),
  item("17", "READY", "Release the parser", { target_branch: "release", blocked_by: ["2", "14", "22", "18"],
                                              blocked_on: { 14: "try-x", 22: "try-x", 18: AWKWARD } }),
  item("19", "READY", "Use the long branch", { blocked_by: ["20"], blocked_on: { 20: LONG } }),
);
const DEPS = { 13: [dep("14", "try-x")], 15: [dep("7")], 16: [dep("7")], 19: [dep("20", LONG)],
               17: [dep("2"), dep("14", "try-x"), dep("22", "try-x"), dep("18", AWKWARD)] };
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
  factory_item: async (pid, id) => ({ ...items.find((i) => i.item_id === id), deps: (DEPS[id] || []).map((d) => d.item_id), deps_detail: DEPS[id] || [],
                                      plan_detail: [], plan: [], artifacts: [] }),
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


# ---- waiting for a blocker that is finished, but merged into another branch -------------------------------------------

FINISHED = "merged if the factory is working on them, closed otherwise"
TIP = f"Starts when these are finished: {FINISHED}"
INSIDE = """([outer, inner]) => {
  const [a, b] = [document.querySelector(outer), document.querySelector(inner)].map((el) => el.getBoundingClientRect());
  return b.width > 0 && a.left <= b.left && b.right <= a.right + 0.5;
}"""


def dep_rows(page):
    """The panel's dependency rows: each one's words, and the branch it says the dependency was merged into."""
    return page.locator("#f-drawer .dr-links .dr-link").evaluate_all(
        "rows => rows.map((r) => [r.innerText.split(/\\s+/).join(' ').trim(), r.querySelector('.landed .branch')?.innerText ?? null])")


def test_an_item_waiting_for_a_blocker_merged_into_another_branch_says_which_on_its_card_and_in_its_panel(browser):
    page = open_board(browser)
    why = "#14 was merged into try-x: this starts only once try-x has been merged into main."
    assert chips(page, "13") == [["waiting on #14 (merged into try-x)", f"{TIP}. {why}"]]
    assert page.inner_text('.board .c-done .f-card[data-item="14"] .f-id') == "#14"   # the blocker is there to see, Done

    open_panel(page, "13")
    assert notes(page) == [f"Waiting on #14 (merged into try-x) to be finished before an agent starts: {FINISHED}. {why}"]
    assert page.locator("#f-drawer .dr-note .branch").all_inner_texts() == ["try-x", "try-x", "try-x", "main"]
    assert dep_rows(page) == [["#14 Parser core merged into try-x Done", "try-x"]]
    assert page.get_attribute("#f-drawer .dr-link .landed", "title") == "Finished for this item once try-x has been merged into main"
    assert page.locator("#f-drawer .dr-facts").count() == 0   # the item itself has no target to show
    done(page)


def test_each_branch_a_blocker_was_merged_into_is_named_with_the_items_own_target_as_where_it_has_to_arrive(browser):
    page = open_board(browser)
    waits = f"#2, #14 (merged into try-x), #22 (merged into try-x), #18 (merged into {AWKWARD})"
    why = (f"#14, #22 were merged into try-x: this starts only once try-x has been merged into release. "
           f"#18 was merged into {AWKWARD}: this starts only once {AWKWARD} has been merged into release.")
    assert chips(page, "17", ".warn") == [[f"waiting on {waits}", f"{TIP}. {why}"]]
    assert page.locator(f"{CARD.format('17')} .f-chip b").count() == 0     # a branch name that is markup is text
    assert page.evaluate(INSIDE, [CARD.format("17"), f"{CARD.format('17')} .f-chip.warn"])

    open_panel(page, "17")
    assert notes(page) == [f"Waiting on {waits} to be finished before an agent starts: {FINISHED}. {why}"]
    assert page.locator("#f-drawer .dr-note b").count() == 0
    assert dep_rows(page) == [["#2 Plain task Queued", None], ["#14 Parser core merged into try-x Done", "try-x"],
                              ["#22 Parser tokens merged into try-x Done", "try-x"], [f"#18 Parser fix merged into {AWKWARD} Done", AWKWARD]]
    assert page.locator("#f-drawer .dr-link b").count() == 0
    done(page)


def test_without_a_base_branch_to_name_the_blockers_branch_is_still_named(browser):
    page = open_board(browser, base=None)
    why = "#14 was merged into try-x: this starts only once try-x has been merged into the base branch."
    assert chips(page, "13") == [["waiting on #14 (merged into try-x)", f"{TIP}. {why}"]]
    open_panel(page, "13")
    assert notes(page)[0].endswith(f"{FINISHED}. {why}")
    assert page.get_attribute("#f-drawer .dr-link .landed", "title") == "Finished for this item once try-x has been merged into the base branch"
    done(page)


def test_an_item_waiting_for_a_blocker_that_is_not_finished_reads_as_it_always_did(browser):
    page = open_board(browser)
    bare = """(card) => {
      const copy = card.cloneNode(true);
      copy.removeAttribute("data-item");
      for (const own of copy.querySelectorAll(".f-id, .f-card-title")) own.textContent = "";
      return copy.outerHTML;
    }"""
    for item in ("15", "16"):                                 # blocked_on is {}, and there is no blocked_on at all
        assert chips(page, item) == [["waiting on #7", TIP]]
    assert page.locator(CARD.format("16")).evaluate(bare) == page.locator(CARD.format("15")).evaluate(bare)
    # The chip is, to the letter, what the card had before there was a blocked_on.
    lock = page.locator(f"{CARD.format('16')} .f-chip svg").evaluate("svg => svg.outerHTML")
    assert page.locator(f"{CARD.format('16')} .f-chip").evaluate("chip => chip.outerHTML") == (
        f'<span class="f-chip warn" title="{TIP}">{lock}<span class="f-chip-text">waiting on #7</span></span>')

    for item in ("15", "16"):
        open_panel(page, item)
        assert notes(page) == [f"Waiting on #7 to be finished before an agent starts: {FINISHED}."]
        assert page.locator("#f-drawer .dr-note .branch").count() == 0
        assert dep_rows(page) == [["#7 Parser in review In review", None]]
        assert page.locator("#f-drawer .dr-link .landed").count() == 0
    done(page)


def test_the_see_all_list_names_the_branch_a_finished_blocker_was_merged_into(browser):
    page = open_board(browser)
    page.click('.c-queued [data-see-all="queued"]')
    page.wait_for_selector('.f-all-row[data-item="13"]')
    state = lambda item: page.locator(f'.f-all-row[data-item="{item}"] .st .f-chip').evaluate(   # noqa: E731
        "c => [c.innerText.trim(), c.getAttribute('title')]")
    assert state("13") == ["waiting on #14 (merged into try-x)",
                           f"{TIP}. #14 was merged into try-x: this starts only once try-x has been merged into main."]
    assert state("15") == ["waiting on #7", TIP] and state("16") == ["waiting on #7", TIP]
    for item in ("13", "17", "19"):
        chip, cell = (page.locator(f'.f-all-row[data-item="{item}"] .st{inner}').bounding_box() for inner in (" .f-chip", ""))
        assert chip["x"] + chip["width"] <= cell["x"] + cell["width"] + 0.5   # however long, the chip fits the list's state column
    done(page)


def test_a_blockers_branch_name_too_long_for_its_place_stays_inside_the_card_and_the_panel(browser):
    page = open_board(browser)
    card = CARD.format("19")
    why = f"#20 was merged into {LONG}: this starts only once {LONG} has been merged into main."
    assert chips(page, "19") == [[f"waiting on #20 (merged into {LONG})", f"{TIP}. {why}"]]   # all of it is in the title
    assert page.evaluate(INSIDE, [card, f"{card} .f-chip.warn"])
    assert page.locator(f"{card} .f-chip.warn .f-chip-text").evaluate("el => el.scrollWidth > el.clientWidth")   # it ends in an ellipsis

    open_panel(page, "19")
    assert notes(page) == [f"Waiting on #20 (merged into {LONG}) to be finished before an agent starts: {FINISHED}. {why}"]   # whole, wrapped
    assert page.evaluate(INSIDE, ["#f-drawer .dr-body", "#f-drawer .dr-note"])
    assert page.evaluate(INSIDE, ["#f-drawer .dr-note", "#f-drawer .dr-note .branch"])
    # What follows a name stays at its end, inside the note: no line starts with a bracket, a colon or a full stop.
    after = page.locator("#f-drawer .dr-note .kept").evaluate_all("""kept => kept.map((k) => {
      const range = document.createRange();
      range.selectNodeContents(k.lastChild);
      const [mark, name, note] = [range, k.querySelector(".branch"), k.closest(".dr-note")].map((x) => x.getBoundingClientRect());
      return [k.lastChild.textContent, mark.left >= name.right - 0.5 && mark.top < name.bottom && mark.right <= note.right];
    })""")
    assert after == [[")", True], [":", True], [".", True]]
    row = "#f-drawer .dr-links .dr-link"
    assert page.evaluate(INSIDE, ["#f-drawer .dr-body", row])
    for part in (".f-id", ".t", ".landed", ".status-pill"):   # the row still shows its number, some of its title, and its state
        assert page.evaluate(INSIDE, [row, f"{row} {part}"])
    assert page.get_attribute(f"{row} .landed", "title") == f"Finished for this item once {LONG} has been merged into main"
    assert page.evaluate("document.querySelector('#f-drawer .dr-body').scrollWidth <= document.querySelector('#f-drawer .dr-body').clientWidth")
    done(page)
