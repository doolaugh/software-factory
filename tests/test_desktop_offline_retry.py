"""The "Try again" button of the screen that says the factory isn't reachable shows that it is checking: it is
disabled and spins beside "Checking…" from the click until the factory has answered, for half a second at the
least, so a retry that fails at once is still seen to have happened. An answer that hasn't come after 15 seconds
is no longer waited for: the button can be pressed again and the screen says what to check. The state is read
from F.busy each time the screen is drawn (renderOffline in factory.js), so the periodic refresh painting it
again leaves it checking. The real index.html, styles.css, app.js and factory.js in a headless Chromium with the
Python side stubbed, and the page's clock stopped so the test says how much time passes. Skipped where
Playwright has no browser to run."""

from pathlib import Path

import pytest

pytest.importorskip("playwright.sync_api")

UI = Path(__file__).parent.parent / "desktop" / "ui"

DOWN = "Couldn't reach AWS: Could not connect to the endpoint URL"
WIFI_OFF = "Couldn't reach AWS: the wifi is off"

# What app.js and factory.js ask the Python side for (window.pywebview.api); anything else answers {}.
# factory_overview answers the way window.how says: "down" (not connected, with an error), "raises", "up"
# (connected, one project), or "hangs": no answer until window.answerLate() gives every call left waiting one.
BRIDGE = """
const project = { id: "demo", repo_url: "https://github.com/acme/demo", tracker_type: "github", trigger_label: "agent", max_agents: 2,
                  busy: 0, paused: false, has_backlog: true, counts: { READY: 0, CLAIMED: 0, RUNNING: 0, IN_REVIEW: 0, FAILED: 0 } };
const answers = {
  down: () => ({ connected: false, error: %r }),
  up: () => ({ connected: true, paused: false, projects: [{ ...project }], working: [], needs: [] }),
};
window.how = "down"; window.asked = 0; window.waiting = [];
window.answerLate = (how) => { for (const resolve of window.waiting.splice(0)) resolve(answers[how]()); };
const backend = {
  get_settings: async () => ({ arn: "arn:aws:bedrock-agentcore:us-east-1:1:runtime/demo", region: "us-east-1", ui: {} }),
  list_sessions: async () => [], recent_repos: async () => [],
  check_connection: async () => ({ account: "1", runtime: { status: "READY" } }),
  factory_overview: () => {
    window.asked++;
    if (window.how === "hangs") return new Promise((resolve) => window.waiting.push(resolve));
    if (window.how === "raises") return Promise.reject(new Error(%r));
    return Promise.resolve(answers[window.how]());
  },
  factory_board: async () => ({ items: [], hidden_done: 0 }),
  factory_backlog: async () => ({ supported: true, issues: [] }),
};
window.pywebview = { api: new Proxy(backend, { get: (target, name) => target[name] || (async () => ({})) }) };
""" % (DOWN, "RuntimeError: " + WIFI_OFF)

LOOK = """(selector) => {
  const el = document.querySelector(selector);
  return el && { label: el.textContent.trim(), spinner: !!el.querySelector(".spinner"), busy: el.getAttribute("aria-busy") === "true",
                 disabled: el.matches(":disabled") };
}"""
IDLE = {"label": "Try again", "spinner": False, "busy": False, "disabled": False}
CHECKING = {"label": "Checking…", "spinner": True, "busy": True, "disabled": True}
TRY_AGAIN, MESSAGE = '#f-offline [data-f="reload"]', "#f-offline-msg"
POLL_MS, MIN_MS, TIMEOUT_MS = 5000, 500, 15000


def open_unreachable(browser):
    """The app as it opens when the factory can't be reached, with the page's clock stopped once that screen is
    up: from here a timer runs only when the test lets time pass."""
    page = browser.new_page(viewport={"width": 1100, "height": 700})
    page.errors = []
    page.on("pageerror", lambda e: page.errors.append(str(e)))
    page.clock.install()
    page.add_init_script(BRIDGE)
    page.goto((UI / "index.html").as_uri())
    page.wait_for_selector("#f-offline", state="visible")
    page.clock.pause_at(page.evaluate("Date.now()") / 1000 + 1)
    assert button(page) == IDLE and page.inner_text(MESSAGE) == DOWN
    return page


def button(page):
    return page.evaluate(LOOK, TRY_AGAIN)


def press(page, how):
    """Press "Try again", the factory answering (or not) the way `how` says."""
    page.evaluate("(how) => { window.how = how; }", how)
    page.click(TRY_AGAIN)


def asked(page):
    return page.evaluate("window.asked")


