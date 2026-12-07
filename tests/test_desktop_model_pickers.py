"""The four model pickers (the setup wizard's, a project's, the chat's and Settings' default) group
the models by provider: the Claude models, then the OpenAI ones in an "OpenAI GPT" group, then the
Amazon Ergo ones in an "Amazon Ergo" group, then "Other model id…" (Settings has no such option). A
project's is a <select>, with the Claude models as they always were. The chat's, the wizard's and
Settings' are a button and a list the page draws itself, the same list for all three: the chat's has
the Claude models under an "Anthropic Claude" heading like the other providers', the wizard's has a
group for each Claude family, and Settings' has them as plain options, as its <select> had. The second
half of this file is about that list, in the chat, then in the wizard, then in Settings. The real
index.html, app.js, setup.js, factory.js and assistant.js in a headless Chromium with the Python side
stubbed. Skipped where Playwright has no browser to run."""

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

# Amazon Ergo, as the backend lists it from its inference profiles. ALL has one Ergo entry before every other
# model and the rest after them, for the same reason.
ERGO = "us.amazon.ergo-1.0"
AMAZON = [model(ERGO, "Amazon Ergo 1.0", "ergo", provider="amazon"),
          model("global.amazon.ergo-2.0", "Amazon Ergo 2.0", "ergo", provider="amazon"),
          model("us.amazon.ergo-0.9", "Amazon Ergo 0.9", "ergo", provider="amazon", legacy=True)]
ALL = AMAZON[:1] + MIXED + AMAZON[1:]

CLAUDE_LABELS = ["Claude Opus 4.7", "Claude Sonnet 5", "Claude Sonnet 5 · global routing", "Claude Sonnet 4.5 (legacy)", "Claude Haiku 4.5"]
OPENAI_LABELS = ["GPT-6.2 Sol", "GPT-6.1 (legacy)", "GPT-6.2 · global routing"]
WIZARD_CLAUDE = [["Claude Opus · Strongest reasoning", CLAUDE_LABELS[:1]],
                 ["Claude Sonnet · Balanced speed and quality", CLAUDE_LABELS[1:4]],
                 ["Claude Haiku · Fastest and cheapest", CLAUDE_LABELS[4:]]]
WIZARD_OPENAI = ["OpenAI GPT · OpenAI models served by Bedrock", OPENAI_LABELS]
AMAZON_LABELS = ["Amazon Ergo 1.0", "Amazon Ergo 2.0 · global routing", "Amazon Ergo 0.9 (legacy)"]
WIZARD_AMAZON = ["Amazon Ergo · Amazon models served by Bedrock", AMAZON_LABELS]
DEFAULT, OTHER = "Default model (Claude Sonnet 5)", "Other model id…"
PLACEHOLDER = "Bedrock model id or inference profile"

# What the pages ask the Python side for (window.pywebview.api); anything else answers {}.
# WORLD is the test's: the model list, and the model each picker starts on. `world.calls` keeps
# what was saved, `world.hold` keeps the model list back until `world.release()`, and
# `world.chat_listed` says that the chat has been given it. The wizard's checks answer `world.checks`
# (none, unless a test gives some) once `world.checking`, if a test has put a promise there, settles.
# `world.accounts` is the logins of GitHub accounts added to the one there always is.
BRIDGE = """
window.world = { calls: [], hold: null, release: null, checking: null, ...WORLD };
const said = (name, value) => { world.calls.push([name, value]); return value; };
const listed = async () => { await world.hold; return { region: "us-east-1", current: world.default, models: world.models, error: world.error || "" }; };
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
  factory_github_accounts: async () => ({ default: "acme", accounts: [{ login: "acme", default: true }, ...(world.accounts || []).map((login) => ({ login }))] }),
  factory_default_model: async () => ({ model_id: world.default, live: true }),
  factory_set_default_model: async (id) => ({ model_id: said("factory_set_default_model", id), live: true }),
  factory_save_project: async (data) => { said("factory_save_project", data.model_id); return { project: { ...project, model_id: data.model_id } }; },
  setup_models: listed, assistant_models: async () => { const list = await listed(); world.chat_listed = true; return list; },
  setup_state: async () => ({ profiles: ["work"], profile: "work", has_env_credentials: false, regions: ["us-east-1"], region: "us-east-1",
                              arn: "", model_id: world.default, alarm_email: "", deploy: { started: false, running: false, stages: [] } }),
  setup_use_account: async (profile, region) => ({ account: "1", arn: "arn:aws:iam::1:user/dev", profile, region, model_id: world.default,
                                                existing: { runtime_arn: null, runtime_status: null, stack_status: null, model_id: null, model_live: false } }),
  setup_check_requirements: async (id) => { said("setup_check_requirements", id); await world.checking; return world.checks || []; },
  assistant_open: async () => ({ workspace: "~/work/demo", checked_out: false, events: [], v: 0, running: false,
                                 assistant_model_id: world.chat, default_model_id: world.default }),
  assistant_set_model: async (id) => said("assistant_set_model", id) || world.default,
};
window.pywebview = { api: new Proxy(backend, { get: (target, name) => target[name] || (async () => ({})) }) };
"""

# A <select>'s contents in order: an option is its text, a group is [its label, its options' texts].
SHAPE = """(selector) => [...document.querySelector(selector).children].map((el) =>
  el.tagName === "OPTGROUP" ? [el.label, [...el.children].map((o) => o.textContent.trim())] : el.textContent.trim())"""
# The same of an open list of the page's own (the chat's, the wizard's or Settings'), where a group is an element named by
# its heading. With it: the value of the option marked as chosen, the name of the group that one is in (null for
# one in no group), and the list's markup.
CHAT_LIST = """(selector) => {
  const list = document.querySelector(selector), chosen = list.querySelectorAll('[role="option"][aria-selected="true"]');
  const heading = (group) => group && document.getElementById(group.getAttribute("aria-labelledby")).textContent;
  if (chosen.length !== 1) throw new Error(`${chosen.length} options are marked as chosen`);
  return { shape: [...list.children].map((el) => el.getAttribute("role") === "group"
             ? [heading(el), [...el.querySelectorAll('[role="option"]')].map((o) => o.textContent.trim())] : el.textContent.trim()),
           chosen: chosen[0].dataset.value, group: heading(chosen[0].closest('[role="group"]')), html: list.innerHTML };
}"""

WIZARD, PROJECT, CHAT, SETTINGS = "#su-model-pick", "#f-settings-form select[data-model-pick]", "#as-model", "#set-model"
LIST = "#as-model-list"   # the chat's list, in the page while it is open
LISTS = {CHAT: LIST, WIZARD: "#su-model-list", SETTINGS: "#set-model-list"}   # the pickers that have such a list, and theirs


def open_app(browser, models=MIXED, default=SONNET, project="", chat="", hold=False, height=800, width=1300, **more):
    page = browser.new_page(viewport={"width": width, "height": height})
    page.errors = []
    page.on("pageerror", lambda e: page.errors.append(str(e)))
    world = {"models": models, "default": default, "project": project, "chat": chat, **more}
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


def to_chat(page, loaded=True):
    page.click('[data-ftab="assistant"]')
    page.wait_for_selector(CHAT)
    if loaded:
        page.wait_for_function("world.chat_listed")   # the model list has arrived
    # The chat puts the cursor in its message box a moment after it opens (skeleton() in assistant.js). A test
    # that types elsewhere waits for that, or the cursor can move mid-fill and take the typing with it; and the
    # cursor going there closes the picker's open list.
    page.wait_for_function("document.activeElement?.id === 'as-input'")


def to_settings(page):
    page.click("#settings-btn")
    page.wait_for_selector(f"{SETTINGS}:not([disabled])")


OPEN = {WIZARD: to_wizard, PROJECT: to_project, CHAT: to_chat, SETTINGS: to_settings}


def chat_list(page, picker=CHAT):
    """What the chat's list says (CHAT_LIST), or the wizard's, or Settings'. It is opened for the reading, and closed again,
    unless it is open already."""
    was_open = page.locator(LISTS[picker]).count() == 1
    if not was_open:
        page.click(picker)
    said = page.evaluate(CHAT_LIST, LISTS[picker])
    if not was_open:
        page.keyboard.press("Escape")
        assert page.locator(LISTS[picker]).count() == 0
    return said


def pick(page, value, picker=CHAT):
    """Choose an option of the chat's list, or of the wizard's or of Settings', with the mouse."""
    if page.locator(LISTS[picker]).count() == 0:
        page.click(picker)
    page.click(f'{LISTS[picker]} [role="option"][data-value="{value}"]')
    assert page.locator(LISTS[picker]).count() == 0


def shape(page, picker):
    return chat_list(page, picker)["shape"] if picker in LISTS else page.evaluate(SHAPE, picker)


def chosen(page, picker):
    if picker not in LISTS:
        return page.eval_on_selector(picker, "(el) => el.value")
    value = chat_list(page, picker)["chosen"]
    if picker == WIZARD:   # its button has the chosen option as its value, which the wizard reads as it leaves the step
        assert page.eval_on_selector(picker, "(el) => el.value") == value
    return value


def markup(page, picker):
    return chat_list(page, picker)["html"] if picker in LISTS else page.inner_html(picker)


def saved(page):
    """What the pickers handed to the Python side, in order. The wizard's first check, made as its step opens, is left out."""
    calls = page.evaluate("world.calls")
    return calls[1:] if calls and calls[0] == ["setup_check_requirements", SONNET] else calls


@pytest.mark.parametrize("picker", OPEN)
def test_a_list_of_claude_models_has_no_openai_group(browser, picker):
    """The <select> and the wizard's and Settings' lists show such a list as they always did. The chat's list has its one heading."""
    page = open_app(browser, models=CLAUDE)
    OPEN[picker](page)
    expected = {WIZARD: [*WIZARD_CLAUDE, OTHER], PROJECT: [DEFAULT, *CLAUDE_LABELS, OTHER],
                CHAT: [DEFAULT, ["Anthropic Claude", CLAUDE_LABELS], OTHER], SETTINGS: CLAUDE_LABELS}[picker]
    assert shape(page, picker) == expected
    assert chosen(page, picker) == (SONNET if picker in (WIZARD, SETTINGS) else "")
    html = markup(page, picker)
    assert "OpenAI" not in html and "<optgroup" not in html
    assert not page.errors
    page.close()

    # An entry that says it is Anthropic's is the same as one that doesn't say.
    page = open_app(browser, models=[{**m, "provider": "anthropic"} for m in CLAUDE])
    OPEN[picker](page)
    assert markup(page, picker) == html
    page.close()


