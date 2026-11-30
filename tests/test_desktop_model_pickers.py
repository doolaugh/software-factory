"""The four model pickers (the setup wizard's, a project's, the chat's and Settings' default) group
the models by provider: the Claude models as they always were, then the OpenAI ones in an
"OpenAI GPT" group, then "Other model id…". The real index.html, app.js, setup.js, factory.js and
assistant.js in a headless Chromium with the Python side stubbed. Skipped where Playwright has no
browser to run."""

import json
from pathlib import Path

import pytest

pytest.importorskip("playwright.sync_api")

UI = Path(__file__).parent.parent / "desktop" / "ui"
SONNET, GPT, CUSTOM = "us.anthropic.claude-sonnet-5", "us.openai.gpt-6.2-sol", "us.openai.gpt-7-preview:0"


def model(model_id, name, family, **more):
    return {"id": model_id, "name": name, "family": family, "version": name.split()[-1], "legacy": False, "scope": model_id.split(".")[0], **more}


# What the backend lists today: Claude models, with no `provider`.
CLAUDE = [model("us.anthropic.claude-opus-4-7", "Claude Opus 4.7", "opus"),
          model(SONNET, "Claude Sonnet 5", "sonnet"),
          model("global.anthropic.claude-sonnet-5", "Claude Sonnet 5", "sonnet"),
          model("us.anthropic.claude-sonnet-4-5", "Claude Sonnet 4.5", "sonnet", legacy=True),
          model("us.anthropic.claude-haiku-4-5", "Claude Haiku 4.5", "haiku")]
OPENAI = [model(GPT, "GPT-6.2 Sol", "gpt", provider="openai"),
          model("us.openai.gpt-6.1", "GPT-6.1", "gpt", provider="openai", legacy=True),
          model("global.openai.gpt-6.2", "GPT-6.2", "gpt", provider="openai")]
# The backend sends the Claude models first. One OpenAI entry is put among them here, so these tests
# also see that the pickers group by `provider` and keep each group in the order received.
MIXED = CLAUDE[:2] + OPENAI[:1] + CLAUDE[2:] + OPENAI[1:]

CLAUDE_LABELS = ["Claude Opus 4.7", "Claude Sonnet 5", "Claude Sonnet 5 · global routing", "Claude Sonnet 4.5 (legacy)", "Claude Haiku 4.5"]
OPENAI_LABELS = ["GPT-6.2 Sol", "GPT-6.1 (legacy)", "GPT-6.2 · global routing"]
WIZARD_CLAUDE = [["Claude Opus · Strongest reasoning", CLAUDE_LABELS[:1]],
                 ["Claude Sonnet · Balanced speed and quality", CLAUDE_LABELS[1:4]],
                 ["Claude Haiku · Fastest and cheapest", CLAUDE_LABELS[4:]]]
WIZARD_OPENAI = ["OpenAI GPT · OpenAI models served by Bedrock", OPENAI_LABELS]
DEFAULT, OTHER = "Default model (Claude Sonnet 5)", "Other model id…"
PLACEHOLDER = "Bedrock model id or inference profile"

