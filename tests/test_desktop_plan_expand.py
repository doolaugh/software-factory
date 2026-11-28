"""A sub-task of a PRD's plan that hasn't been released expands in the plan to show what its issue says in the
tracker now, without touching what is ticked for release. The real index.html, styles.css, app.js and factory.js
in a headless Chromium with the Python side stubbed and the clock driven by the test. Skipped where Playwright
has no browser to run."""

import time
from pathlib import Path

import pytest

pytest.importorskip("playwright.sync_api")

UI = Path(__file__).parent.parent / "desktop" / "ui"

# What app.js and factory.js ask the Python side for (window.pywebview.api); anything else answers {}.
# Item 1 is a planned PRD: task "a" became #10 and is released, "b" and "c" became #11 and #12 and wait for approval,
# and no issue was created for "d". Item 2 is a PRD whose plan was lost: it only knows which issues it made.
# window.tracker is what the tracker holds, window.asked every read of it, window.down a tracker that fails.
BRIDGE = """
const item = (id, status, more = {}) => ({ item_id: id, title: `Item ${id}`, status, kind: "task", blocked_by: [], plan_issues: [], labels: [],
                                           priority: 3, attempts: 0, created_at: NOW, updated_at: NOW, ...more });
const items = [item("1", "PLANNED", { kind: "prd", title: "Things, end to end", plan_issues: ["10", "11", "12"] }),
               item("2", "PLANNED", { kind: "prd", title: "An older PRD", plan_issues: ["10", "11"] }),
               item("10", "READY", { title: "Add the schema" })];
const task = (key, title, issue_id, more = {}) => ({ key, title, issue_id, size: "S", depends_on: [], status: null, description: `Planned: ${title}.`,
                                                     acceptance_criteria: [`${title} works`], files: [`src/${key}.py`], ...more });
const plan = [task("a", "Add the schema", "10", { status: "READY" }), task("b", "Add the endpoint", "11", { depends_on: ["a"] }),
              task("c", "Add the page", "12", { depends_on: ["b"], size: "M" }),
              task("d", "Write the docs", null, { description: "Explain **things** to people.", acceptance_criteria: ["The README covers things", "It has an example"], files: ["README.md"] })];
const sub = (id, status) => ({ item_id: id, title: status ? `Item ${id}` : null, status });
const details = {
  1: { deps: [], deps_detail: [], plan_detail: [sub("10", "READY"), sub("11", null), sub("12", null)], plan },
  2: { deps: [], deps_detail: [], plan_detail: [sub("10", "READY"), sub("11", null)], plan: [] },
  10: { deps: [], deps_detail: [], plan_detail: [], plan: [] },
};
const issue = (id, title, body) => ({ title, body, url: `https://github.com/acme/demo/issues/${id}`, labels: ["factory:proposed"], open: true });
window.tracker = {
  11: issue("11", "Add the endpoint", "Serve **/things** from the API.\\n\\n### Acceptance criteria\\n- [ ] It answers with the things\\n\\n### Likely files\\n- `src/api.py`\\n\\nSee https://example.com/spec\\n\\nDepends on #10\\nPart of #1 · size S"),
  12: issue("12", "Add the page", "Show the things.\\n\\n### Acceptance criteria\\n- [ ] The page lists them\\n\\n### Likely files\\n- `web/things.js`"),
};
window.asked = []; window.loads = 0; window.down = ""; window.opened = []; window.releases = [];
const project = { id: "demo", repo_url: "https://github.com/acme/demo", tracker_type: "github", trigger_label: "agent", max_agents: 2,
                  busy: 0, paused: false, has_backlog: true, counts: { READY: 1, IN_REVIEW: 0, FAILED: 0 } };
const backend = {
  get_settings: async () => ({ arn: "arn:aws:bedrock-agentcore:us-east-1:1:runtime/demo", region: "us-east-1", ui: {} }),
  list_sessions: async () => [], recent_repos: async () => [],
  check_connection: async () => ({ account: "1", runtime: { status: "READY" } }),
  factory_overview: async () => ({ connected: true, paused: false, projects: [project], working: [], needs: [] }),
  factory_board: async () => ({ items, hidden_done: 0 }),
  factory_backlog: async () => ({ supported: true, issues: [] }),
  // Each read of an item has one more line of history than the last, so every refresh draws the panel again.
  factory_item: async (pid, id) => ({ ...items.find((i) => i.item_id === id), ...details[id], artifacts: [],
                                      events: [{ kind: "phase", message: `read ${++window.loads}`, data: null, at: NOW, key: "e1" }] }),
  factory_issue: async (pid, id) => {
    window.asked.push(String(id));
    if (window.down) throw new Error(`RuntimeError: ${window.down}`);
    if (!window.tracker[id]) throw new Error(`KeyError: "The tracker has no issue '${id}'."`);
    return { ...window.tracker[id] };
  },
  factory_approve: (pid, id, picks) => { window.releases.push(picks); return new Promise(() => {}); },   // a release that never comes back
  open_url: async (url) => { window.opened.push(url); },
};
window.pywebview = { api: new Proxy(backend, { get: (target, name) => target[name] || (async () => ({})) }) };
"""