@pytest.mark.parametrize("picker", OPEN)
def test_openai_models_are_one_group_after_the_claude_ones_and_before_other(browser, picker):
    page = open_app(browser)
    OPEN[picker](page)
    expected = {WIZARD: [*WIZARD_CLAUDE, WIZARD_OPENAI, OTHER], PROJECT: [DEFAULT, *CLAUDE_LABELS, ["OpenAI GPT", OPENAI_LABELS], OTHER],
                CHAT: [DEFAULT, ["Anthropic Claude", CLAUDE_LABELS], ["OpenAI GPT", OPENAI_LABELS], OTHER],
                SETTINGS: [*CLAUDE_LABELS, ["OpenAI GPT", OPENAI_LABELS]]}[picker]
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

    pick(page, GPT, WIZARD)
    page.wait_for_function("world.calls.length === 2")
    assert saved(page) == [["setup_check_requirements", GPT]]   # picking a model checks the account can call it
    page.wait_for_selector(".su-check.pending", state="detached")   # drawn again once the check is back
    assert chosen(page, WIZARD) == GPT and page.locator("#su-model").count() == 0
    assert f"OpenAI models served by Bedrock. Inference profile {GPT}." in page.inner_text(".su-model small >> nth=0")

    # Any other id is typed as it is, and goes to the check as typed.
    pick(page, "__other", WIZARD)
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
    assert page.inner_text(CHAT) == DEFAULT
    pick(page, GPT)
    page.wait_for_function("world.calls.length === 1")
    assert saved(page) == [["assistant_set_model", GPT]]
    page.wait_for_function("(s) => document.querySelector(s).textContent === 'GPT-6.2 Sol'", arg=f"{CHAT} span")   # the button says what is chosen
    assert chosen(page, CHAT) == GPT and page.is_hidden("#as-model-id")
    assert "Model updated" in page.inner_text("#toasts")

    # A choice the Python side refuses is said, and the saved one is put back.
    page.evaluate("""() => {
      const set = window.pywebview.api.assistant_set_model;
      window.pywebview.api.assistant_set_model = async (id) => { if (id.includes("haiku")) throw new Error("ValueError: Bedrock refused that model"); return set(id); };
    }""")
    pick(page, "us.anthropic.claude-haiku-4-5")
    page.wait_for_function("document.querySelector('#toasts').textContent.includes('Bedrock refused that model')")
    assert page.inner_text(CHAT) == "GPT-6.2 Sol" and chosen(page, CHAT) == GPT and len(saved(page)) == 1

    # "Other model id…" opens the text box next to the picker, with the cursor in it. Nothing is saved yet.
    pick(page, "__other")
    assert page.is_visible("#as-model-id") and page.evaluate("document.activeElement.id") == "as-model-id"
    assert page.inner_text(CHAT) == OTHER and chosen(page, CHAT) == "__other" and len(saved(page)) == 1
    page.fill("#as-model-id", CUSTOM)
    page.locator("#as-model-id").blur()   # the box is saved when it is left
    page.wait_for_function("world.calls.length === 2")
    assert saved(page)[-1] == ["assistant_set_model", CUSTOM]
    # An id the list does not have stays in the box, and the picker stays on "Other model id…".
    assert page.input_value("#as-model-id") == CUSTOM and page.is_visible("#as-model-id") and page.inner_text(CHAT) == OTHER
    # The default is chosen with "" and takes the box away.
    pick(page, "")
    page.wait_for_function("world.calls.length === 3")
    assert saved(page)[-1] == ["assistant_set_model", ""]
    page.wait_for_selector("#as-model-id", state="hidden")
    assert page.inner_text(CHAT) == DEFAULT and chosen(page, CHAT) == ""
    assert not page.errors
    page.close()

    page = open_app(browser, chat=GPT)
    to_chat(page)
    assert page.inner_text(CHAT) == "GPT-6.2 Sol" and page.is_hidden("#as-model-id")
    assert chat_list(page)["chosen"] == GPT and chat_list(page)["group"] == "OpenAI GPT"
    page.close()

    # A saved id the list does not have is shown in the text box.
    page = open_app(browser, chat=CUSTOM)
    to_chat(page, loaded=False)
    page.wait_for_selector("#as-model-id", state="visible")
    assert page.input_value("#as-model-id") == CUSTOM and page.inner_text(CHAT) == OTHER
    assert chat_list(page)["chosen"] == "__other" and saved(page) == [] and not page.errors
    page.close()


def test_settings_takes_a_gpt_model_as_the_default_and_shows_a_saved_one_in_its_group(browser):
    page = open_app(browser)
    to_settings(page)
    pick(page, GPT, SETTINGS)
    page.wait_for_function("world.calls.length === 1")
    assert saved(page) == [["factory_set_default_model", GPT]]
    page.wait_for_selector(f"{SETTINGS}:not([disabled])")
    assert page.inner_text(SETTINGS) == "GPT-6.2 Sol" and chosen(page, SETTINGS) == GPT   # the button says what is chosen
    assert not page.errors
    page.close()

    page = open_app(browser, default=GPT)
    to_settings(page)
    assert chosen(page, SETTINGS) == GPT
    assert shape(page, SETTINGS) == [*CLAUDE_LABELS, ["OpenAI GPT", OPENAI_LABELS]]   # in the list, so not added on its own above it
    assert page.inner_text(SETTINGS) == "GPT-6.2 Sol" and chat_list(page, SETTINGS)["group"] == "OpenAI GPT"
    page.close()


# ---- Amazon Ergo: a third provider's models, in a group after OpenAI's ----------------------------------------
# The name of the group the chosen option of a <select> is in.
GROUP = "(el) => el.selectedOptions[0].parentElement.label"


@pytest.mark.parametrize("picker", OPEN)
def test_ergo_models_are_one_group_after_the_openai_ones_and_before_other(browser, picker):
    page = open_app(browser, models=ALL)
    OPEN[picker](page)
    expected = {WIZARD: [*WIZARD_CLAUDE, WIZARD_OPENAI, WIZARD_AMAZON, OTHER],
                PROJECT: [DEFAULT, *CLAUDE_LABELS, ["OpenAI GPT", OPENAI_LABELS], ["Amazon Ergo", AMAZON_LABELS], OTHER],
                CHAT: [DEFAULT, ["Anthropic Claude", CLAUDE_LABELS], ["OpenAI GPT", OPENAI_LABELS], ["Amazon Ergo", AMAZON_LABELS], OTHER],
                SETTINGS: [*CLAUDE_LABELS, ["OpenAI GPT", OPENAI_LABELS], ["Amazon Ergo", AMAZON_LABELS]]}[picker]
    got = shape(page, picker)
    assert got == expected
    # One group has every Ergo entry, and no other group, a "Claude" one least of all, has any.
    groups = [g for g in got if isinstance(g, list)]
    assert [g[0] for g in groups if any("Ergo" in label for label in g[1])] == [expected[-1 if picker == SETTINGS else -2][0]]
    assert not any("Ergo" in g for g in got if isinstance(g, str))
    assert chosen(page, picker) == (SONNET if picker in (WIZARD, SETTINGS) else "")   # nothing but the list changed
    assert not page.errors
    page.close()

    # With no OpenAI model in the list the Ergo group follows the Claude models, and there is no OpenAI group.
    page = open_app(browser, models=AMAZON[1:] + CLAUDE + AMAZON[:1])
    OPEN[picker](page)
    labels = AMAZON_LABELS[1:] + AMAZON_LABELS[:1]   # in the order the list arrived in
    expected = {WIZARD: [*WIZARD_CLAUDE, [WIZARD_AMAZON[0], labels], OTHER], PROJECT: [DEFAULT, *CLAUDE_LABELS, ["Amazon Ergo", labels], OTHER],
                CHAT: [DEFAULT, ["Anthropic Claude", CLAUDE_LABELS], ["Amazon Ergo", labels], OTHER],
                SETTINGS: [*CLAUDE_LABELS, ["Amazon Ergo", labels]]}[picker]
    assert shape(page, picker) == expected and "OpenAI" not in markup(page, picker)
    assert not page.errors
    page.close()


@pytest.mark.parametrize("picker", OPEN)
def test_a_list_with_no_ergo_model_has_no_amazon_group(browser, picker):
    page = open_app(browser)
    OPEN[picker](page)
    html = markup(page, picker)
    assert "Amazon" not in html and "Ergo" not in html and "amazon" not in html
    page.close()

    # Only "openai" and "amazon" have a group of their own: an entry of any other provider is a Claude one, as before.
    page = open_app(browser, models=[{"provider": "mistral", **m} for m in MIXED])
    OPEN[picker](page)
    assert markup(page, picker) == html
    assert not page.errors
    page.close()


def test_the_wizard_takes_an_ergo_model_and_shows_a_saved_one_in_its_group(browser):
    page = open_app(browser, models=ALL)
    to_wizard(page)
    pick(page, ERGO, WIZARD)
    page.wait_for_function("world.calls.length === 2")
    assert saved(page) == [["setup_check_requirements", ERGO]]   # checked like any other model
    page.wait_for_selector(".su-check.pending", state="detached")
    assert chosen(page, WIZARD) == ERGO and page.locator("#su-model").count() == 0
    assert chat_list(page, WIZARD)["group"] == WIZARD_AMAZON[0]
    note = page.inner_text(".su-model small >> nth=0")
    assert f"Amazon models served by Bedrock. Inference profile {ERGO}." in note and "Claude" not in note and "OpenAI" not in note
    assert not page.errors
    page.close()

    page = open_app(browser, models=ALL, default=ERGO)
    to_wizard(page)
    assert chosen(page, WIZARD) == ERGO and page.locator("#su-model").count() == 0
    assert chat_list(page, WIZARD)["group"] == WIZARD_AMAZON[0]
    assert "Amazon models served by Bedrock." in page.inner_text(".su-model small >> nth=0")
    page.close()


def test_a_project_takes_an_ergo_model_and_shows_a_saved_one_in_its_group(browser):
    page = open_app(browser, models=ALL)
    to_project(page)
    page.select_option(PROJECT, ERGO)
    assert page.locator('#f-settings-form input[name="model_id"]').count() == 0
    page.click('#f-settings-form button[type="submit"]')
    page.wait_for_function("world.calls.length === 1")
    assert saved(page) == [["factory_save_project", ERGO]]
    assert not page.errors
    page.close()

    page = open_app(browser, models=ALL, project=ERGO)
    to_project(page)
    assert chosen(page, PROJECT) == ERGO and page.locator('#f-settings-form input[name="model_id"]').count() == 0
    assert page.eval_on_selector(PROJECT, GROUP) == "Amazon Ergo"
    page.close()


