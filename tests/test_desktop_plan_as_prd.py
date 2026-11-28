"""The item panel offers "Plan as PRD" for a task that is queued or failed, and asks before doing
it. The real index.html, styles.css, app.js, factory.js and assistant.js in a headless Chromium
with the Python side stubbed. Skipped where Playwright has no browser to run."""

from pathlib import Path

import pytest

pytest.importorskip("playwright.sync_api")

UI = Path(__file__).parent.parent / "desktop" / "ui"

# What the pages ask the Python side for (window.pywebview.api); anything else answers {}.
BRIDGE = """
const item = (id, status, more = {}) => ({ item_id: id, title: `Item ${id}`, status, kind: "task", blocked_by: [], plan_issues: [],
                                           priority: 3, attempts: 0, created_at: 1700000000, updated_at: 1700000000, events: [], ...more });
const items = [
  item("1", "READY"), item("2", "FAILED", { attempts: 2, error: "ran out of budget", resume_attempt: 2 }), item("3", "FAILED", { attempts: 1 }),
  item("4", "RUNNING", { phase: "coding", claimed_at: 1700000000 }), item("5", "IN_REVIEW", { pr_number: 9 }),
  item("6", "READY", { kind: "prd" }), item("7", "FAILED", { kind: "prd" }),
  item("8", "READY", { pr_number: 4, pushed_rework: true }),       // sent back to change its pull request
];
const project = { id: "demo", repo_url: "https://github.com/acme/demo", tracker_type: "github", trigger_label: "agent", prd_label: "spec",
                  max_agents: 2, busy: 1, paused: false, has_backlog: true, counts: { READY: 3, IN_REVIEW: 1, FAILED: 3 } };
window.planned = [];
const backend = {
  get_settings: async () => ({ arn: "arn:aws:bedrock-agentcore:us-east-1:1:runtime/demo", region: "us-east-1", ui: {} }),
  list_sessions: async () => [], recent_repos: async () => [],
  check_connection: async () => ({ account: "1", runtime: { status: "READY" } }),
  factory_overview: async () => ({ connected: true, paused: false, projects: [project], working: [], needs: [] }),
  factory_board: async () => ({ items, hidden_done: 0 }),
  factory_backlog: async () => ({ supported: true, issues: [] }),
  factory_item: async (pid, id) => ({ ...items.find((i) => i.item_id === id), deps: [], deps_detail: [], plan_detail: [], plan: [], artifacts: [] }),
  factory_plan_as_prd: async (pid, id) => { window.planned.push([pid, id]); Object.assign(items.find((i) => i.item_id === id), { status: "READY", kind: "prd", attempts: 0 }); },
};
window.pywebview = { api: new Proxy(backend, { get: (target, name) => target[name] || (async () => ({})) }) };
"""
BUTTON = '#f-drawer [data-item-action="plan-prd"]'


@pytest.fixture
def page(browser):
    page = browser.new_page(viewport={"width": 1500, "height": 800})
    page.add_init_script(BRIDGE)
    page.goto((UI / "index.html").as_uri())
    page.wait_for_selector('.board .f-card[data-item="1"]')
    yield page
    page.close()


def open_item(page, item_id):
    page.click(f'.board .f-card[data-item="{item_id}"]')
    page.wait_for_function(f"document.querySelector('#f-drawer h3')?.textContent.includes('Item {item_id}')")


@pytest.mark.parametrize("item_id, offered", [("1", True), ("2", True), ("3", True), ("4", False), ("5", False), ("6", False),
                                              ("7", False), ("8", False)])
def test_plan_as_prd_is_offered_for_a_queued_or_failed_task_only(page, item_id, offered):
    open_item(page, item_id)
    assert page.locator(BUTTON).count() == (1 if offered else 0)
    if offered:
        assert page.inner_text(BUTTON) == "Plan as PRD"


def test_it_asks_first_and_does_nothing_when_the_person_declines(page):
    open_item(page, "1")
    page.click(BUTTON)
    page.wait_for_selector("#confirm-modal:not([hidden])")
    assert page.inner_text("#confirm-title") == "Plan #1 as a PRD?"
    body = page.inner_text("#confirm-body")
    assert "sub-tasks" in body and "“spec” label" in body
    assert "queued again" not in body and "carried" not in body      # it is queued already, and no agent has tried it
    page.click("#confirm-no")
    assert page.is_hidden("#confirm-modal") and page.evaluate("window.planned") == []
    assert page.locator(BUTTON).count() == 1


def test_confirming_for_a_failed_item_with_saved_work_says_it_is_not_carried_over_and_plans_it(page):
    open_item(page, "3")
    page.click(BUTTON)
    page.wait_for_selector("#confirm-modal:not([hidden])")
    assert "queued again" in page.inner_text("#confirm-body") and "carried" not in page.inner_text("#confirm-body")
    page.click("#confirm-no")

    open_item(page, "2")
    page.click(BUTTON)
    page.wait_for_selector("#confirm-modal:not([hidden])")
    body = page.inner_text("#confirm-body")
    assert "queued again" in body
    assert "The earlier agent’s unfinished changes will not be carried into the sub-tasks" in body and "progress note" in body
    page.click("#confirm-ok")
    page.wait_for_function("window.planned.length === 1")
    assert page.evaluate("window.planned") == [["demo", "2"]]
    # The panel now shows a queued PRD, which has no such button.
    page.wait_for_selector("#f-drawer .f-kind")
    page.wait_for_function(f"!document.querySelector('{BUTTON}')")