# Where the plan stands: each row's button and what is under it, what is ticked, and what the release button says.
PLAN = """() => {
  const rows = [...document.querySelectorAll("#f-drawer .plan-row")].map((row) => {
    const main = row.querySelector(".plan-main"), box = row.querySelector("input[type=checkbox]"), more = row.querySelector(".plan-more");
    return { title: main.querySelector(".t").textContent.trim(), expanded: main.getAttribute("aria-expanded"), disabled: main.disabled,
             chevron: !!main.querySelector("svg.chev"), ticked: box ? box.checked : null,
             controls: main.getAttribute("aria-controls"), region: more ? more.id : null, text: more ? more.innerText : null };
  });
  return { rows, release: document.querySelector("#f-drawer .plan-actions .btn")?.textContent.trim() || null };
}"""


def open_item(browser, item="1", width=1500):
    """The app with `item`'s panel open, the clock held so the 5-second refresh runs when the test says so."""
    now = time.time()
    page = browser.new_page(viewport={"width": width, "height": 700})
    page.errors = []
    page.on("pageerror", lambda e: page.errors.append(str(e)))
    page.clock.install(time=now)
    page.add_init_script(f"const NOW = {now};{BRIDGE}")
    page.goto((UI / "index.html").as_uri())
    show(page, item)
    return page


def show(page, item):
    page.click(f'.board .f-card[data-item="{item}"]')
    page.wait_for_selector(f'#f-drawer .dr-top .f-id:has-text("#{item}")')
    page.wait_for_selector("#f-drawer .timeline .tl")


def plan(page):
    return page.evaluate(PLAN)


def row(page, issue):
    """The button of the plan's row for `issue`."""
    return page.locator(f'#f-drawer .plan-main:has(.f-id:text-is("#{issue}"))')


def expand(page, issue):
    row(page, issue).click()
    page.wait_for_selector(f"#f-drawer #plan-more-i_{issue} .plan-body")


def done(page):
    assert page.errors == []
    page.close()