def test_an_answer_that_never_comes_is_waited_for_15_seconds_then_the_button_is_back_and_the_screen_says_so(browser):
    page = open_unreachable(browser)
    before = asked(page)

    # Pressed: at once the button is a spinner beside "Checking…" and can't be pressed, and a press of it anyway
    # asks nothing more. The spinner is the size the other buttons' is, inside the button.
    press(page, "hangs")
    assert button(page) == CHECKING and page.inner_text(MESSAGE) == "Checking…"
    box = page.evaluate("""(selector) => {
      const el = document.querySelector(selector).getBoundingClientRect(), spinner = document.querySelector(`${selector} .spinner`).getBoundingClientRect();
      return { spinner: [spinner.width, spinner.height], inside: spinner.left >= el.left && spinner.right <= el.right };
    }""", TRY_AGAIN)
    assert box == {"spinner": [12, 12], "inside": True}
    page.click(TRY_AGAIN, force=True)
    assert asked(page) == before + 1

    # Until the 15 seconds are up it is still checking, the periodic refresh having come round meanwhile: once,
    # since the timer waits for the refresh it started (poll in factory.js), and that one isn't answered either.
    page.clock.run_for(TIMEOUT_MS - 1)
    assert button(page) == CHECKING and page.inner_text(MESSAGE) == "Checking…"
    assert asked(page) == before + 2

    # Then it stops waiting: the button is as it was, the keyboard back on it, and the screen says what happened.
    page.clock.run_for(1)
    assert button(page) == IDLE
    message = page.inner_text(MESSAGE)
    assert "15 seconds" in message and "internet connection" in message and message != DOWN
    assert page.evaluate("(selector) => document.activeElement === document.querySelector(selector)", TRY_AGAIN)
    assert page.is_visible("#f-offline") and page.is_visible('#f-offline [data-f="setup"]')

    # It can be pressed again, and that one is bounded the same way.
    press(page, "hangs")
    assert button(page) == CHECKING and page.inner_text(MESSAGE) == "Checking…"
    page.clock.run_for(TIMEOUT_MS)
    assert button(page) == IDLE and "15 seconds" in page.inner_text(MESSAGE)

    # An answer that comes after all is still used: connected, the screen gives way to the factory.
    page.evaluate("window.answerLate('up')")
    page.wait_for_selector("#f-main", state="visible")
    assert page.is_hidden("#f-offline")
    assert not page.errors


@pytest.mark.parametrize("how, error", [("down", DOWN), ("raises", WIFI_OFF)])
def test_a_retry_that_fails_at_once_is_still_seen_checking_then_shows_the_error(browser, how, error):
    page = open_unreachable(browser)

    # The answer is in before anything could be seen: the button says it is checking all the same, for half a second.
    press(page, how)
    assert button(page) == CHECKING and page.inner_text(MESSAGE) == "Checking…"
    page.clock.run_for(MIN_MS - 1)
    assert button(page) == CHECKING and page.inner_text(MESSAGE) == "Checking…"

    # Then it is a button again, and the screen says what the factory answered.
    page.clock.run_for(1)
    assert button(page) == IDLE and page.inner_text(MESSAGE) == error
    assert page.is_visible("#f-offline")

    # Nothing is left waiting to say the retry timed out.
    page.clock.run_for(TIMEOUT_MS)
    assert button(page) == IDLE and page.inner_text(MESSAGE) == error
    assert not page.errors


def test_a_retry_that_fails_after_a_while_shows_the_error_as_soon_as_it_is_in(browser):
    page = open_unreachable(browser)
    press(page, "hangs")
    page.clock.run_for(2000)
    assert button(page) == CHECKING

    page.evaluate("window.answerLate('down')")
    assert button(page) == IDLE and page.inner_text(MESSAGE) == DOWN
    assert not page.errors


def test_a_retry_that_connects_leaves_the_screen_for_the_factory(browser):
    page = open_unreachable(browser)
    press(page, "up")
    page.wait_for_selector("#f-main", state="visible")
    assert page.is_hidden("#f-offline")
    assert "demo" in page.inner_text("#f-project-list")

    # Unreachable again later, the screen is back with a button that can be pressed.
    page.evaluate("window.how = 'down'")
    page.clock.run_for(POLL_MS)
    page.wait_for_selector("#f-offline", state="visible")
    assert button(page) == IDLE and page.inner_text(MESSAGE) == DOWN
    assert not page.errors


def test_the_periodic_refresh_painting_the_screen_again_leaves_the_button_checking(browser):
    page = open_unreachable(browser)
    press(page, "hangs")
    before = asked(page)

    # The refresh comes round during the retry and is told what the screen said before: not connected, the
    # earlier error. It paints the screen again, which still says the retry is under way.
    page.evaluate("window.how = 'down'")
    page.clock.run_for(POLL_MS)
    assert asked(page) == before + 1
    assert button(page) == CHECKING and page.inner_text(MESSAGE) == "Checking…"
    # So does a refresh for any other reason (the window coming back to the front).
    page.evaluate("document.dispatchEvent(new Event('visibilitychange'))")
    assert asked(page) == before + 2
    assert button(page) == CHECKING and page.inner_text(MESSAGE) == "Checking…"

    # The retry's own answer ends it.
    page.evaluate("window.answerLate('down')")
    assert button(page) == IDLE and page.inner_text(MESSAGE) == DOWN
    assert not page.errors
