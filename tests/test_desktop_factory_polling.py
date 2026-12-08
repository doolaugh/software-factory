"""The Factory view's 5-second poll never runs twice at once: the timer waits for the refresh it started, for
half a minute at most, while a refresh the person asks for runs at once. The real index.html and its scripts in
a headless Chromium with the Python side stubbed and the clock driven by the test: `factory_overview` answers
when the test says so. Skipped where Playwright has no browser to run."""

import json
import time
from pathlib import Path

import pytest

pytest.importorskip("playwright.sync_api")

UI = Path(__file__).parent.parent / "desktop" / "ui"
PROJECT = {"id": "demo", "repo_url": "https://github.com/acme/demo", "tracker": {"type": "github"}, "tracker_type": "github",
           "max_agents": 2, "busy": 0, "counts": {}, "usage": {"input_tokens": 0, "output_tokens": 0}, "created_at": "2024-01-01"}
OVERVIEW = {"connected": True, "paused": False, "projects": [PROJECT], "working": [], "needs": [], "defaults": {}}
UNREACHABLE = {"connected": False, "error": "Couldn't reach AWS: Connect timeout on endpoint URL", "projects": [], "working": [], "needs": []}

# The Python side (window.pywebview.api). `window.asked` counts the calls of factory_overview. Each is answered at
# once with `window.overview`, until `window.held` is a list: from then on a call waits there, as the function that
# answers it, the way a call does while the backend waits for AWS.
BRIDGE = """
window.asked = 0; window.held = null;
const backend = {
  get_settings: async () => ({ arn: "arn:aws:bedrock-agentcore:us-west-2:1:runtime/x", ui: {} }),
  list_sessions: async () => [], recent_repos: async () => [],
  factory_overview: () => new Promise((resolve) => {
    window.asked++;
    if (window.held) window.held.push(resolve); else resolve(window.overview);
  }),
  factory_board: async () => ({ project: OVERVIEW.projects[0], items: [], hidden_done: 0 }),
};
window.pywebview = { api: new Proxy(backend, { get: (t, k) => t[k] || (async () => ({})) }) };
"""
POLL = 5_000
OFFLINE, MESSAGE, TRY_AGAIN = "#f-offline", "#f-offline-msg", '#f-offline [data-f="reload"]'
# How the "Try again" button looks: while its check is out it is disabled and spins beside "Checking…".
LOADING = """(selector) => {
  const el = document.querySelector(selector);
  return { label: el.textContent.trim(), spinner: !!el.querySelector(".spinner"), busy: el.getAttribute("aria-busy") === "true",
           disabled: el.matches(":disabled") };
}"""


def open_factory(browser, overview=OVERVIEW):
    """The Factory view once it has loaded, the timer not yet run, and every call of factory_overview from here on held."""
    page = browser.new_page(viewport={"width": 1100, "height": 600})
    page.errors = []
    page.on("pageerror", lambda e: page.errors.append(str(e)))
    page.clock.install(time=time.time())   # the 5-second poll runs when the test says so
    page.add_init_script(f"const OVERVIEW = {json.dumps(OVERVIEW)}; window.overview = {json.dumps(overview)};{BRIDGE}")
    page.goto((UI / "index.html").as_uri())
    page.wait_for_selector(".board" if overview["connected"] else f"{OFFLINE}:not([hidden])")
    page.evaluate("window.held = []")
    return page


def asked(page):
    return page.evaluate("window.asked")


def answer(page, n, overview=OVERVIEW):
    """The nth held call of factory_overview returns."""
    page.evaluate("([n, overview]) => window.held[n](overview)", [n, overview])


def test_the_timer_does_not_start_a_refresh_while_the_one_it_started_is_out_and_does_once_it_is_back(browser):
    page = open_factory(browser)
    before = asked(page)
    page.clock.run_for(POLL)
    assert asked(page) == before + 1                 # the first tick asks
    page.clock.run_for(4 * POLL)
    assert asked(page) == before + 1                 # four more intervals, and nothing more was asked: the first is still out
    answer(page, 0)
    page.clock.run_for(POLL)
    assert asked(page) == before + 2                 # it came back, so the next tick asks again
    page.clock.run_for(3 * POLL)
    assert asked(page) == before + 2                 # and that one is waited for in turn
    answer(page, 1, UNREACHABLE)                     # an answer that says AWS can't be reached is an answer too
    page.wait_for_selector(f"{OFFLINE}:not([hidden])")
    page.clock.run_for(POLL)
    assert asked(page) == before + 3 and page.errors == []
    page.close()


def test_try_again_and_a_refresh_after_an_action_run_at_once_while_a_poll_is_out(browser):
    page = open_factory(browser, UNREACHABLE)
    assert page.inner_text(MESSAGE) == UNREACHABLE["error"]
    before = asked(page)
    page.clock.run_for(POLL)
    assert asked(page) == before + 1                 # the timer's refresh, which doesn't come back
    assert page.inner_text(MESSAGE) == UNREACHABLE["error"]

    page.click(TRY_AGAIN)
    assert asked(page) == before + 2                 # asked at the click, not when the poll returns
    assert page.inner_text(MESSAGE) == "Checking…"   # and the screen says that it is checking, as does the button
    assert page.evaluate(LOADING, TRY_AGAIN) == {"label": "Checking…", "spinner": True, "busy": True, "disabled": True}
    page.evaluate("void window.Factory.refresh()")      # what the app does once something changed the factory's work
    assert asked(page) == before + 3
    page.clock.run_for(2 * POLL)
    assert asked(page) == before + 3                 # the timer still waits for its own

    answer(page, 1)                                  # Try again's check comes back: the factory is there
    page.wait_for_selector("#f-main:not([hidden])")
    assert page.is_hidden(OFFLINE) and page.errors == []
    page.clock.run_for(POLL)
    assert asked(page) == before + 3                 # that was not the timer's refresh coming back
    answer(page, 0)
    page.clock.run_for(POLL)
    assert asked(page) == before + 4
    page.close()


def test_a_poll_that_has_not_come_back_after_thirty_seconds_no_longer_holds_the_next_one_back(browser):
    page = open_factory(browser)
    before = asked(page)
    page.clock.run_for(POLL)
    assert asked(page) == before + 1                 # asked 5 seconds in
    page.clock.run_for(25_000)
    assert asked(page) == before + 1                 # 25 seconds without an answer: still waiting
    page.clock.run_for(POLL)
    assert asked(page) == before + 2                 # 30 seconds: the next tick asks
    answer(page, 0)                                  # the one given up on comes back late
    page.clock.run_for(25_000)
    assert asked(page) == before + 2                 # which doesn't let a third start: the second is still out, and has its own 30 seconds
    page.clock.run_for(POLL)
    assert asked(page) == before + 3
    answer(page, 2)
    page.clock.run_for(POLL)
    assert asked(page) == before + 4 and page.errors == []   # and polling goes on as usual once one is answered
    page.close()