def test_a_proposed_sub_task_expands_to_show_its_issue_and_collapses_again(browser):
    page = open_item(browser)
    released, endpoint, later, uncreated = plan(page)["rows"]
    # Only what hasn't been released expands; nothing in the plan is a dead button any more.
    assert (released["expanded"], released["chevron"], released["ticked"]) == (None, False, None)
    for proposed in (endpoint, later, uncreated):
        assert (proposed["expanded"], proposed["chevron"], proposed["disabled"], proposed["text"]) == ("false", True, False, None)
    assert (endpoint["ticked"], later["ticked"], uncreated["ticked"]) == (True, True, None)
    assert plan(page)["release"] == "Release 2 of 2" and page.evaluate("window.asked") == []

    expand(page, 11)
    now = plan(page)
    endpoint = now["rows"][1]
    assert endpoint["expanded"] == "true" and endpoint["controls"] == endpoint["region"] == "plan-more-i_11"
    for said in ("Serve /things from the API.", "Acceptance criteria", "It answers with the things", "Likely files", "src/api.py", "Open in GitHub Issues"):
        assert said in endpoint["text"]
    assert page.locator("#plan-more-i_11 .plan-body strong").inner_text() == "/things"        # Markdown, as in the Description
    assert [r["expanded"] for r in now["rows"]] == [None, "true", "false", "false"]            # the other rows are as they were
    assert [r["ticked"] for r in now["rows"]] == [None, True, True, None] and now["release"] == "Release 2 of 2"
    assert page.evaluate("window.asked") == ["11"]

    # The expanded area is the plan's full width, and as tall as what it says: it scrolls with the panel.
    box = page.evaluate("""() => {
      const more = document.querySelector("#plan-more-i_11"), row = more.closest(".plan-row"), list = row.closest(".plan");
      const [m, r, l] = [more, row, list].map((el) => el.getBoundingClientRect());
      return { inset: [m.left - r.left, r.right - m.right], row: [r.left - l.left, l.right - r.right], cut: more.scrollHeight - more.clientHeight,
               scrolls: getComputedStyle(more).overflowY, under: m.top - row.querySelector(".plan-main").getBoundingClientRect().bottom };
    }""")
    assert box["inset"] == [10, 10] and all(edge < 2 for edge in box["row"])                  # the row's own padding, inside the list's border
    assert box["cut"] == 0 and box["scrolls"] == "visible" and box["under"] > 0

    page.click("#plan-more-i_11 .plan-open")
    page.click("#plan-more-i_11 .plan-body a")
    assert page.evaluate("window.opened") == ["https://github.com/acme/demo/issues/11", "https://example.com/spec"]

    row(page, 11).click()
    page.wait_for_selector("#plan-more-i_11", state="detached")
    assert plan(page) == {**now, "rows": [now["rows"][0], {**endpoint, "expanded": "false", "controls": None, "region": None, "text": None}, *now["rows"][2:]]}
    done(page)


def test_a_released_sub_task_still_opens_its_own_panel(browser):
    page = open_item(browser)
    expand(page, 11)
    row(page, 10).click()
    page.wait_for_selector('#f-drawer .dr-top .f-id:has-text("#10")')
    assert page.inner_text("#f-drawer h3") == "Add the schema" and page.locator("#f-drawer .plan-row").count() == 0
    done(page)


def test_rows_stay_open_through_the_panels_refresh_without_asking_the_tracker_again(browser):
    page = open_item(browser)
    expand(page, 11)
    expand(page, 12)
    row(page, 11).focus()
    before, loads = plan(page), page.evaluate("window.loads")
    assert [r["expanded"] for r in before["rows"]] == [None, "true", "true", "false"]
    assert "It answers with the things" in before["rows"][1]["text"] and "The page lists them" in before["rows"][2]["text"]

    page.evaluate("window.tracker[11].body = 'Edited in the tracker.'")
    page.clock.run_for(16_000)                                       # three refreshes, each drawing the panel again
    page.wait_for_selector(f'#f-drawer .timeline .tl:has-text("read {loads + 3}")')
    assert plan(page) == before and page.evaluate("window.asked") == ["11", "12"]
    assert page.evaluate("document.activeElement.dataset.planToggle") == "i:11"   # and the keyboard is where it was

    # Collapsed and expanded again in the same panel, it is what was read; opened again, the panel reads the tracker anew.
    row(page, 11).click()
    row(page, 11).click()
    assert plan(page) == before and page.evaluate("window.asked") == ["11", "12"]
    page.click('#f-drawer [data-item-action="close"]')
    show(page, 1)
    assert [r["expanded"] for r in plan(page)["rows"]] == [None, "false", "false", "false"]
    expand(page, 11)
    assert plan(page)["rows"][1]["text"].startswith("Edited in the tracker.") and page.evaluate("window.asked") == ["11", "12", "11"]
    done(page)