# What the pages ask the Python side for (window.pywebview.api); anything else answers {}.
# WORLD is the test's: the model list, and the model each picker starts on. `world.calls` keeps
# what was saved, and `world.hold` keeps the model list back until `world.release()`.
BRIDGE = """
window.world = { calls: [], hold: null, release: null, ...WORLD };
const said = (name, value) => { world.calls.push([name, value]); return value; };
const listed = async () => { await world.hold; return { region: "us-east-1", current: world.default, models: world.models, error: "" }; };
const project = { id: "demo", repo_url: "https://github.com/acme/demo", tracker_type: "github", trigger_label: "agent", max_agents: 2,
                  busy: 0, paused: false, has_backlog: false, counts: { READY: 0, IN_REVIEW: 0, FAILED: 0 }, model_id: world.project };
const backend = {
  get_settings: async () => ({ arn: "arn:aws:bedrock-agentcore:us-east-1:1:runtime/demo", region: "us-east-1", ui: {} }),
  list_sessions: async () => [], recent_repos: async () => [],
  check_connection: async () => ({ account: "1", runtime: { status: "READY" } }),
  factory_overview: async () => ({ connected: true, paused: false, projects: [project], working: [], needs: [] }),
  factory_board: async () => ({ items: [], hidden_done: 0 }),
  factory_backlog: async () => ({ supported: true, issues: [] }),
  factory_webhook_info: async () => ({ url: "https://hooks.example/demo", events: ["issues"], secret_id: "demo" }),
  factory_related_repos: async () => ({ candidates: [], suggested: [] }),
  factory_github_accounts: async () => ({ default: "acme", accounts: [{ login: "acme", default: true }] }),
  factory_default_model: async () => ({ model_id: world.default, live: true }),
  factory_set_default_model: async (id) => ({ model_id: said("factory_set_default_model", id), live: true }),
  factory_save_project: async (data) => { said("factory_save_project", data.model_id); return { project: { ...project, model_id: data.model_id } }; },
  setup_models: listed, assistant_models: listed,
  setup_state: async () => ({ profiles: ["work"], profile: "work", has_env_credentials: false, regions: ["us-east-1"], region: "us-east-1",
                              arn: "", model_id: world.default, alarm_email: "", deploy: { started: false, running: false, stages: [] } }),
  setup_use_account: async (profile, region) => ({ account: "1", arn: "arn:aws:iam::1:user/dev", profile, region, model_id: world.default,
                                                existing: { runtime_arn: null, runtime_status: null, stack_status: null, model_id: null, model_live: false } }),
  setup_check_requirements: async (id) => { said("setup_check_requirements", id); return []; },
  assistant_open: async () => ({ workspace: "~/work/demo", checked_out: false, events: [], v: 0, running: false,
                                 assistant_model_id: world.chat, default_model_id: world.default }),
  assistant_set_model: async (id) => said("assistant_set_model", id) || world.default,
};
window.pywebview = { api: new Proxy(backend, { get: (target, name) => target[name] || (async () => ({})) }) };
"""

# A <select>'s contents in order: an option is its text, a group is [its label, its options' texts].
SHAPE = """(selector) => [...document.querySelector(selector).children].map((el) =>
  el.tagName === "OPTGROUP" ? [el.label, [...el.children].map((o) => o.textContent.trim())] : el.textContent.trim())"""

WIZARD, PROJECT, CHAT, SETTINGS = "#su-model-pick", "#f-settings-form select[data-model-pick]", "#as-model", "#set-model"


def open_app(browser, models=MIXED, default=SONNET, project="", chat="", hold=False):
    page = browser.new_page(viewport={"width": 1300, "height": 800})
    page.errors = []
    page.on("pageerror", lambda e: page.errors.append(str(e)))
    world = {"models": models, "default": default, "project": project, "chat": chat}
    page.add_init_script(f"const WORLD = {json.dumps(world)};{BRIDGE}"
                         + ("world.hold = new Promise((done) => { world.release = done; });" if hold else ""))
    page.goto((UI / "index.html").as_uri())
    page.wait_for_function("window.Setup && window.CA && window.Factory")
    page.wait_for_selector('[data-ftab="settings"]')   # the one project is open
    return page


def to_wizard(page, loaded=True):
    page.evaluate("window.Setup.open()")
    page.click('[data-su="check-account"]')
    page.click('.setup-foot [data-go="requirements"]:not([disabled])')
    page.wait_for_selector(WIZARD if loaded else ".su-model .loading")


def to_project(page):
    page.click('[data-ftab="settings"]')
    page.wait_for_function("(s) => document.querySelector(s)?.options.length > 2", arg=PROJECT)   # the model list has loaded