def test_the_chat_takes_an_ergo_model_and_shows_a_saved_one_in_its_group(browser):
    page = open_app(browser, models=ALL)
    to_chat(page)
    pick(page, ERGO)
    page.wait_for_function("world.calls.length === 1")
    assert saved(page) == [["assistant_set_model", ERGO]]
    page.wait_for_function("(s) => document.querySelector(s).textContent === 'Amazon Ergo 1.0'", arg=f"{CHAT} span")   # the button says what is chosen
    assert chosen(page, CHAT) == ERGO and page.is_hidden("#as-model-id")
    assert not page.errors
    page.close()

    page = open_app(browser, models=ALL, chat=ERGO)
    to_chat(page)
    assert page.inner_text(CHAT) == "Amazon Ergo 1.0" and page.is_hidden("#as-model-id")
    said = chat_list(page)
    assert said["chosen"] == ERGO and said["group"] == "Amazon Ergo"
    # The group is named by its heading like the other two, and its heading looks like theirs.
    page.click(CHAT)
    group = page.get_by_role("group", name="Amazon Ergo", exact=True)
    assert group.count() == 1 and group.get_by_role("option").count() == 3
    assert page.get_by_role("option", selected=True).inner_text() == "Amazon Ergo 1.0"
    looks = page.evaluate("""() => {
      const style = (el) => { const s = getComputedStyle(el); return [...s].map((p) => `${p}: ${s.getPropertyValue(p)}`).join("; "); };
      const heads = [...document.querySelectorAll('#as-model-list [role="group"] > :not([role="option"])')];
      return { heads: heads.map((h) => h.textContent), styles: [...new Set(heads.map(style))].length,
               lefts: [...new Set([...document.querySelectorAll('#as-model-list [role="option"]')].map((o) => o.getBoundingClientRect().left))].length };
    }""")
    assert looks == {"heads": ["Anthropic Claude", "OpenAI GPT", "Amazon Ergo"], "styles": 1, "lefts": 1}
    assert not page.errors
    page.close()


def test_settings_takes_an_ergo_model_as_the_default_and_shows_a_saved_one_in_its_group(browser):
    page = open_app(browser, models=ALL)
    to_settings(page)
    pick(page, ERGO, SETTINGS)
    page.wait_for_function("world.calls.length === 1")
    assert saved(page) == [["factory_set_default_model", ERGO]]
    page.wait_for_selector(f"{SETTINGS}:not([disabled])")
    assert page.inner_text(SETTINGS) == "Amazon Ergo 1.0" and chosen(page, SETTINGS) == ERGO
    assert "Agents now use Amazon Ergo 1.0" in page.inner_text("#toasts")
    assert not page.errors
    page.close()

    page = open_app(browser, models=ALL, default=ERGO)
    to_settings(page)
    assert chosen(page, SETTINGS) == ERGO and chat_list(page, SETTINGS)["group"] == "Amazon Ergo"
    # In the list, so not added on its own above it.
    assert shape(page, SETTINGS) == [*CLAUDE_LABELS, ["OpenAI GPT", OPENAI_LABELS], ["Amazon Ergo", AMAZON_LABELS]]
    page.close()


# ---- the chat's list: the page's own, where a project's picker has the system's menu --------------------------
# Thirty models, about as many as Bedrock lists: more than a short window has room for.
MANY = ([model(f"us.anthropic.claude-sonnet-{n}", f"Claude Sonnet {n}", "sonnet") for n in range(19, 4, -1)]
        + [model(f"us.openai.gpt-{n}", f"GPT-{n}", "gpt", provider="openai") for n in range(19, 4, -1)])
DEEP = "us.openai.gpt-8"   # far down the list
VALUES = ["", *(m["id"] for m in MANY), "__other"]   # the options' values, top to bottom

# The open list of a picker (its list, its button): where it is, how far it is scrolled and can be, which options
# are wholly inside its box (`first`, `last`, how many that is, and those of the chosen option and of the one the
# keyboard is on), and where the keyboard is. `under` and `above` are the button's bottom and top edges.
STATE = """([list_selector, button_selector]) => {
  const list = document.querySelector(list_selector), button = document.querySelector(button_selector);
  const box = list.getBoundingClientRect(), at = button.getBoundingClientRect(), options = [...list.querySelectorAll('[role="option"]')];
  const seen = (o) => { const b = o.getBoundingClientRect(); return b.top >= box.top - 0.5 && b.bottom <= box.bottom + 0.5; };
  const chosen = options.filter((o) => o.getAttribute("aria-selected") === "true"), on = list.querySelectorAll(".active");
  const active = document.getElementById(list.getAttribute("aria-activedescendant"));
  if (on.length !== 1 || on[0] !== active) throw new Error("the option the keyboard is on is not the one marked");
  return { top: box.top, bottom: box.bottom, left: box.left, right: box.right, under: at.bottom, above: at.top, window: [innerWidth, innerHeight],
           shown: options.filter(seen).length, button: [at.left, at.right], controls: button.getAttribute("aria-controls"),
           scroll: list.scrollTop, most: list.scrollHeight - list.clientHeight, values: options.map((o) => o.dataset.value),
           first: seen(options[0]), last: seen(options[options.length - 1]),
           chosen: chosen.map((o) => o.dataset.value), chosen_seen: chosen.every(seen), active: active.dataset.value, active_seen: seen(active),
           focus: document.activeElement.id, expanded: button.getAttribute("aria-expanded") };
}"""


def state(page, picker=CHAT):
    return page.evaluate(STATE, [LISTS[picker], picker])


def closed(page, picker=CHAT):
    """The list is out of the page, and the button says so."""
    return page.locator(LISTS[picker]).count() == 0 and page.get_attribute(picker, "aria-expanded") == "false"


def test_the_chats_picker_is_a_button_and_a_list_of_the_pages_own_with_both_providers_grouped_alike(browser):
    page = open_app(browser, models=MANY, chat=DEEP)
    to_chat(page)
    # No <select> in the bar: a button named "Model" that says what is chosen and that it opens a list.
    assert page.locator(".as-bar select").count() == 0 and page.eval_on_selector(CHAT, "(el) => el.tagName") == "BUTTON"
    assert page.get_by_role("button", name="Model", exact=True).count() == 1 and page.inner_text(CHAT) == "GPT-8"
    assert page.get_attribute(CHAT, "aria-haspopup") == "listbox" and closed(page)

    page.click(CHAT)
    assert page.get_attribute(CHAT, "aria-expanded") == "true" and page.get_attribute(CHAT, "aria-controls") == "as-model-list"
    assert page.get_by_role("listbox", name="Model").count() == 1
    # Top to bottom: the default, each provider's models under its heading, "Other model id…".
    said = chat_list(page)
    assert said["shape"] == [DEFAULT, ["Anthropic Claude", [m["name"] for m in MANY[:15]]],
                             ["OpenAI GPT", [m["name"] for m in MANY[15:]]], OTHER]
    assert state(page)["values"] == VALUES and page.get_by_role("option").count() == 32
    # Each group is named by its heading, and has its provider's models.
    for heading, count in (("Anthropic Claude", 15), ("OpenAI GPT", 15)):
        group = page.get_by_role("group", name=heading, exact=True)
        assert group.count() == 1 and group.get_by_role("option").count() == count
    # Every option says whether it is the chosen one, and one is.
    assert page.locator(f'{LIST} [role="option"]:not([aria-selected="true"]):not([aria-selected="false"])').count() == 0
    assert said["chosen"] == DEEP and said["group"] == "OpenAI GPT"
    assert page.get_by_role("option", selected=True).inner_text() == "GPT-8"

    # The two headings look the same, and every option starts at the same left edge, in a group or not.
    looks = page.evaluate("""() => {
      const style = (el) => { const s = getComputedStyle(el); return [...s].map((p) => `${p}: ${s.getPropertyValue(p)}`).join("; "); };
      const left = (el) => { const r = document.createRange(); r.selectNodeContents(el); return Math.round(r.getBoundingClientRect().left * 10) / 10; };
      const list = document.querySelector("#as-model-list"), heads = [...list.querySelectorAll('[role="group"] > :not([role="option"])')];
      return { heads: heads.map((h) => h.textContent), styles: heads.map(style), head_lefts: heads.map(left),
               in_groups: [...new Set([...list.querySelectorAll('[role="group"] [role="option"]')].map(left))],
               all: [...new Set([...list.querySelectorAll('[role="option"]')].map(left))] };
    }""")
    assert looks["heads"] == ["Anthropic Claude", "OpenAI GPT"] and looks["styles"][0] == looks["styles"][1]
    assert len(looks["in_groups"]) == 1 and looks["all"] == looks["in_groups"] and looks["head_lefts"] == looks["in_groups"] * 2
    assert not page.errors
    page.close()


def test_thirty_models_in_a_short_window_scroll_to_the_bottom_and_back_up_as_often_as_asked(browser):
    page = open_app(browser, models=MANY, chat=DEEP, height=500)
    to_chat(page)
    page.click(CHAT)
    at = state(page)
    # Under the button, shorter than the window and all of it inside the window: so it scrolls inside itself.
    assert at["under"] <= at["top"] <= at["under"] + 8 and at["bottom"] <= at["window"][1] == 500, at
    assert at["bottom"] - at["top"] >= 100 and at["left"] >= 0 and at["right"] <= at["window"][0], at
    assert at["most"] > 500 and len(at["values"]) == 32, at
    # It opens on the chosen option: marked, in view, and where the keyboard is. The keyboard is in the list.
    assert at["chosen"] == [DEEP] and at["chosen_seen"] and at["active"] == DEEP and at["focus"] == "as-model-list", at
    assert at["scroll"] > 0 and not at["first"], at

    page.mouse.move((at["left"] + at["right"]) / 2, (at["top"] + at["bottom"]) / 2)
    for _ in range(3):   # to the bottom and back to the top, more than once
        page.mouse.wheel(0, 4000)
        page.wait_for_function("() => { const l = document.querySelector('#as-model-list'); return l.scrollTop >= l.scrollHeight - l.clientHeight - 1; }")
        down = state(page)
        assert down["last"] and not down["first"], down
        page.mouse.wheel(0, -4000)
        page.wait_for_function("document.querySelector('#as-model-list').scrollTop === 0")
        up = state(page)
        assert up["first"] and not up["last"], up
    # A little at a time, both ways, comes back to where it started.
    for step in (120, 120, 120, -120, -120, -120):
        before = state(page)["scroll"]
        page.mouse.wheel(0, step)
        page.wait_for_function("(was) => document.querySelector('#as-model-list').scrollTop === was + %d" % step, arg=before)
    # Scrolling chose nothing and moved nothing else: the list is where it was, open, and nothing was saved.
    after = state(page)
    assert (after["scroll"], after["top"], after["bottom"]) == (0, at["top"], at["bottom"]) and after["chosen"] == [DEEP]
    assert saved(page) == [] and not page.errors
    page.close()