def test_reading_a_sub_task_and_picking_it_for_release_are_separate(browser):
    page = open_item(browser)
    ticked = lambda: [r["ticked"] for r in plan(page)["rows"]]   # noqa: E731
    page.uncheck('#f-drawer [data-plan-pick="12"]')              # ticking never expands
    assert ticked() == [None, True, False, None] and plan(page)["release"] == "Release 1 of 2"
    assert [r["expanded"] for r in plan(page)["rows"]] == [None, "false", "false", "false"]

    expand(page, 12)                                             # and expanding never ticks, whichever way the box is
    expand(page, 11)
    assert ticked() == [None, True, False, None] and plan(page)["release"] == "Release 1 of 2"
    row(page, 12).click()
    page.wait_for_selector("#plan-more-i_12", state="detached")
    assert ticked() == [None, True, False, None] and plan(page)["release"] == "Release 1 of 2"
    page.check('#f-drawer [data-plan-pick="12"]')
    assert ticked() == [None, True, True, None] and [r["expanded"] for r in plan(page)["rows"]] == [None, "true", "false", "false"]

    # While the release is on its way the boxes are held, and the rows still open and close.
    page.click('#f-drawer [data-item-action="approve-some"]')
    page.wait_for_selector('#f-drawer .plan-actions .btn:has-text("Releasing…")')
    assert page.evaluate("window.releases") == [["11", "12"]] and page.is_disabled('#f-drawer [data-plan-pick="12"]')
    expand(page, 12)
    row(page, 11).click()
    page.wait_for_selector("#plan-more-i_11", state="detached")
    assert [r["expanded"] for r in plan(page)["rows"]] == [None, "false", "true", "false"] and ticked() == [None, True, True, None]
    assert plan(page)["release"] == "Releasing…" and page.evaluate("window.releases") == [["11", "12"]]
    done(page)


def test_a_tracker_that_fails_says_so_under_the_row_with_a_way_to_try_again(browser):
    page = open_item(browser)
    page.evaluate("window.down = 'GitHub answered 502'")
    row(page, 11).click()
    page.wait_for_selector("#plan-more-i_11 .plan-fail")
    assert page.inner_text("#plan-more-i_11 .plan-fail span") == "Couldn’t read #11 from GitHub Issues: GitHub answered 502"
    assert page.locator("#plan-more-i_11 .plan-body, #plan-more-i_11 .spinner").count() == 0
    assert plan(page)["rows"][1]["ticked"] is True and plan(page)["release"] == "Release 2 of 2"

    page.clock.run_for(6_000)                                    # a refresh doesn't try again on its own
    page.wait_for_selector('#f-drawer .timeline .tl:has-text("read 2")')
    assert page.evaluate("window.asked") == ["11"] and page.locator("#plan-more-i_11 .plan-fail").count() == 1

    page.focus('#plan-more-i_11 [data-plan-retry="11"]')         # still failing: it says so again
    page.keyboard.press("Enter")
    page.wait_for_function("window.asked.length === 2")
    page.wait_for_selector("#plan-more-i_11 .plan-fail")
    assert page.evaluate("document.activeElement.dataset.planToggle") == "i:11"   # the button went with the message: the row has the keyboard

    page.evaluate("window.down = ''")
    page.click('#plan-more-i_11 [data-plan-retry="11"]')
    page.wait_for_selector("#plan-more-i_11 .plan-body")
    assert "It answers with the things" in plan(page)["rows"][1]["text"] and page.evaluate("window.asked") == ["11", "11", "11"]
    assert page.locator("#plan-more-i_11 .plan-fail").count() == 0

    page.evaluate("delete window.tracker[12]")                   # an issue deleted in the tracker
    row(page, 12).click()
    page.wait_for_selector("#plan-more-i_12 .plan-fail")
    assert page.inner_text("#plan-more-i_12 .plan-fail span") == "Couldn’t read #12 from GitHub Issues: The tracker has no issue '12'."
    done(page)


def test_the_issue_is_shown_while_it_loads_and_when_it_is_closed_or_renamed(browser):
    page = open_item(browser)
    page.evaluate("""() => {
      const read = window.pywebview.api.factory_issue;
      window.pywebview.api.factory_issue = (...args) => new Promise((answer) => { window.answer = () => answer(read(...args)); });
      Object.assign(window.tracker[12], { open: false, title: "Add the things page", body: "" });
    }""")
    row(page, 12).click()
    page.wait_for_selector("#plan-more-i_12 .plan-wait .spinner")
    assert page.get_attribute("#plan-more-i_12", "aria-busy") == "true" and row(page, 12).get_attribute("aria-expanded") == "true"
    page.evaluate("window.answer()")
    page.wait_for_selector("#plan-more-i_12 .plan-state")
    assert page.inner_text("#plan-more-i_12 .plan-state") == "This issue has been closed in GitHub Issues."
    assert page.inner_text("#plan-more-i_12 .plan-title") == "Add the things page"        # the tracker's title, where it isn't the plan's
    assert "No description." in page.inner_text("#plan-more-i_12") and page.get_attribute("#plan-more-i_12", "aria-busy") is None
    assert page.locator("#plan-more-i_12 .spinner").count() == 0
    done(page)