def to_chat(page):
    page.click('[data-ftab="assistant"]')
    page.wait_for_function("(s) => document.querySelector(s)?.options.length > 2", arg=CHAT)
    # The chat puts the cursor in its message box a moment after it opens (skeleton() in assistant.js). A test
    # that types elsewhere waits for that, or the cursor can move mid-fill and take the typing with it.
    page.wait_for_function("document.activeElement?.id === 'as-input'")


def to_settings(page):
    page.click("#settings-btn")
    page.wait_for_selector(f"{SETTINGS}:not([disabled])")


OPEN = {WIZARD: to_wizard, PROJECT: to_project, CHAT: to_chat, SETTINGS: to_settings}


def shape(page, picker):
    return page.evaluate(SHAPE, picker)


def chosen(page, picker):
    return page.eval_on_selector(picker, "(el) => el.value")


def saved(page):
    """What the pickers handed to the Python side, in order. The wizard's first check, made as its step opens, is left out."""
    calls = page.evaluate("world.calls")
    return calls[1:] if calls and calls[0] == ["setup_check_requirements", SONNET] else calls


@pytest.mark.parametrize("picker", OPEN)
def test_a_list_of_claude_models_is_shown_as_it_always_was(browser, picker):
    page = open_app(browser, models=CLAUDE)
    OPEN[picker](page)
    expected = {WIZARD: [*WIZARD_CLAUDE, OTHER], PROJECT: [DEFAULT, *CLAUDE_LABELS, OTHER],
                CHAT: [DEFAULT, *CLAUDE_LABELS, OTHER], SETTINGS: CLAUDE_LABELS}[picker]
    assert shape(page, picker) == expected
    assert chosen(page, picker) == (SONNET if picker in (WIZARD, SETTINGS) else "")
    html = page.inner_html(picker)
    assert "OpenAI" not in html and ("<optgroup" in html) == (picker == WIZARD)
    assert not page.errors
    page.close()

    # An entry that says it is Anthropic's is the same as one that doesn't say.
    page = open_app(browser, models=[{**m, "provider": "anthropic"} for m in CLAUDE])
    OPEN[picker](page)
    assert page.inner_html(picker) == html
    page.close()


@pytest.mark.parametrize("picker", OPEN)
def test_openai_models_are_one_group_after_the_claude_ones_and_before_other(browser, picker):
    page = open_app(browser)
    OPEN[picker](page)
    expected = {WIZARD: [*WIZARD_CLAUDE, WIZARD_OPENAI, OTHER], PROJECT: [DEFAULT, *CLAUDE_LABELS, ["OpenAI GPT", OPENAI_LABELS], OTHER],
                CHAT: [DEFAULT, *CLAUDE_LABELS, ["OpenAI GPT", OPENAI_LABELS], OTHER], SETTINGS: [*CLAUDE_LABELS, ["OpenAI GPT", OPENAI_LABELS]]}[picker]
    assert shape(page, picker) == expected
    assert chosen(page, picker) == (SONNET if picker in (WIZARD, SETTINGS) else "")   # nothing but the list changed
    assert not page.errors
    page.close()


def test_the_wizard_takes_a_gpt_model_and_says_nothing_of_claude_around_the_picker(browser):
    page = open_app(browser, hold=True)
    to_wizard(page, loaded=False)
    assert page.inner_text(".su-model .loading") == "Listing the models on Bedrock…"
    assert "Agents think with a model on Amazon Bedrock" in page.inner_text(".setup-lede")
    page.evaluate("world.release()")
    page.wait_for_selector(WIZARD)

    page.select_option(WIZARD, GPT)
    page.wait_for_function("world.calls.length === 2")
    assert saved(page) == [["setup_check_requirements", GPT]]   # picking a model checks the account can call it
    page.wait_for_selector(".su-check.pending", state="detached")   # drawn again once the check is back
    assert chosen(page, WIZARD) == GPT and page.locator("#su-model").count() == 0
    assert f"OpenAI models served by Bedrock. Inference profile {GPT}." in page.inner_text(".su-model small >> nth=0")

    # Any other id is typed as it is, and goes to the check as typed.
    page.select_option(WIZARD, "__other")
    assert page.get_attribute("#su-model", "placeholder") == PLACEHOLDER
    page.fill("#su-model", CUSTOM)
    page.press("#su-model", "Enter")
    page.wait_for_function("world.calls.length === 3")
    assert saved(page)[-1] == ["setup_check_requirements", CUSTOM]
    assert not page.errors
    page.close()