def test_a_model_is_chosen_with_the_mouse_or_with_the_keyboard_alone(browser):
    page = open_app(browser, models=MANY, height=500)
    to_chat(page)
    label = lambda text: page.wait_for_function("([s, t]) => document.querySelector(s).textContent === t", arg=[f"{CHAT} span", text])
    focused = lambda: page.evaluate("document.activeElement.id")

    # The mouse: a click on an option saves it and closes the list. The keyboard is back on the button.
    pick(page, DEEP)
    page.wait_for_function("world.calls.length === 1")
    label("GPT-8")
    assert saved(page) == [["assistant_set_model", DEEP]] and closed(page) and focused() == "as-model"

    # The keyboard alone, from the button: Enter opens the list on the chosen option.
    page.keyboard.press("Enter")
    at = state(page)
    assert at["focus"] == "as-model-list" and at["active"] == DEEP and at["active_seen"], at
    # Home and End go to the first and the last option, and the list goes with them.
    page.keyboard.press("Home")
    at = state(page)
    assert at["active"] == "" and at["first"] and at["scroll"] == 0, at
    page.keyboard.press("End")
    at = state(page)
    assert at["active"] == "__other" and at["last"] and at["scroll"] == at["most"], at
    # Up and Down go through every option, one at a time, and stop at the ends. The option the keyboard is on is in view.
    for key, values in (("ArrowUp", [*VALUES[-2::-1], ""]), ("ArrowDown", [*VALUES[1:], "__other"])):
        for value in values:
            page.keyboard.press(key)
            at = state(page)
            assert at["active"] == value and at["active_seen"], (key, value, at)
    # Moving chose nothing.
    assert at["chosen"] == [DEEP] and len(saved(page)) == 1
    # Enter chooses the option the keyboard is on: saved, the list closed, the keyboard back on the button.
    page.keyboard.press("Home")
    page.keyboard.press("ArrowDown")
    page.keyboard.press("ArrowDown")
    page.keyboard.press("Enter")
    page.wait_for_function("world.calls.length === 2")
    label("Claude Sonnet 18")
    assert saved(page)[-1] == ["assistant_set_model", VALUES[2]] and closed(page) and focused() == "as-model"

    # Space opens the list and chooses, too.
    page.keyboard.press("Space")
    assert state(page)["active"] == VALUES[2]
    page.keyboard.press("ArrowDown")
    page.keyboard.press("Space")
    page.wait_for_function("world.calls.length === 3")
    label("Claude Sonnet 17")
    assert saved(page)[-1] == ["assistant_set_model", VALUES[3]] and closed(page) and focused() == "as-model"
    # An arrow on the button opens the list, as it does a <select>. Choosing what is chosen already saves nothing.
    page.keyboard.press("ArrowDown")
    assert state(page)["active"] == VALUES[3] and state(page)["chosen"] == [VALUES[3]]
    page.keyboard.press("Enter")
    assert closed(page) and focused() == "as-model"
    # "Other model id…" by keyboard puts the cursor in its text box.
    page.keyboard.press("Enter")
    page.keyboard.press("End")
    page.keyboard.press("Enter")
    assert closed(page) and focused() == "as-model-id" and page.inner_text(CHAT) == OTHER
    assert len(saved(page)) == 3 and not page.errors
    page.close()


def test_escape_and_a_click_outside_close_the_list_and_save_nothing(browser):
    page = open_app(browser, models=MANY, chat=DEEP, height=500)
    to_chat(page)
    # What the rest of the app hears of the keys pressed in the list: its own Escape closes an item's panel.
    page.evaluate("() => { window.heard = []; document.addEventListener('keydown', (e) => window.heard.push(e.key)); }")
    focused = lambda: page.evaluate("document.activeElement.id")

    # Escape: the list closes, the keyboard is back on the button, and the option it was on is not chosen.
    page.click(CHAT)
    page.keyboard.press("ArrowUp")
    page.keyboard.press("ArrowUp")
    assert state(page)["active"] == VALUES[VALUES.index(DEEP) - 2]
    page.keyboard.press("Escape")
    assert closed(page) and focused() == "as-model" and page.inner_text(CHAT) == "GPT-8"
    assert page.evaluate("window.heard") == []   # the arrows and the Escape were the list's alone
    # Opened again, it is on the chosen option, not on where the keyboard was left.
    page.click(CHAT)
    assert state(page)["active"] == DEEP and state(page)["chosen"] == [DEEP]

    # A click outside the list closes it. The click is its own: the keyboard is not pulled back to the button.
    page.click("#as-convo", position={"x": 6, "y": 6})   # an empty corner of the conversation
    assert closed(page) and focused() != "as-model"
    # So does a click on the button, and on the "Model" label beside it.
    for target in (CHAT, ".as-model label"):
        page.click(CHAT)
        assert page.locator(LIST).count() == 1
        page.click(target)
        assert closed(page)
    # Tab closes it and goes on from the button.
    page.click(CHAT)
    page.keyboard.press("Tab")
    assert closed(page) and focused() not in ("as-model", "as-model-list", "")
    # The cursor put somewhere else in the page closes it.
    page.click(CHAT)
    page.focus("#as-input")
    assert closed(page)

    # With the History view open, Escape closes the list and only the list; the next one closes the view.
    page.click("#as-history")
    page.wait_for_selector("#as-history-view", state="visible")
    page.click(CHAT)
    page.keyboard.press("Escape")
    assert closed(page) and page.is_visible("#as-history-view") and focused() == "as-model"
    page.keyboard.press("Escape")
    page.wait_for_selector("#as-history-view", state="hidden")

    # Leaving the chat takes an open list with it.
    page.click(CHAT)
    page.evaluate("document.querySelector('[data-ftab=\"board\"]').click()")
    assert page.locator(LIST).count() == 0
    assert saved(page) == [] and not page.errors
    page.close()


def test_the_list_stays_open_where_it_is_scrolled_to_when_the_model_list_arrives(browser):
    page = open_app(browser, models=MANY, chat=DEEP, hold=True)
    to_chat(page, loaded=False)
    assert page.inner_text(CHAT) == DEEP   # no names yet: the model in use is its id
    # A window with so little room under the button that even the three options there are for now scroll.
    under = page.eval_on_selector(CHAT, "(el) => el.getBoundingClientRect().bottom")
    page.set_viewport_size({"width": 1300, "height": round(under) + 80})
    page.click(CHAT)
    page.keyboard.press("End")
    before = state(page)
    assert before["values"] == ["", DEEP, "__other"] and before["chosen"] == [DEEP] and before["active"] == "__other", before
    assert before["scroll"] == before["most"] > 0 and before["bottom"] <= before["window"][1], before

    page.evaluate("world.release()")
    page.wait_for_function("document.querySelectorAll('#as-model-list [role=\"option\"]').length === 32")
    after = state(page)
    # Still open, in the same place, scrolled to the same place, with the keyboard on the same option.
    assert after["values"] == VALUES and after["expanded"] == "true" and after["focus"] == "as-model-list", after
    assert (after["scroll"], after["top"], after["bottom"]) == (before["scroll"], before["top"], before["bottom"]), (before, after)
    assert after["active"] == "__other" and after["chosen"] == [DEEP] and after["most"] > before["most"], after
    assert page.inner_text(CHAT) == "GPT-8" and chat_list(page)["group"] == "OpenAI GPT"
    # And it works as before: it scrolls up, and an option is chosen from it.
    page.keyboard.press("Home")
    assert state(page)["scroll"] == 0 and state(page)["first"]
    page.keyboard.press("Enter")
    page.wait_for_function("world.calls.length === 1")
    assert saved(page) == [["assistant_set_model", ""]] and closed(page) and not page.errors
    page.close()


# ---- the wizard's list: the same list, by a picker that sits low on a page that is drawn again under it ---------
WIZARD_LIST = LISTS[WIZARD]
WIZARD_VALUES = [*(m["id"] for m in MANY), "__other"]   # the options' values, top to bottom: no "Default model" here
MANY_SHAPE = [["Claude Sonnet · Balanced speed and quality", [m["name"] for m in MANY[:15]]],
              ["OpenAI GPT · OpenAI models served by Bedrock", [m["name"] for m in MANY[15:]]], OTHER]
# What the checks answer in the app: four rows above the picker, which put it in the lower half of a short window.
CHECKS = [{"key": key, "label": label, "ok": True, "blocking": True, "detail": "Found", "fix": ""}
          for key, label in (("cli", "AWS CLI"), ("docker", "Docker is running"), ("arm", "Docker can build ARM64 images"), ("model", "Bedrock model access"))]
SMALLEST = {"width": 900, "height": 600}   # the app's smallest window (min_size in desktop/app.py)


def checked(page):
    """The models the wizard has run its checks with, in order. The first is the check made as the step opens."""
    calls = page.evaluate("world.calls")
    assert all(name == "setup_check_requirements" for name, _ in calls), calls
    return [model_id for _, model_id in calls]


def attached(at):
    """The open list is by its button: right under it or right above it, and all of it inside the window."""
    by = at["under"] <= at["top"] <= at["under"] + 8 or at["above"] - 8 <= at["bottom"] <= at["above"]
    return by and at["top"] >= 0 and at["bottom"] <= at["window"][1] and at["left"] >= 0 and at["right"] <= at["window"][0]


def wizard_open(page):
    return page.is_visible("#setup") and page.evaluate("window.Setup.isOpen()")


def test_the_wizards_picker_is_a_button_and_a_list_of_the_pages_own_with_the_groups_its_select_had(browser):
    page = open_app(browser, models=ALL, default=ERGO)
    to_wizard(page)
    # No <select> on the step: a button named "Default model", as wide as its field, that says what is chosen
    # and that it opens a list.
    assert page.locator("#setup-body select").count() == 0 and page.eval_on_selector(WIZARD, "(el) => el.tagName") == "BUTTON"
    assert page.get_by_role("button", name="Default model", exact=True).count() == 1 and page.inner_text(WIZARD) == "Amazon Ergo 1.0"
    assert page.get_attribute(WIZARD, "aria-haspopup") == "listbox" and closed(page, WIZARD)
    edges = "(el) => { const b = el.getBoundingClientRect(); return [b.left, b.right]; }"
    assert page.eval_on_selector(WIZARD, edges) == page.eval_on_selector(".su-model .field", edges)

    page.click(WIZARD)
    assert page.get_attribute(WIZARD, "aria-expanded") == "true" and page.get_attribute(WIZARD, "aria-controls") == "su-model-list"
    assert page.get_by_role("listbox", name="Default model").count() == 1
    # Top to bottom, what the <select> had: a group for each Claude family, the two other providers', "Other model id…".
    said = chat_list(page, WIZARD)
    assert said["shape"] == [*WIZARD_CLAUDE, WIZARD_OPENAI, WIZARD_AMAZON, OTHER]
    for heading, labels in said["shape"][:-1]:   # each group is named by its heading
        group = page.get_by_role("group", name=heading, exact=True)
        assert group.count() == 1 and group.get_by_role("option").count() == len(labels)
    # Every option says whether it is the chosen one, and one is.
    assert page.locator(f'{WIZARD_LIST} [role="option"]:not([aria-selected="true"]):not([aria-selected="false"])').count() == 0
    assert said["chosen"] == ERGO and said["group"] == WIZARD_AMAZON[0]
    assert page.get_by_role("option", selected=True).inner_text() == "Amazon Ergo 1.0"
    # With room under the button the list is there, starting at the button's left edge and at least as wide.
    at = state(page, WIZARD)
    assert attached(at) and at["under"] <= at["top"] and at["chosen_seen"] and at["focus"] == "su-model-list", at
    assert at["left"] == pytest.approx(at["button"][0], abs=0.5) and at["right"] >= at["button"][1] - 0.5, at
    # A heading is not a choice: a click on one does nothing.
    page.click(f'{WIZARD_LIST} [role="group"] > :not([role="option"]) >> nth=1')
    assert page.locator(WIZARD_LIST).count() == 1 and checked(page) == [ERGO]
    page.keyboard.press("Escape")
    assert closed(page, WIZARD)

    # The field's name is the button's label: a click on it is a click on the button. The notes under it are not.
    page.click('label[for="su-model-pick"]')
    assert page.locator(WIZARD_LIST).count() == 1
    page.click('label[for="su-model-pick"]')
    assert closed(page, WIZARD)
    page.click(".su-model small >> nth=1")
    assert closed(page, WIZARD) and checked(page) == [ERGO] and not page.errors
    page.close()


