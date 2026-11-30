"""The Settings dialog's "Chat history": a checkbox and a number of days after which past conversations
are deleted when the app starts. Off by default, saved in place through `assistant_set_history_days`,
and put back to what is saved when a save is refused. The real index.html, styles.css and app.js in a
headless Chromium with the Python side stubbed. Skipped where Playwright has no browser to run."""

import json
from pathlib import Path

import pytest

pytest.importorskip("playwright.sync_api")

UI = Path(__file__).parent.parent / "desktop" / "ui"
REFUSAL = "Give a number of days between 1 and 3650, or turn it off."
KEPT = "Past conversations are kept until you delete them"

# What app.js asks the Python side for (window.pywebview.api); anything else answers {}. Every save that reaches
# it is kept in window.saves, and it refuses them all, as the real one refuses a bad number, while window.refuse is set.
# It takes window.slow milliseconds over one. The form's Save answers with the whole config file, as the real one does;
# window.calls has when each of the two began and ended.
BRIDGE = """
const config = { arn: "arn:aws:bedrock-agentcore:us-west-2:1:runtime/demo", region: "us-west-2", ui: {}, ...SAVED };
const backend = {
  get_settings: async () => ({ ...config }),
  save_settings: async () => { window.calls.push("form"); return { ...config }; },
  list_sessions: async () => [], recent_repos: async () => [],
  factory_overview: async () => ({ connected: true, paused: false, projects: [], working: [], needs: [] }),
  factory_mcp_command: async () => ({ command: "claude mcp add software-factory" }),
  factory_github_accounts: async () => ({ default: "acme", accounts: [{ login: "acme", default: true }] }),
  factory_default_model: async () => ({ model_id: "a-model" }), setup_models: async () => ({ models: [{ id: "a-model", name: "A model" }] }),
  assistant_set_history_days: async (days) => {
    window.saves.push(days);
    window.calls.push("days");
    if (window.slow) await new Promise((done) => setTimeout(done, window.slow));
    window.calls.push("days done");
    if (window.refuse) throw new Error("ValueError: " + REFUSAL);
    config.assistant_history_days = days;
    return days;
  },
};
window.pywebview = { api: new Proxy(backend, { get: (target, name) => target[name] || (async () => ({})) }) };
window.saves = [];
window.calls = [];
"""

# The field as a person finds it, what has been saved, and the toasts on screen.
STATE = """() => {
  const on = document.querySelector("#set-history-on"), days = document.querySelector("#set-history-days");
  const toasts = (kind) => [...document.querySelectorAll(`.toast.${kind}`)].map((t) => t.textContent.trim());
  return { on: on.checked, days: days.value, locked: days.disabled, busy: on.disabled, saves: window.saves, calls: window.calls,
           said: toasts("success"), errors: toasts("error"), open: !document.querySelector("#settings-modal").hidden,
           focus: document.activeElement.id || document.activeElement.tagName };
}"""


def open_settings(browser, **saved):
    page = browser.new_page(viewport={"width": 1100, "height": 900})
    page.errors = []
    page.on("pageerror", lambda e: page.errors.append(str(e)))
    page.add_init_script(f"const SAVED = {json.dumps(saved)}, REFUSAL = {json.dumps(REFUSAL)};{BRIDGE}")
    page.goto((UI / "index.html").as_uri())
    page.click("#settings-btn")
    page.wait_for_function("document.querySelector('#set-mcp').textContent")
    return page


def state(page, saves=None, toasts=None):
    """The field's state, once `saves` saves have reached the Python side and `toasts` toasts are up and it has settled."""
    if saves is not None:
        page.wait_for_function("(n) => window.saves.length === n", arg=saves)
    if toasts is not None:
        page.wait_for_function("(n) => document.querySelectorAll('.toast').length === n", arg=toasts)
    page.wait_for_function("!document.querySelector('#set-history-on').disabled")
    return page.evaluate(STATE)


def type_days(page, text):
    """As a person does it: the number typed over the old one, then on to the next control."""
    page.fill("#set-history-days", text)
    page.keyboard.press("Tab")


def looks(at):
    return at["on"], at["days"], at["locked"]


OFF, ON = (False, "90", True), (True, "90", False)


@pytest.mark.parametrize("saved", [{}, {"assistant_history_days": 0}, {"assistant_history_days": None},
                                   {"assistant_history_days": "30"}, {"assistant_history_days": True}])