def test_a_project_takes_a_gpt_model_and_shows_a_saved_one_in_its_group(browser):
    page = open_app(browser)
    to_project(page)
    page.select_option(PROJECT, GPT)
    assert page.locator('#f-settings-form input[name="model_id"]').count() == 0
    page.click('#f-settings-form button[type="submit"]')
    page.wait_for_function("world.calls.length === 1")
    assert saved(page) == [["factory_save_project", GPT]]

    page.select_option(PROJECT, "__other")
    box = page.locator('#f-settings-form input[name="model_id"]')
    assert box.get_attribute("placeholder") == PLACEHOLDER
    box.fill(CUSTOM)
    page.click('#f-settings-form button[type="submit"]')
    page.wait_for_function("world.calls.length === 2")
    assert saved(page)[-1] == ["factory_save_project", CUSTOM]
    assert not page.errors
    page.close()

    page = open_app(browser, project=GPT)
    to_project(page)
    assert chosen(page, PROJECT) == GPT and page.locator('#f-settings-form input[name="model_id"]').count() == 0
    assert page.eval_on_selector(PROJECT, "(el) => el.selectedOptions[0].parentElement.label") == "OpenAI GPT"
    page.close()


def test_the_chat_takes_a_gpt_model_and_shows_a_saved_one_in_its_group(browser):
    page = open_app(browser)
    to_chat(page)
    assert page.get_attribute("#as-model-id", "placeholder") == PLACEHOLDER
    page.select_option(CHAT, GPT)
    page.wait_for_function("world.calls.length === 1")
    assert saved(page) == [["assistant_set_model", GPT]]
    assert chosen(page, CHAT) == GPT and page.is_hidden("#as-model-id")

    page.select_option(CHAT, "__other")
    page.fill("#as-model-id", CUSTOM)
    page.locator("#as-model-id").blur()   # the box is saved when it is left
    page.wait_for_function("world.calls.length === 2")
    assert saved(page)[-1] == ["assistant_set_model", CUSTOM]
    assert not page.errors
    page.close()

    page = open_app(browser, chat=GPT)
    to_chat(page)
    assert chosen(page, CHAT) == GPT and page.is_hidden("#as-model-id")
    assert page.eval_on_selector(CHAT, "(el) => el.selectedOptions[0].parentElement.label") == "OpenAI GPT"
    page.close()


def test_settings_takes_a_gpt_model_as_the_default_and_shows_a_saved_one_in_its_group(browser):
    page = open_app(browser)
    to_settings(page)
    page.select_option(SETTINGS, GPT)
    page.wait_for_function("world.calls.length === 1")
    assert saved(page) == [["factory_set_default_model", GPT]]
    page.wait_for_selector(f"{SETTINGS}:not([disabled])")
    assert chosen(page, SETTINGS) == GPT
    assert not page.errors
    page.close()

    page = open_app(browser, default=GPT)
    to_settings(page)
    assert chosen(page, SETTINGS) == GPT
    assert shape(page, SETTINGS) == [*CLAUDE_LABELS, ["OpenAI GPT", OPENAI_LABELS]]   # in the list, so not added on its own above it
    assert page.eval_on_selector(SETTINGS, "(el) => el.selectedOptions[0].parentElement.label") == "OpenAI GPT"
    page.close()