def test_thirty_models_in_the_smallest_window_open_above_the_button_and_scroll_both_ways_as_often_as_asked(browser):
    page = open_app(browser, models=MANY, default=DEEP, checks=CHECKS, **SMALLEST)
    to_wizard(page)
    page.wait_for_selector(".su-check.pending", state="detached")
    assert shape(page, WIZARD) == MANY_SHAPE
    page.click(WIZARD)
    at = state(page, WIZARD)
    # The picker is low in the window, so the list is above the button: all of it inside the window, and shorter
    # than its thirty models, so it scrolls inside itself.
    assert at["window"] == [900, 600] and at["under"] > 300 and attached(at) and at["bottom"] <= at["above"], at
    assert at["shown"] >= 4 and at["most"] > 500 and at["values"] == WIZARD_VALUES, at
    # It opens on the chosen option: marked, in view, and where the keyboard is. The keyboard is in the list.
    assert at["chosen"] == [DEEP] and at["chosen_seen"] and at["active"] == DEEP and at["focus"] == "su-model-list", at
    assert at["scroll"] > 0 and not at["first"], at
    # It is in front of the wizard, which covers the page: its corners and its middle are the list's.
    on = page.evaluate("""([s, at]) => [[at.left + 4, at.top + 4], [at.right - 4, at.top + 4], [at.left + 4, at.bottom - 4], [at.right - 4, at.bottom - 4],
                                        [(at.left + at.right) / 2, (at.top + at.bottom) / 2]]
                                       .map(([x, y]) => !!document.elementFromPoint(x, y)?.closest(s))""", [WIZARD_LIST, at])
    assert on == [True] * 5

    middle = ((at["left"] + at["right"]) / 2, (at["top"] + at["bottom"]) / 2)
    page.mouse.move(*middle)
    top, bottom = f"document.querySelector('{WIZARD_LIST}').scrollTop === 0", (
        "(s) => { const l = document.querySelector(s); return l.scrollTop >= l.scrollHeight - l.clientHeight - 1; }")
    page.mouse.wheel(0, -4000)   # up first, from where it opened
    page.wait_for_function(top)
    assert state(page, WIZARD)["first"]
    for _ in range(3):   # to the bottom and back to the top, more than once
        page.mouse.wheel(0, 4000)
        page.wait_for_function(bottom, arg=WIZARD_LIST)
        down = state(page, WIZARD)
        assert down["last"] and not down["first"], down
        page.mouse.wheel(0, -4000)
        page.wait_for_function(top)
        up = state(page, WIZARD)
        assert up["first"] and not up["last"], up
    # A little at a time, both ways, comes back to where it started.
    for step in (120, 120, 120, -120, -120, -120):
        before = state(page, WIZARD)["scroll"]
        page.mouse.wheel(0, step)
        page.wait_for_function("([s, to]) => document.querySelector(s).scrollTop === to", arg=[WIZARD_LIST, before + step])
    # Scrolling chose nothing and moved nothing else: the list is where it was, open, and nothing was checked.
    after = state(page, WIZARD)
    assert (after["scroll"], after["top"], after["bottom"]) == (0, at["top"], at["bottom"]) and after["chosen"] == [DEEP]
    assert page.eval_on_selector(".setup-main", "(el) => el.scrollTop") == 0 and checked(page) == [DEEP]

    # A click in the middle of the list lands on an option, not on the wizard behind it: that model is checked.
    under = page.evaluate("([s, [x, y]]) => document.elementFromPoint(x, y).closest(`${s} [role='option']`)?.dataset.value", [WIZARD_LIST, middle])
    assert under in WIZARD_VALUES[:-1] and under != DEEP
    page.mouse.click(*middle)
    page.wait_for_function("world.calls.length === 2")
    assert checked(page) == [DEEP, under] and closed(page, WIZARD) and wizard_open(page) and not page.errors
    page.close()


def test_the_wizards_model_is_chosen_with_the_mouse_or_with_the_keyboard_alone(browser):
    page = open_app(browser, models=MANY, checks=CHECKS, **SMALLEST)
    to_wizard(page)
    label = lambda text: page.wait_for_function("([s, t]) => document.querySelector(s)?.textContent === t", arg=[f"{WIZARD} span", text])
    focused = lambda: page.evaluate("document.activeElement.id")
    # The checks are back and the step is drawn again with them. The keyboard is still on the picker's button.
    landed = lambda: page.wait_for_function("document.querySelectorAll('.su-check.ok').length === 4") and focused() == "su-model-pick"
    assert landed() is False and page.inner_text(WIZARD) == "Claude Sonnet 5"   # nothing has put the keyboard there yet

    # The mouse: a click on an option checks that model and closes the list. The keyboard is back on the button,
    # and stays there while the step is drawn again around it.
    pick(page, DEEP, WIZARD)
    page.wait_for_function("world.calls.length === 2")
    assert checked(page) == [SONNET, DEEP] and closed(page, WIZARD) and focused() == "su-model-pick"
    label("GPT-8")
    assert landed() and page.locator("#su-model").count() == 0

    # The keyboard alone, from the button: Enter opens the list on the chosen option.
    page.keyboard.press("Enter")
    at = state(page, WIZARD)
    assert at["focus"] == "su-model-list" and at["active"] == DEEP and at["active_seen"] and at["chosen"] == [DEEP], at
    # Home and End go to the first and the last option, and the list goes with them.
    page.keyboard.press("Home")
    at = state(page, WIZARD)
    assert at["active"] == WIZARD_VALUES[0] and at["first"] and at["scroll"] == 0, at
    page.keyboard.press("End")
    at = state(page, WIZARD)
    assert at["active"] == "__other" and at["last"] and at["scroll"] == at["most"], at
    # Up and Down go through every option, one at a time, and stop at the ends. The option the keyboard is on is in view.
    for key, values in (("ArrowUp", [*WIZARD_VALUES[-2::-1], WIZARD_VALUES[0]]), ("ArrowDown", [*WIZARD_VALUES[1:], "__other"])):
        for value in values:
            page.keyboard.press(key)
            at = state(page, WIZARD)
            assert at["active"] == value and at["active_seen"] and attached(at), (key, value, at)
    # Moving chose nothing.
    assert at["chosen"] == [DEEP] and len(checked(page)) == 2
    # Enter chooses the option the keyboard is on: checked, the list closed, the keyboard back on the button.
    page.keyboard.press("Home")
    page.keyboard.press("ArrowDown")
    page.keyboard.press("Enter")
    page.wait_for_function("world.calls.length === 3")
    assert checked(page)[-1] == WIZARD_VALUES[1] and closed(page, WIZARD) and focused() == "su-model-pick"
    label("Claude Sonnet 18")
    assert landed()

    # Space opens the list and chooses, too.
    page.keyboard.press("Space")
    assert state(page, WIZARD)["active"] == WIZARD_VALUES[1]
    page.keyboard.press("ArrowDown")
    page.keyboard.press("Space")
    page.wait_for_function("world.calls.length === 4")
    assert checked(page)[-1] == WIZARD_VALUES[2] and closed(page, WIZARD) and focused() == "su-model-pick"
    label("Claude Sonnet 17")
    assert landed()
    # An arrow on the button opens the list, as it does a <select>. Choosing what is chosen already checks nothing.
    page.keyboard.press("ArrowDown")
    assert state(page, WIZARD)["active"] == WIZARD_VALUES[2] and state(page, WIZARD)["chosen"] == [WIZARD_VALUES[2]]
    page.keyboard.press("Enter")
    assert closed(page, WIZARD) and focused() == "su-model-pick"
    pick(page, WIZARD_VALUES[2], WIZARD)   # and with the mouse
    assert focused() == "su-model-pick" and len(checked(page)) == 4

    # "Other model id…" by keyboard shows the "Model id" box with the cursor in it. Nothing is checked yet.
    page.keyboard.press("ArrowUp")
    page.keyboard.press("End")
    page.keyboard.press("Enter")
    assert closed(page, WIZARD) and focused() == "su-model" and page.inner_text(WIZARD) == OTHER and len(checked(page)) == 4
    assert chosen(page, WIZARD) == "__other"
    # Chosen again, it puts the cursor back in the box.
    pick(page, "__other", WIZARD)
    assert focused() == "su-model" and len(checked(page)) == 4
    # An id typed there and confirmed with Enter is checked as typed, and the picker stays on "Other model id…".
    page.fill("#su-model", CUSTOM)
    page.press("#su-model", "Enter")
    page.wait_for_function("world.calls.length === 5")
    page.wait_for_function("document.querySelectorAll('.su-check.ok').length === 4")
    assert checked(page)[-1] == CUSTOM and page.input_value("#su-model") == CUSTOM and page.inner_text(WIZARD) == OTHER
    # A listed model after that takes the box away.
    pick(page, DEEP, WIZARD)
    page.wait_for_function("world.calls.length === 6")
    assert checked(page)[-1] == DEEP and landed() and page.locator("#su-model").count() == 0 and page.inner_text(WIZARD) == "GPT-8"
    assert wizard_open(page) and not page.errors
    page.close()