def test_a_task_with_no_issue_yet_expands_to_what_the_planner_wrote(browser):
    page = open_item(browser)
    page.click('#f-drawer .plan-main:has-text("Write the docs")')
    page.wait_for_selector("#plan-more-k_d .plan-body")
    docs = plan(page)["rows"][3]
    assert docs["expanded"] == "true" and docs["controls"] == "plan-more-k_d" and docs["ticked"] is None
    for said in ("No issue has been created for this task yet", "Explain things to people.", "Acceptance criteria", "The README covers things",
                 "It has an example", "Likely files", "README.md"):
        assert said in docs["text"]
    assert page.evaluate("window.asked") == [] and page.locator("#plan-more-k_d .plan-open").count() == 0   # nothing to read or open in the tracker
    page.click('#f-drawer .plan-main:has-text("Write the docs")')
    page.wait_for_selector("#plan-more-k_d", state="detached")
    done(page)


def test_a_row_is_reached_and_worked_with_the_keyboard(browser):
    page = open_item(browser)
    page.focus('#f-drawer [data-plan-pick="11"]')
    page.keyboard.press("Tab")                                   # from a row's checkbox to its button
    held = "() => [document.activeElement.dataset.planToggle, document.activeElement.getAttribute('aria-expanded')]"
    assert page.evaluate(held) == ["i:11", "false"]
    page.keyboard.press("Enter")
    page.wait_for_selector("#plan-more-i_11 .plan-body")
    assert page.evaluate(held) == ["i:11", "true"]              # drawn again, the row still has the keyboard
    page.keyboard.press("Tab")                                   # on into what it opened: the link in the issue's text, then the one to the tracker
    assert page.evaluate("document.activeElement.matches('#plan-more-i_11 .plan-body a')")
    page.keyboard.press("Tab")
    assert page.evaluate("document.activeElement.matches('#plan-more-i_11 .plan-open')")
    page.keyboard.press("Shift+Tab")
    page.keyboard.press("Shift+Tab")
    page.keyboard.press("Space")
    page.wait_for_selector("#plan-more-i_11", state="detached")
    assert page.evaluate(held) == ["i:11", "false"] and plan(page)["rows"][1]["ticked"] is True
    done(page)


def test_the_plain_sub_task_list_of_an_item_without_its_plan_expands_too(browser):
    page = open_item(browser, item="2")
    released, proposed = page.locator("#f-drawer .dr-links .dr-link").all()
    assert released.get_attribute("aria-expanded") is None and proposed.get_attribute("aria-expanded") == "false"
    assert proposed.is_enabled() and proposed.locator("svg.chev").count() == 1

    proposed.click()
    page.wait_for_selector("#f-drawer .dr-links #plan-more-i_11 .plan-body")
    proposed = page.locator('#f-drawer .dr-links .dr-link[data-plan-toggle="i:11"]')
    assert proposed.get_attribute("aria-expanded") == "true" and proposed.get_attribute("aria-controls") == "plan-more-i_11"
    text = page.inner_text("#plan-more-i_11")
    assert text.startswith("Add the endpoint") and "It answers with the things" in text and "Open in GitHub Issues" in text
    page.clock.run_for(6_000)
    page.wait_for_selector('#f-drawer .timeline .tl:has-text("read 2")')
    assert page.locator("#plan-more-i_11 .plan-body").count() == 1 and page.evaluate("window.asked") == ["11"]

    proposed.click()
    page.wait_for_selector("#plan-more-i_11", state="detached")
    page.click('#f-drawer .dr-links .dr-link[data-goto="10"]')   # a released one opens its panel, as before
    page.wait_for_selector('#f-drawer .dr-top .f-id:has-text("#10")')
    done(page)