def test_it_is_off_with_a_disabled_number_box_until_something_is_saved(browser, saved):
    page = open_settings(browser, **saved)   # what the app's start also reads as off
    at = state(page)
    assert looks(at) == OFF and at["saves"] == [] and at["said"] == [] and at["errors"] == [], at
    assert page.errors == []
    page.close()


def test_the_field_follows_default_model_and_says_what_it_does(browser):
    page = open_settings(browser)
    labels = page.locator("#settings-form .field > span").all_inner_texts()
    assert labels[labels.index("Default model") + 1] == "Chat history", labels
    field = page.locator("#settings-form .field", has=page.locator("#set-history-on"))
    assert " ".join(field.locator(".set-history").inner_text().split()) == "Delete past conversations not used for days"
    assert page.get_attribute("#set-history-days", "min") == "1" and page.get_attribute("#set-history-days", "max") == "3650"
    assert page.get_by_label("Delete past conversations not used for").get_attribute("id") == "set-history-on"

    help_text = field.locator("small").inner_text()
    for said in ("Off by default", "kept on this Mac until you delete them", "each time the app starts",
                 "from the next time it starts", "only past conversations",
                 "the current conversation of a project or item is never removed"):
        assert said in help_text, help_text

    # One line: the checkbox with its words, the number, "days"; inside the field, like the other fields.
    box = lambda selector: page.locator(selector).bounding_box()   # noqa: E731
    check, days, other = box("#set-history-on"), box("#set-history-days"), box("#set-arn")
    assert check["x"] < days["x"] and abs((check["y"] + check["height"] / 2) - (days["y"] + days["height"] / 2)) < 1
    assert other["x"] <= check["x"] and days["x"] + days["width"] < other["x"] + other["width"]
    assert page.errors == []
    page.close()


def test_the_dialog_with_the_field_scrolls_to_its_buttons_in_the_window_the_app_opens_in(browser):
    page = open_settings(browser)
    page.set_viewport_size({"width": 1280, "height": 840})   # desktop/app.py's window
    card = page.locator("#settings-modal .modal-card").bounding_box()
    assert card["y"] >= 0 and card["y"] + card["height"] <= 840, card
    for selector in ("#settings-form [type=submit]", "#test-conn", "#set-history-on", "#set-arn"):
        page.locator(selector).scroll_into_view_if_needed()
        at = page.locator(selector).bounding_box()
        assert card["y"] <= at["y"] and at["y"] + at["height"] <= card["y"] + card["height"], (selector, at, card)
    page.close()


def test_ticking_saves_the_number_shown_changing_it_saves_it_and_unticking_saves_zero(browser):
    page = open_settings(browser)
    page.check("#set-history-on")
    at = state(page, saves=1, toasts=1)
    assert looks(at) == ON and at["saves"] == [90], at
    assert at["said"] == ["Past conversations are deleted after 90 days without use"]

    type_days(page, "14")
    at = state(page, saves=2, toasts=2)
    assert looks(at) == (True, "14", False) and at["saves"] == [90, 14], at
    assert at["said"][-1] == "Past conversations are deleted after 14 days without use"

    type_days(page, "1")
    at = state(page, saves=3, toasts=3)
    assert at["saves"] == [90, 14, 1] and at["said"][-1] == "Past conversations are deleted after 1 day without use", at

    page.uncheck("#set-history-on")
    at = state(page, saves=4, toasts=4)
    assert looks(at) == OFF and at["saves"] == [90, 14, 1, 0] and at["said"][-1] == KEPT, at

    # In place: the dialog stayed open throughout, and the form's Save had no part in it.
    assert at["open"] and at["errors"] == [] and page.errors == []
    page.close()


def test_a_saved_number_shows_ticked_with_that_number(browser):
    page = open_settings(browser, assistant_history_days=30)
    at = state(page)
    assert looks(at) == (True, "30", False) and at["saves"] == [] and at["said"] == [], at   # showing it saves nothing
    assert page.errors == []
    page.close()


def test_a_save_the_python_side_refuses_puts_the_control_back(browser):
    page = open_settings(browser)
    page.evaluate("window.refuse = true")
    page.click("#set-history-on")   # not check(): it is put back, which check() takes for a click that did nothing
    at = state(page, saves=1, toasts=1)
    assert looks(at) == OFF and at["errors"] == [REFUSAL] and at["said"] == [], at   # the error is the bridge's, shown once
    page.close()

    page = open_settings(browser, assistant_history_days=30)
    page.evaluate("window.refuse = true")
    type_days(page, "45")
    at = state(page, saves=1, toasts=1)
    assert looks(at) == (True, "30", False) and at["saves"] == [45] and at["errors"] == [REFUSAL], at
    page.click("#set-history-on")
    at = state(page, saves=2, toasts=2)
    assert looks(at) == (True, "30", False) and at["saves"] == [45, 0] and at["said"] == [], at

    # Once it is accepted again, the next change is saved from the restored state.
    page.evaluate("window.refuse = false")
    type_days(page, "45")
    at = state(page, saves=3, toasts=3)
    assert looks(at) == (True, "45", False) and at["said"] == ["Past conversations are deleted after 45 days without use"], at
    assert page.errors == []
    page.close()