def test_escape_and_a_click_outside_close_the_wizards_list_check_nothing_and_leave_the_wizard_open(browser):
    page = open_app(browser, models=MANY, default=DEEP, checks=CHECKS, **SMALLEST)
    to_wizard(page)
    page.wait_for_selector(".su-check.pending", state="detached")
    # What the rest of the app hears of the keys pressed in the list.
    page.evaluate("() => { window.heard = []; document.addEventListener('keydown', (e) => window.heard.push(e.key)); }")
    focused = lambda: page.evaluate("document.activeElement.id")

    # Escape: the list closes, the keyboard is back on the button, and the option it was on is not chosen.
    page.click(WIZARD)
    page.keyboard.press("ArrowUp")
    page.keyboard.press("ArrowUp")
    assert state(page, WIZARD)["active"] == WIZARD_VALUES[WIZARD_VALUES.index(DEEP) - 2]
    page.keyboard.press("Escape")
    assert closed(page, WIZARD) and focused() == "su-model-pick" and page.inner_text(WIZARD) == "GPT-8" and wizard_open(page)
    assert page.evaluate("window.heard") == []   # the arrows and the Escape were the list's alone
    # Opened again, it is on the chosen option, not on where the keyboard was left.
    page.click(WIZARD)
    assert state(page, WIZARD)["active"] == DEEP and state(page, WIZARD)["chosen"] == [DEEP]

    # A click outside the list closes it. The click is its own: the keyboard is not pulled back to the button.
    page.click(".setup-rail", position={"x": 130, "y": 400})   # an empty part of the wizard's side rail
    assert closed(page, WIZARD) and focused() != "su-model-pick" and wizard_open(page)
    # So does a click on the button.
    page.click(WIZARD)
    assert page.locator(WIZARD_LIST).count() == 1
    page.click(WIZARD)
    assert closed(page, WIZARD)
    # Tab closes it and goes on from the button.
    page.click(WIZARD)
    page.keyboard.press("Tab")
    assert closed(page, WIZARD) and focused() not in ("su-model-pick", "su-model-list")
    assert page.evaluate("document.activeElement.closest('#setup') !== null")
    # None of that chose a model, and the step is as it was.
    assert checked(page) == [DEEP] and chosen(page, WIZARD) == DEEP and page.locator(".su-check.ok").count() == 4

    # Leaving the step takes an open list with it, and so does closing the wizard. (Clicks made by the page, as a
    # press of the mouse anywhere outside the list has closed it already.)
    page.click(WIZARD)
    page.evaluate("""document.querySelector('.setup-foot [data-go="account"]').click()""")
    page.wait_for_selector("#su-profile")
    assert page.locator(WIZARD_LIST).count() == 0
    page.click('.setup-foot [data-go="requirements"]:not([disabled])')
    page.click(WIZARD)
    assert page.locator(WIZARD_LIST).count() == 1 and state(page, WIZARD)["chosen"] == [DEEP]   # what was chosen came back with the step
    page.evaluate("document.querySelector('#setup-close').click()")
    assert page.locator(WIZARD_LIST).count() == 0 and page.is_hidden("#setup")
    assert checked(page) == [DEEP] and not page.errors
    page.close()


def test_the_wizards_list_stays_open_where_it_is_scrolled_to_when_the_checks_land_under_it(browser):
    # The last check comes back with something to fix, which makes its row taller and moves the picker down.
    checks = [*CHECKS[:3], {**CHECKS[3], "ok": False, "blocking": False, "detail": "Not confirmed", "fix": "Enable access to the model in the Bedrock console. " * 4}]
    page = open_app(browser, models=MANY, default=DEEP, checks=checks, **SMALLEST)
    page.evaluate("() => { world.checking = new Promise((done) => { world.landed = done; }); }")   # the checks are kept back
    to_wizard(page)
    assert page.locator(".su-check.pending").count() == 4
    page.eval_on_selector(WIZARD, "(el) => { el.dataset.was = 'here'; }")   # the button there is now
    page.click(WIZARD)
    for key in ("Home", "ArrowDown", "ArrowDown", "ArrowDown", "ArrowDown"):
        page.keyboard.press(key)
    middle = page.eval_on_selector(WIZARD_LIST, "(el) => { const b = el.getBoundingClientRect(); return [(b.left + b.right) / 2, (b.top + b.bottom) / 2]; }")
    page.mouse.move(*middle)
    page.mouse.wheel(0, 150)
    page.wait_for_function("(s) => document.querySelector(s).scrollTop === 150", arg=WIZARD_LIST)
    before = state(page, WIZARD)
    assert attached(before) and before["scroll"] == 150 and before["active"] == WIZARD_VALUES[4] and before["chosen"] == [DEEP], before

    page.evaluate("world.landed()")
    page.wait_for_selector(".su-check.warn")
    assert page.locator(".su-check.pending").count() == 0 and page.get_attribute(WIZARD, "data-was") is None   # drawn again: a new button
    after = state(page, WIZARD)
    # Still open, scrolled to the same place, with the keyboard in it and on the same option.
    assert after["expanded"] == "true" and after["controls"] == "su-model-list" and after["focus"] == "su-model-list", after
    assert (after["scroll"], after["active"], after["chosen"], after["values"]) == (150, WIZARD_VALUES[4], [DEEP], WIZARD_VALUES), after
    # And by the new button, which is not where the old one was.
    assert after["above"] > before["above"] + 10 and attached(after) and after["bottom"] > before["bottom"] + 10, (before, after)
    # It works as before: it scrolls back up, and an option is chosen from it.
    page.keyboard.press("Home")
    assert state(page, WIZARD)["scroll"] == 0 and state(page, WIZARD)["first"]
    page.keyboard.press("Enter")
    page.wait_for_function("world.calls.length === 2")
    assert checked(page) == [DEEP, WIZARD_VALUES[0]] and closed(page, WIZARD) and not page.errors
    page.close()


def test_the_wizards_list_follows_its_button_when_the_page_scrolls_or_the_window_changes_and_closes_when_the_button_is_gone(browser):
    page = open_app(browser, models=MANY, default=DEEP, checks=CHECKS, height=340)
    to_wizard(page)
    page.wait_for_selector(".su-check.pending", state="detached")
    scroll = lambda top: page.eval_on_selector(".setup-main", "(el, top) => { el.scrollTop = top; return el.scrollTop; }", top)
    frame = lambda: page.evaluate("() => new Promise((done) => requestAnimationFrame(() => requestAnimationFrame(done)))")
    # A window so short that the step scrolls. Scrolled to its end, the picker is near the top of the window and
    # the room is under the button: the list opens there, though not all of it fits, and is as tall as that room.
    assert scroll(10_000) > 100
    page.click(WIZARD)
    low = state(page, WIZARD)
    assert attached(low) and low["under"] <= low["top"] and low["above"] < 150 and low["bottom"] - low["top"] < 330, low
    assert low["chosen_seen"] and low["shown"] >= 4, low

    # The step scrolled back to its top takes the button down the window, and the list with it: above it now.
    page.keyboard.press("Home")
    assert scroll(0) == 0
    frame()
    high = state(page, WIZARD)
    assert high["above"] > low["above"] + 100 and attached(high) and high["bottom"] <= high["above"], (low, high)
    assert high["focus"] == "su-model-list" and high["active"] == WIZARD_VALUES[0] and high["expanded"] == "true", high
    # A taller window: it stays by the button, and takes the room there is now.
    page.set_viewport_size({"width": 1000, "height": 700})
    frame()
    tall = state(page, WIZARD)
    assert tall["window"] == [1000, 700] and attached(tall) and tall["bottom"] - tall["top"] > high["bottom"] - high["top"], (high, tall)
    # A window that ends well above the button: with nothing to be by, the list closes. Nothing was chosen.
    page.set_viewport_size({"width": 1000, "height": 200})
    page.wait_for_selector(WIZARD_LIST, state="detached")
    assert page.get_attribute(WIZARD, "aria-expanded") == "false" and checked(page) == [DEEP] and wizard_open(page) and not page.errors
    page.close()


def test_the_wizard_shows_an_id_the_list_does_not_have_and_takes_one_when_the_list_cannot_be_read(browser):
    # A saved id the list does not have is in the "Model id" box, and the picker is on "Other model id…".
    page = open_app(browser, models=MANY, default=CUSTOM)
    to_wizard(page)
    assert page.inner_text(WIZARD) == OTHER and page.input_value("#su-model") == CUSTOM
    said = chat_list(page, WIZARD)
    assert said["shape"] == MANY_SHAPE and said["chosen"] == "__other" and said["group"] is None
    assert checked(page) == [CUSTOM] and not page.errors
    page.close()

    # The list could not be read: the picker says so, still offers "Other model id…", and the box is there.
    page = open_app(browser, models=[], error="AccessDeniedException: not allowed to list models")
    to_wizard(page)
    assert page.eval_on_selector(WIZARD, "(el) => el.tagName") == "BUTTON" and page.inner_text(WIZARD) == OTHER
    assert "Couldn't list the models (AccessDeniedException: not allowed to list models). Enter a model id instead." in page.inner_text(".su-model small >> nth=0")
    assert page.input_value("#su-model") == SONNET and page.get_attribute("#su-model", "placeholder") == PLACEHOLDER
    assert shape(page, WIZARD) == [OTHER] and chosen(page, WIZARD) == "__other"
    pick(page, "__other", WIZARD)   # the one choice there is: the cursor goes to the box
    assert page.evaluate("document.activeElement.id") == "su-model"
    page.fill("#su-model", CUSTOM)
    page.press("#su-model", "Enter")
    page.wait_for_function("world.calls.length === 2")
    assert checked(page) == [SONNET, CUSTOM] and not page.errors
    page.close()


# ---- Settings' list: the same list again, by a button in a dialog that is in front of the page and scrolls ------
SET_LIST = LISTS[SETTINGS]
SET_VALUES = [m["id"] for m in MANY]   # the options' values, top to bottom: no "Default model" and no "Other model id…" here
SET_SHAPE = [*(m["name"] for m in MANY[:15]), ["OpenAI GPT", [m["name"] for m in MANY[15:]]]]
CARD = "#settings-modal .modal-card"
NOTE_LIVE = ("Used by every project that doesn't set its own in its Configuration tab, and by Tasks. "
             "A change applies from the next run; nothing is redeployed.")
NOTE_OLD = ("This deployment was made before the model could be changed here. Run setup and choose Update the deployment once; "
            "after that, a change here applies from the next run.")
FRAME = "() => new Promise((done) => requestAnimationFrame(() => requestAnimationFrame(done)))"


def settings_open(page):
    return page.is_visible("#settings-modal")


def set_calls(page):
    """The models Settings has saved as the default, in order."""
    calls = page.evaluate("world.calls")
    assert all(name == "factory_set_default_model" for name, _ in calls), calls
    return [model_id for _, model_id in calls]


