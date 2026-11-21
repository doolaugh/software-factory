"""The Activity tab keeps its place while it refreshes: the real index.html and its scripts in a
headless Chromium with the Python side stubbed and the clock driven by the test. Skipped where
Playwright has no browser to run."""

import json
import time
from pathlib import Path

import pytest

sync_api = pytest.importorskip("playwright.sync_api")

UI = Path(__file__).parent.parent / "desktop" / "ui"
PROJECT = {"id": "demo", "repo_url": "https://github.com/acme/demo", "tracker": {"type": "github"}, "tracker_type": "github",
           "max_agents": 2, "busy": 0, "counts": {}, "usage": {"input_tokens": 0, "output_tokens": 0}, "created_at": "2024-01-01"}
OVERVIEW = {"connected": True, "paused": False, "projects": [PROJECT], "working": [], "needs": [], "defaults": {}}

# The Python side (window.pywebview.api): one project whose history is an event a minute, newest first.
BRIDGE = """
window.loads = 0;
window.feed = Array.from({ length: 60 }, (_, n) => (
  { kind: "phase", message: `step ${n}`, data: null, at: NOW - 60 * n, key: `e${n}`, item_id: "7", title: "Do a thing" }));
const backend = {
  get_settings: async () => ({ arn: "arn:aws:bedrock-agentcore:us-west-2:1:runtime/x", ui: {} }),
  list_sessions: async () => [], recent_repos: async () => [],
  factory_overview: async () => OVERVIEW,
  factory_board: async () => ({ project: OVERVIEW.projects[0], items: [], hidden_done: 0 }),
  factory_activity: async () => { window.loads++; return window.feed; },
};
window.pywebview = { api: new Proxy(backend, { get: (t, k) => t[k] || (async () => null) }) };
"""
FEED = "document.querySelector('.f-feed')"


@pytest.fixture(scope="module")
def browser():
    with sync_api.sync_playwright() as p:
        try:
            chromium = p.chromium.launch()
        except sync_api.Error as e:
            pytest.skip(f"no Chromium for Playwright: {str(e).splitlines()[0]}")
        yield chromium
        chromium.close()


def open_activity(browser):
    now = time.time()
    page = browser.new_page(viewport={"width": 1100, "height": 600})
    page.clock.install(time=now)   # the 5-second poll runs when the test says so
    page.add_init_script(f"const NOW = {now}, OVERVIEW = {json.dumps(OVERVIEW)};{BRIDGE}")
    page.goto((UI / "index.html").as_uri())
    page.click('[data-ftab="activity"]')
    page.wait_for_selector(".f-feed-row")
    assert page.evaluate(f"{FEED}.scrollHeight > {FEED}.clientHeight + 700")   # there is something to scroll
    return page


def test_the_feed_stays_where_it_was_scrolled_to_while_it_refreshes(browser):
    page = open_activity(browser)
    page.evaluate(f"{FEED}.scrollTop = 700")
    loads, before = page.evaluate("window.loads"), page.evaluate(f"{FEED}.innerHTML")

    # Nothing new happens, but half a minute on the "3m" beside each event has moved on and the feed is drawn again.
    page.clock.run_for(40_000)
    assert page.evaluate("window.loads") >= loads + 7
    assert page.evaluate(f"{FEED}.innerHTML") != before
    assert page.evaluate(f"{FEED}.scrollTop") == 700

    # A new event still shows up, and the feed stays put for that too.
    page.evaluate("window.feed = [{ ...window.feed[0], key: 'new', message: 'something new', at: Date.now() / 1000 }, ...window.feed]")
    page.clock.run_for(6_000)
    assert page.evaluate(f"{FEED}.querySelector('.f-feed-row').textContent").count("something new") == 1
    assert page.evaluate(f"{FEED}.scrollTop") == 700
    page.close()


def test_coming_back_to_the_activity_tab_starts_at_the_top(browser):
    page = open_activity(browser)
    page.evaluate(f"{FEED}.scrollTop = 700")
    page.click('[data-ftab="board"]')
    page.click('[data-ftab="activity"]')
    page.wait_for_selector(".f-feed-row")
    assert page.evaluate(f"{FEED}.scrollTop") == 0
    page.close()