@pytest.mark.parametrize("typed", ["", "0", "-3", "3651", "1.5"])
def test_a_number_that_is_not_a_count_of_days_is_refused_without_turning_it_off(browser, typed):
    page = open_settings(browser, assistant_history_days=30)
    type_days(page, typed)
    at = state(page, toasts=1)
    # An empty box or a 0 would otherwise be saved as "off" while the box is ticked.
    assert looks(at) == (True, "30", False) and at["saves"] == [] and at["errors"] == [REFUSAL] and at["said"] == [], at
    assert page.errors == []
    page.close()


# ---- Enter, and the form's Save ------------------------------------------------------------------------------------
# The number box is inside the Settings form, where Enter in a field presses Save: that would save the ARN and
# region again, close the dialog and say "Settings saved", for a field the form does not save.

def test_enter_in_the_number_box_saves_the_number_and_leaves_the_form_alone(browser):
    page = open_settings(browser, assistant_history_days=30)
    page.fill("#set-history-days", "45")
    page.keyboard.press("Enter")
    at = state(page, saves=1, toasts=1)
    assert looks(at) == (True, "45", False) and at["saves"] == [45], at
    assert at["said"] == ["Past conversations are deleted after 45 days without use"] and at["errors"] == [], at
    assert at["open"] and "form" not in at["calls"], at       # the dialog is still open and save_settings was not called
    assert at["focus"] == "set-history-days", at              # and the person is still in the box

    page.keyboard.press("Enter")                              # nothing new to save
    page.keyboard.press("Tab")                                # nor when the box is left: Enter has saved it
    page.wait_for_timeout(150)
    at = state(page)
    assert at["saves"] == [45] and len(at["said"]) == 1 and at["open"] and "form" not in at["calls"], at
    assert at["focus"] != "set-history-days" and page.errors == []
    page.close()


@pytest.mark.parametrize("typed", ["", "0", "3651"])
def test_enter_on_a_number_that_is_refused_says_only_that(browser, typed):
    page = open_settings(browser, assistant_history_days=30)
    page.fill("#set-history-days", typed)
    page.keyboard.press("Enter")
    at = state(page, toasts=1)
    assert looks(at) == (True, "30", False) and at["errors"] == [REFUSAL] and at["said"] == [], at   # no "Settings saved" after it
    assert at["open"] and at["calls"] == [] and at["focus"] == "set-history-days", at
    page.keyboard.press("Tab")                                # leaving the box, put back to 30, says nothing more
    page.wait_for_timeout(150)
    assert len(page.query_selector_all(".toast")) == 1 and page.errors == []
    page.close()


def test_enter_on_a_number_the_python_side_refuses_puts_it_back_with_the_dialog_open(browser):
    page = open_settings(browser, assistant_history_days=30)
    page.evaluate("window.refuse = true")
    page.fill("#set-history-days", "45")
    page.keyboard.press("Enter")
    at = state(page, saves=1, toasts=1)
    assert looks(at) == (True, "30", False) and at["errors"] == [REFUSAL] and at["said"] == [], at
    assert at["open"] and "form" not in at["calls"] and at["focus"] == "set-history-days", at
    page.close()


def test_the_forms_save_waits_for_a_number_that_is_still_being_saved(browser):
    # Typing a number and clicking Save leaves the box, which saves the number, and then submits the form.
    # Both rewrite the same config file on the Python side, so they must not overlap.
    page = open_settings(browser, assistant_history_days=30)
    page.evaluate("window.slow = 300")
    page.fill("#set-history-days", "45")
    page.click("#settings-form [type=submit]")
    page.wait_for_function("document.querySelector('#settings-modal').hidden")
    assert page.evaluate("window.calls") == ["days", "days done", "form"]

    page.click("#settings-btn")                               # and what the form's Save answered with has the number
    assert looks(state(page)) == (True, "45", False)
    assert page.errors == []
    page.close()