def test_settings_picker_is_a_button_and_a_list_of_the_pages_own_with_what_its_select_had(browser):
    page = open_app(browser, models=ALL, default=ERGO)
    to_settings(page)
    # No <select> in the dialog: a button named "Default model", as wide as its field, that says what is chosen
    # and that it opens a list.
    assert page.locator("#settings-modal select").count() == 0 and page.eval_on_selector(SETTINGS, "(el) => el.tagName") == "BUTTON"
    assert page.get_by_role("button", name="Default model", exact=True).count() == 1 and page.inner_text(SETTINGS) == "Amazon Ergo 1.0"
    assert page.get_attribute(SETTINGS, "aria-haspopup") == "listbox" and closed(page, SETTINGS)
    assert page.locator(f"{SETTINGS} svg").count() == 1   # the chevron
    edges = "(el) => { const b = el.getBoundingClientRect(); return [b.left, b.right]; }"
    assert page.eval_on_selector(SETTINGS, edges) == pytest.approx(page.eval_on_selector("#settings-form .field:has(#set-model)", edges), abs=0.5)
    assert page.inner_text("#set-model-note") == NOTE_LIVE

    page.click(SETTINGS)
    assert page.get_attribute(SETTINGS, "aria-expanded") == "true" and page.get_attribute(SETTINGS, "aria-controls") == "set-model-list"
    assert page.get_by_role("listbox", name="Default model").count() == 1
    # Top to bottom, what the <select> had: the Claude models with no heading, then the two other providers' groups.
    said = chat_list(page, SETTINGS)
    assert said["shape"] == [*CLAUDE_LABELS, ["OpenAI GPT", OPENAI_LABELS], ["Amazon Ergo", AMAZON_LABELS]]
    for heading, labels in said["shape"][len(CLAUDE_LABELS):]:   # each group is named by its heading
        group = page.get_by_role("group", name=heading, exact=True)
        assert group.count() == 1 and group.get_by_role("option").count() == len(labels)
    # Every option says whether it is the chosen one, and one is.
    assert page.locator(f'{SET_LIST} [role="option"]:not([aria-selected="true"]):not([aria-selected="false"])').count() == 0
    assert said["chosen"] == ERGO and said["group"] == "Amazon Ergo"
    assert page.get_by_role("option", selected=True).inner_text() == "Amazon Ergo 1.0"
    # It is by the button, starting at the button's left edge and at least as wide, with the keyboard in it.
    at = state(page, SETTINGS)
    assert attached(at) and at["chosen_seen"] and at["focus"] == "set-model-list", at
    assert at["left"] == pytest.approx(at["button"][0], abs=0.5) and at["right"] >= at["button"][1] - 0.5, at
    # A heading is not a choice: a click on one does nothing.
    page.click(f'{SET_LIST} [role="group"] > :not([role="option"]) >> nth=1')
    assert page.locator(SET_LIST).count() == 1 and set_calls(page) == []
    page.keyboard.press("Escape")
    assert closed(page, SETTINGS) and settings_open(page)

    # The field's name is the button's label: a click on it is a click on the button. The note under it is not.
    page.click('label[for="set-model"]')
    assert page.locator(SET_LIST).count() == 1
    page.click('label[for="set-model"]')
    assert closed(page, SETTINGS)
    page.click("#set-model-note")
    assert closed(page, SETTINGS) and settings_open(page) and set_calls(page) == [] and not page.errors
    page.close()

    # A saved id the list does not have is first, shown by its id, and is the one chosen.
    page = open_app(browser, models=ALL, default=CUSTOM)
    to_settings(page)
    assert page.inner_text(SETTINGS) == CUSTOM
    said = chat_list(page, SETTINGS)
    assert said["shape"] == [CUSTOM, *CLAUDE_LABELS, ["OpenAI GPT", OPENAI_LABELS], ["Amazon Ergo", AMAZON_LABELS]]
    assert said["chosen"] == CUSTOM and said["group"] is None and "Other model id" not in said["html"]
    assert set_calls(page) == [] and not page.errors
    page.close()


def test_thirty_models_in_the_smallest_window_scroll_both_ways_in_front_of_settings_as_often_as_asked(browser):
    page = open_app(browser, models=MANY, default=DEEP, **SMALLEST)
    to_settings(page)
    assert shape(page, SETTINGS) == SET_SHAPE
    page.click(SETTINGS)
    at = state(page, SETTINGS)
    # The list is by the button, on the side with the room: all of it inside the window, and shorter than its
    # thirty models, so it scrolls inside itself.
    assert at["window"] == [900, 600] and attached(at), at
    assert at["shown"] >= 4 and at["most"] > 500 and at["values"] == SET_VALUES, at
    # It opens on the chosen option: marked, in view, and where the keyboard is. The keyboard is in the list.
    assert at["chosen"] == [DEEP] and at["chosen_seen"] and at["active"] == DEEP and at["focus"] == "set-model-list", at
    assert at["scroll"] > 0 and not at["first"], at
    # It is in front of the dialog, and not cut by the dialog's card: its corners and its middle are the list's.
    on = page.evaluate("""([s, at]) => [[at.left + 4, at.top + 4], [at.right - 4, at.top + 4], [at.left + 4, at.bottom - 4], [at.right - 4, at.bottom - 4],
                                        [(at.left + at.right) / 2, (at.top + at.bottom) / 2]]
                                       .map(([x, y]) => !!document.elementFromPoint(x, y)?.closest(s))""", [SET_LIST, at])
    assert on == [True] * 5

    middle = ((at["left"] + at["right"]) / 2, (at["top"] + at["bottom"]) / 2)
    page.mouse.move(*middle)
    top, bottom = f"document.querySelector('{SET_LIST}').scrollTop === 0", (
        "(s) => { const l = document.querySelector(s); return l.scrollTop >= l.scrollHeight - l.clientHeight - 1; }")
    page.mouse.wheel(0, -4000)   # up first, from where it opened
    page.wait_for_function(top)
    assert state(page, SETTINGS)["first"]
    for _ in range(3):   # to the bottom and back to the top, more than once
        page.mouse.wheel(0, 4000)
        page.wait_for_function(bottom, arg=SET_LIST)
        down = state(page, SETTINGS)
        assert down["last"] and not down["first"], down
        page.mouse.wheel(0, -4000)
        page.wait_for_function(top)
        up = state(page, SETTINGS)
        assert up["first"] and not up["last"], up
    # A little at a time, both ways, comes back to where it started.
    for step in (120, 120, 120, -120, -120, -120):
        before = state(page, SETTINGS)["scroll"]
        page.mouse.wheel(0, step)
        page.wait_for_function("([s, to]) => document.querySelector(s).scrollTop === to", arg=[SET_LIST, before + step])
    # Scrolling chose nothing and moved nothing else: the list is where it was, open, and nothing was saved.
    after = state(page, SETTINGS)
    assert (after["scroll"], after["top"], after["bottom"]) == (0, at["top"], at["bottom"]) and after["chosen"] == [DEEP]
    assert page.eval_on_selector(CARD, "(el) => el.scrollTop") == 0 and set_calls(page) == []

    # A click in the middle of the list lands on an option, not on the dialog behind it: that model is saved.
    under = page.evaluate("([s, [x, y]]) => document.elementFromPoint(x, y).closest(`${s} [role='option']`)?.dataset.value", [SET_LIST, middle])
    assert under in SET_VALUES and under != DEEP
    page.mouse.click(*middle)
    page.wait_for_function("world.calls.length === 1")
    assert set_calls(page) == [under] and closed(page, SETTINGS) and settings_open(page) and not page.errors
    page.close()


def test_settings_model_is_chosen_with_the_mouse_or_with_the_keyboard_alone_and_saved_once(browser):
    page = open_app(browser, models=MANY, **SMALLEST)
    to_settings(page)
    label = lambda text: page.wait_for_function("([s, t]) => document.querySelector(s)?.textContent === t", arg=[f"{SETTINGS} span", text])
    focused = lambda: page.evaluate("document.activeElement.id")
    toasts = lambda: page.evaluate("window.toasted")
    # The save answers when the test says so (`world.go()`), and refuses a model while `world.refuse` is set. Every
    # toast is kept in `window.toasted`, as the page takes one away after a few seconds.
    page.evaluate("""() => {
      window.toasted = [];
      new MutationObserver((changes) => changes.forEach((c) => c.addedNodes.forEach((n) => window.toasted.push(n.textContent.trim()))))
        .observe(document.querySelector("#toasts"), { childList: true });
      const set = window.pywebview.api.factory_set_default_model;
      world.wait = () => { world.saving = new Promise((done) => { world.go = done; }); };
      window.pywebview.api.factory_set_default_model = async (id) => {
        await world.saving;
        if (world.refuse) throw new Error("ValueError: Bedrock refused that model");
        return set(id);
      };
    }""")
    assert page.inner_text(SETTINGS) == "Claude Sonnet 5"

    # The mouse: a click on an option closes the list and saves that model. While it is being saved the button is
    # disabled and says what was picked; after it, the button says the model, is enabled again and has the keyboard.
    page.evaluate("world.wait()")
    pick(page, DEEP, SETTINGS)
    assert page.is_disabled(SETTINGS) and page.inner_text(SETTINGS) == "GPT-8" and closed(page, SETTINGS) and set_calls(page) == []
    page.click(SETTINGS, force=True)   # a disabled button opens nothing
    assert page.locator(SET_LIST).count() == 0
    page.evaluate("world.go()")
    page.wait_for_selector(f"{SETTINGS}:not([disabled])")
    label("GPT-8")
    assert set_calls(page) == [DEEP] and toasts() == ["Agents now use GPT-8, from their next run"]
    assert focused() == "set-model" and chosen(page, SETTINGS) == DEEP and settings_open(page)

    # The keyboard alone, from the button: Enter opens the list on the chosen option.
    page.keyboard.press("Enter")
    at = state(page, SETTINGS)
    assert at["focus"] == "set-model-list" and at["active"] == DEEP and at["active_seen"] and at["chosen"] == [DEEP], at
    # Home and End go to the first and the last option, and the list goes with them.
    page.keyboard.press("Home")
    at = state(page, SETTINGS)
    assert at["active"] == SET_VALUES[0] and at["first"] and at["scroll"] == 0, at
    page.keyboard.press("End")
    at = state(page, SETTINGS)
    assert at["active"] == SET_VALUES[-1] and at["last"] and at["scroll"] == at["most"], at
    # Up and Down go through every option, one at a time, and stop at the ends. The option the keyboard is on is in view.
    for key, values in (("ArrowUp", [*SET_VALUES[-2::-1], SET_VALUES[0]]), ("ArrowDown", [*SET_VALUES[1:], SET_VALUES[-1]])):
        for value in values:
            page.keyboard.press(key)
            at = state(page, SETTINGS)
            assert at["active"] == value and at["active_seen"] and attached(at), (key, value, at)
    # Moving chose nothing.
    assert at["chosen"] == [DEEP] and set_calls(page) == [DEEP]
    # Enter chooses the option the keyboard is on: saved once, the list closed, the keyboard back on the button.
    page.keyboard.press("Home")
    page.keyboard.press("ArrowDown")
    page.keyboard.press("Enter")
    page.wait_for_function("world.calls.length === 2")
    page.wait_for_selector(f"{SETTINGS}:not([disabled])")
    label("Claude Sonnet 18")
    assert set_calls(page) == [DEEP, SET_VALUES[1]] and closed(page, SETTINGS) and focused() == "set-model"
    assert toasts()[-1] == "Agents now use Claude Sonnet 18, from their next run"

    # Space opens the list and chooses, too.
    page.keyboard.press("Space")
    assert state(page, SETTINGS)["active"] == SET_VALUES[1]
    page.keyboard.press("ArrowDown")
    page.keyboard.press("Space")
    page.wait_for_function("world.calls.length === 3")
    page.wait_for_selector(f"{SETTINGS}:not([disabled])")
    label("Claude Sonnet 17")
    assert set_calls(page)[-1] == SET_VALUES[2] and closed(page, SETTINGS) and focused() == "set-model"
    # An arrow on the button opens the list, as it does a <select>. Choosing what is chosen already saves nothing.
    for arrow in ("ArrowDown", "ArrowUp"):
        page.keyboard.press(arrow)
        assert state(page, SETTINGS)["active"] == SET_VALUES[2] and state(page, SETTINGS)["chosen"] == [SET_VALUES[2]]
        page.keyboard.press("Enter")
        assert closed(page, SETTINGS) and focused() == "set-model" and page.is_enabled(SETTINGS)
    pick(page, SET_VALUES[2], SETTINGS)   # and with the mouse
    assert focused() == "set-model" and page.is_enabled(SETTINGS)
    assert len(set_calls(page)) == 3 and len(toasts()) == 3

    # A save the Python side refuses is said, and the button goes back to showing the model that is saved.
    page.evaluate("() => { world.refuse = true; world.wait(); }")
    pick(page, DEEP, SETTINGS)
    assert page.is_disabled(SETTINGS) and page.inner_text(SETTINGS) == "GPT-8"
    page.evaluate("world.go()")
    page.wait_for_selector(f"{SETTINGS}:not([disabled])")
    assert toasts()[-1] == "Bedrock refused that model" and page.inner_text(SETTINGS) == "Claude Sonnet 17" and chosen(page, SETTINGS) == SET_VALUES[2]
    assert focused() == "set-model" and len(set_calls(page)) == 3 and len(toasts()) == 4

    # The keyboard is handed back to the button only if nobody took it elsewhere while the model was being saved.
    page.evaluate("() => { world.refuse = false; world.wait(); }")
    pick(page, DEEP, SETTINGS)
    page.focus("#set-region")
    page.evaluate("world.go()")
    page.wait_for_selector(f"{SETTINGS}:not([disabled])")
    label("GPT-8")
    assert focused() == "set-region" and set_calls(page)[-1] == DEEP and len(set_calls(page)) == 4
    assert settings_open(page) and not page.errors
    page.close()


def test_escape_and_a_click_outside_close_settings_list_save_nothing_and_leave_settings_open(browser):
    page = open_app(browser, models=MANY, default=DEEP, **SMALLEST)
    to_settings(page)
    # What the rest of the app hears of the keys pressed in the list: its own Escape closes the dialog.
    page.evaluate("() => { window.heard = []; document.addEventListener('keydown', (e) => window.heard.push(e.key)); }")
    focused = lambda: page.evaluate("document.activeElement.id")
    backdrop = (20, 300)   # left of the dialog's card
    assert page.evaluate("([x, y]) => document.elementFromPoint(x, y).id", backdrop) == "settings-modal"

    # Escape: the list closes, the keyboard is back on the button, and the option it was on is not chosen.
    page.click(SETTINGS)
    page.keyboard.press("ArrowUp")
    page.keyboard.press("ArrowUp")
    assert state(page, SETTINGS)["active"] == SET_VALUES[SET_VALUES.index(DEEP) - 2]
    page.keyboard.press("Escape")
    assert closed(page, SETTINGS) and focused() == "set-model" and page.inner_text(SETTINGS) == "GPT-8" and settings_open(page)
    assert page.evaluate("window.heard") == []   # the arrows and the Escape were the list's alone
    # Opened again, it is on the chosen option, not on where the keyboard was left.
    page.click(SETTINGS)
    assert state(page, SETTINGS)["active"] == DEEP and state(page, SETTINGS)["chosen"] == [DEEP]
    # Escape with the keyboard on the button, not in the list, closes the list only as well.
    page.focus(SETTINGS)
    assert page.locator(SET_LIST).count() == 1
    page.keyboard.press("Escape")
    assert closed(page, SETTINGS) and focused() == "set-model" and settings_open(page)

    # A click outside the list closes it. The click is its own: the keyboard is not pulled back to the button.
    page.click(SETTINGS)
    page.click("#settings-title")   # on the dialog
    assert closed(page, SETTINGS) and focused() != "set-model" and settings_open(page)
    # A press on the dialog's backdrop closes the list and not Settings. The next one closes Settings, as ever.
    page.click(SETTINGS)
    page.mouse.click(*backdrop)
    assert closed(page, SETTINGS) and settings_open(page)
    page.mouse.click(*backdrop)
    assert not settings_open(page)
    to_settings(page)
    # So does a click on the button.
    page.click(SETTINGS)
    assert page.locator(SET_LIST).count() == 1
    page.click(SETTINGS)
    assert closed(page, SETTINGS) and settings_open(page)
    # Tab closes it and goes on from the button, inside the dialog.
    page.click(SETTINGS)
    page.keyboard.press("Tab")
    assert closed(page, SETTINGS) and focused() not in ("set-model", "set-model-list")
    assert page.evaluate("document.activeElement.closest('#settings-modal') !== null") and settings_open(page)
    # None of that chose a model.
    assert set_calls(page) == [] and chosen(page, SETTINGS) == DEEP and page.inner_text(SETTINGS) == "GPT-8"
    # With the list closed, Escape closes Settings, as ever.
    page.keyboard.press("Escape")
    assert not settings_open(page) and set_calls(page) == [] and not page.errors
    page.close()


def test_whatever_closes_settings_closes_its_open_list_too(browser):
    page = open_app(browser, models=MANY, default=DEEP, **SMALLEST)
    # Each way out of the dialog, taken by the page itself: a press of the mouse anywhere outside the list has
    # closed the list already.
    ways = {"Cancel": "document.querySelector('#settings-modal [data-close]').click()",
            "Save": "document.querySelector('#settings-form').requestSubmit()",
            "Setup": "document.querySelector('#open-setup').click()",
            "closeModals()": "window.CA.closeModals()"}
    for way, script in ways.items():
        to_settings(page)
        page.click(SETTINGS)
        assert page.locator(SET_LIST).count() == 1 and state(page, SETTINGS)["chosen"] == [DEEP], way
        page.evaluate(script)
        page.wait_for_selector("#settings-modal", state="hidden")
        assert page.locator(SET_LIST).count() == 0 and page.locator(".pick-list").count() == 0, way
        assert page.get_attribute(SETTINGS, "aria-expanded") == "false", way
        if way == "Setup":   # the wizard opened in the dialog's place
            assert wizard_open(page)
            page.click("#setup-close")
            page.wait_for_selector("#setup", state="hidden")
    # Opened again, the picker works as before.
    to_settings(page)
    page.click(SETTINGS)
    assert attached(state(page, SETTINGS))
    # Settings asked for again while its list is open is drawn again, without the list.
    page.keyboard.press("Control+,")
    page.wait_for_selector(SET_LIST, state="detached")
    page.wait_for_selector(f"{SETTINGS}:not([disabled])")
    assert closed(page, SETTINGS) and settings_open(page) and page.inner_text(SETTINGS) == "GPT-8"
    assert set_calls(page) == [] and not page.errors
    page.close()


def test_settings_button_is_disabled_and_says_why_while_loading_when_unreadable_and_on_an_old_deployment(browser):
    def opens_nothing(page):
        """Neither the button nor its label opens a list, and the keyboard cannot be put on the button."""
        page.click(SETTINGS, force=True)
        page.click('label[for="set-model"]', force=True)
        page.focus(SETTINGS)
        page.keyboard.press("ArrowDown")
        return page.locator(".pick-list").count() == 0 and page.get_attribute(SETTINGS, "aria-expanded") == "false"

    # While the list is being read.
    page = open_app(browser, hold=True)
    page.click("#settings-btn")
    page.wait_for_selector("#settings-modal")
    assert page.is_disabled(SETTINGS) and page.inner_text(SETTINGS) == "Loading…" and page.inner_text("#set-model-note") == ""
    assert opens_nothing(page)
    page.evaluate("world.release()")
    page.wait_for_selector(f"{SETTINGS}:not([disabled])")
    assert page.inner_text(SETTINGS) == "Claude Sonnet 5" and page.inner_text("#set-model-note") == NOTE_LIVE
    assert chosen(page, SETTINGS) == SONNET and not page.errors
    page.close()

    # When it cannot be read: the note says what went wrong.
    page = open_app(browser)
    page.evaluate("() => { window.pywebview.api.factory_default_model = async () => { throw new Error('RuntimeError: The factory is not deployed'); }; }")
    page.click("#settings-btn")
    page.wait_for_function("(s) => document.querySelector(s).textContent === 'Unavailable'", arg=SETTINGS)
    assert page.is_disabled(SETTINGS) and page.inner_text("#set-model-note") == "The factory is not deployed"
    assert opens_nothing(page) and not page.errors
    page.close()

    # When the deployment cannot take a change: the model in use, and the note on what to do.
    page = open_app(browser)
    page.evaluate("(id) => { window.pywebview.api.factory_default_model = async () => ({ model_id: id, live: false }); }", GPT)
    page.click("#settings-btn")
    page.wait_for_function("(s) => document.querySelector(s).textContent === 'GPT-6.2 Sol'", arg=SETTINGS)
    assert page.is_disabled(SETTINGS) and page.inner_text("#set-model-note") == NOTE_OLD
    assert opens_nothing(page) and saved(page) == [] and not page.errors
    page.close()


def test_settings_list_follows_its_button_when_the_dialog_scrolls_or_the_window_changes_and_closes_when_the_button_is_out_of_view(browser):
    # Three GitHub accounts: with their rows under the picker, the dialog scrolls far enough to take the button
    # out of its view (with one account it scrolls, but not that far).
    page = open_app(browser, models=MANY, default=DEEP, accounts=["beta", "gamma"], **SMALLEST)
    to_settings(page)
    scroll = lambda top: page.eval_on_selector(CARD, "(el, top) => { el.scrollTop = top; return el.scrollTop; }", top)
    # The dialog is taller than the smallest window, so its card scrolls.
    page.click(SETTINGS)
    before = state(page, SETTINGS)
    assert attached(before) and scroll(150) == 150
    page.evaluate(FRAME)
    moved = state(page, SETTINGS)
    # The button went up the window with the dialog's contents, and the list with it: still open, with the keyboard.
    assert moved["above"] == pytest.approx(before["above"] - 150, abs=1) and attached(moved), (before, moved)
    assert moved["focus"] == "set-model-list" and moved["expanded"] == "true" and moved["chosen"] == [DEEP], moved
    # Another window size: it stays by the button.
    page.set_viewport_size({"width": 1000, "height": 700})
    page.evaluate(FRAME)
    resized = state(page, SETTINGS)
    assert resized["window"] == [1000, 700] and attached(resized) and resized["button"] != moved["button"], (moved, resized)
    # The dialog scrolled until the button is out of its view, above the card's top edge though still inside the
    # window: with nothing to be seen by, the list closes. Nothing was chosen.
    page.set_viewport_size(SMALLEST)
    page.evaluate(FRAME)
    assert scroll(0) == 0 and scroll(before["under"] - 6) == pytest.approx(before["under"] - 6, abs=1)
    page.wait_for_selector(SET_LIST, state="detached")
    edges = "(el) => { const b = el.getBoundingClientRect(); return [b.top, b.bottom]; }"
    assert 0 < page.eval_on_selector(SETTINGS, edges)[1] < page.eval_on_selector(CARD, edges)[0]
    assert page.get_attribute(SETTINGS, "aria-expanded") == "false" and settings_open(page)
    assert set_calls(page) == [] and not page.errors
    page.close()
