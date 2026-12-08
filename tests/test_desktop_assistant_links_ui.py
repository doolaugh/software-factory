"""Links open in the person's browser and the app's window stays on the app: a link in an Assistant reply, in the
main chat, in the side chat and in an approval card, and the links the other views show. The real index.html,
styles.css, markdown.js, app.js, factory.js and assistant.js in a headless Chromium with the Python side stubbed.
Skipped where Playwright has no browser to run."""

from pathlib import Path

import pytest

pytest.importorskip("playwright.sync_api")

UI = Path(__file__).parent.parent / "desktop" / "ui"
PULL = "https://github.com/acme/demo/pull/12"
ISSUE = "https://github.com/acme/demo/issues/7"
LOCAL = "http://localhost:8000/login?next=/cart"
SPEC = "https://example.com/spec"
DOCS = "https://example.com/docs"
GUIDE = "https://example.com/guide#redirects"
ASKED = "where is the pull request?"

# What app.js, factory.js and assistant.js ask the Python side for (window.pywebview.api); anything else answers {}.
# The project's chat has one answer with three links in it and a step that waits for an OK, whose card shows an
# issue's text with a link in it. A side chat answers whatever it is asked with a link. Item 7's description has a
# link too. window.opened is every URL open_url was given. window.clicks is, for each click on a link, whether its
# default (going to the page) had been prevented by the time every listener had heard it: the window hears it last.
BRIDGE = f"""
const NOW = Date.now() / 1000;
window.opened = []; window.clicks = [];
window.addEventListener("click", (e) => {{ if (e.target.closest?.("a")) window.clicks.push(e.defaultPrevented); }});
const project = {{ id: "demo", repo_url: "https://github.com/acme/demo", tracker_type: "github", trigger_label: "agent", max_agents: 2,
                  busy: 0, paused: false, has_backlog: false, can_depend: true, counts: {{ READY: 1, IN_REVIEW: 0, FAILED: 0 }} }};
const item = {{ item_id: "7", title: "Fix the login redirect", status: "READY", kind: "task", blocked_by: [], plan_issues: [], labels: [],
               priority: 3, attempts: 0, created_at: NOW, updated_at: NOW, body: "Keep the page that was asked for. See {SPEC} for the rules." }};
const main = {{ v: 3, running: true, events: [
  {{ id: "e1", type: "user", v: 1, at: NOW, text: "{ASKED}" }},
  {{ id: "e2", type: "text", v: 2, at: NOW, text: "It is [pull request 12]({PULL}), for {ISSUE}. Try it at {LOCAL} once it runs." }},
  {{ id: "e3", type: "tool", name: "file_issue", state: "pending", v: 3, at: NOW, summary: "Document the redirect",
     ask: {{ title: "File this issue?", heading: "Document the redirect", markdown: "Write it up as in {DOCS} does.", ok: "File it", no: "Don't" }} }},
] }};
let side = null;
const backend = {{
  get_settings: async () => ({{ arn: "arn:aws:bedrock-agentcore:us-east-1:1:runtime/demo", region: "us-east-1", ui: {{}} }}),
  list_sessions: async () => [], recent_repos: async () => [],
  check_connection: async () => ({{ account: "1", runtime: {{ status: "READY" }} }}),
  factory_overview: async () => ({{ connected: true, paused: false, projects: [project], working: [], needs: [] }}),
  factory_board: async () => ({{ items: [item], hidden_done: 0 }}),
  factory_backlog: async () => ({{ supported: false, issues: [] }}),
  factory_item: async () => ({{ ...item, deps: [], deps_detail: [], plan_detail: [], plan: [], artifacts: [],
                               events: [{{ kind: "phase", message: "Queued", data: null, at: NOW, key: "h1" }}] }}),
  assistant_open: async () => ({{ ...main, workspace: "~/demo", checked_out: false, assistant_model_id: "", default_model_id: "a-model" }}),
  assistant_poll: async (pid, v) => ({{ events: [], v, running: main.running }}),
  assistant_models: async () => ({{ models: [] }}),
  assistant_history: async () => ({{ conversations: [] }}),
  assistant_side_open: async (pid, of, quote) => {{ side = {{ id: "side-1", events: [], v: 0, running: false }}; return {{ ...side, parent: "c1", quote }}; }},
  assistant_side_poll: async (pid, id, v) => ({{ events: side.events.filter((e) => e.v > v), v: side.v, running: false }}),
  assistant_side_send: async (pid, id, text) => {{
    side.events.push({{ id: "s1", type: "user", v: 1, at: NOW, text }}, {{ id: "s2", type: "text", v: 2, at: NOW, text: "The [guide]({GUIDE}) explains it." }});
    side.v = 2;
    return {{ events: side.events, v: side.v, running: false }};
  }},
  open_url: async (url) => {{ window.opened.push(url); }},
}};
window.pywebview = {{ api: new Proxy(backend, {{ get: (target, name) => target[name] || (async () => ({{}})) }}) }};
"""


@pytest.fixture
def page(browser):
    """The app on its one project's board. Nothing the page asks the web for is answered, and each such request is
    kept in page.requests: a window that went to a link's page would have asked for it."""
    page = browser.new_page(viewport={"width": 1500, "height": 800})
    page.errors, page.requests = [], []
    page.on("pageerror", lambda e: page.errors.append(str(e)))
    page.route("http://**", lambda route: (page.requests.append(route.request.url), route.abort()))
    page.route("https://**", lambda route: (page.requests.append(route.request.url), route.abort()))
    page.add_init_script(BRIDGE)
    page.goto((UI / "index.html").as_uri())
    page.wait_for_selector('.board .f-card[data-item="7"]')
    page.home = page.url
    yield page
    assert page.errors == []
    page.close()


def open_chat(page):
    page.click('#f-tabs > [role="tab"][data-ftab="assistant"]')
    page.wait_for_selector("#as-convo .msg-agent a")
    page.wait_for_function("document.activeElement?.id === 'as-input'")   # the chat has put the caret in its composer


def clicked(page):
    """What the clicks on links so far came to: the URLs open_url was given, and whether each click's default was
    prevented. The window is still on the app, and asked the web for nothing."""
    page.evaluate("() => new Promise((done) => requestAnimationFrame(() => setTimeout(done, 50)))")
    assert page.url == page.home and page.requests == []
    return page.evaluate("[window.opened, window.clicks]")


def test_a_link_in_an_assistant_reply_opens_in_the_browser_and_the_window_stays_on_the_app(page):
    open_chat(page)
    links = page.locator("#as-convo .msg-agent a")
    assert [links.nth(i).get_attribute("href") for i in range(links.count())] == [PULL, ISSUE, LOCAL]

    links.nth(0).click()                                    # a link with a text of its own
    assert clicked(page) == [[PULL], [True]]
    links.nth(1).click()                                    # an address written out
    links.nth(2).click()                                    # and a page served from this Mac
    assert clicked(page) == [[PULL, ISSUE, LOCAL], [True, True, True]]
    assert page.locator("#as-convo .msg-user").inner_text() == ASKED     # the conversation is where it was


def test_a_link_in_an_approval_card_opens_in_the_browser_and_answers_nothing(page):
    open_chat(page)
    page.click("#as-convo .as-approve .md a")
    assert clicked(page) == [[DOCS], [True]]
    assert page.locator("#as-convo .as-approve [data-approve]:disabled").count() == 0     # the step still waits for its answer


def test_a_link_in_a_side_chats_reply_opens_in_the_browser(page):
    open_chat(page)
    page.evaluate("""() => {
      const text = document.querySelector("#as-convo .msg-user").firstChild;
      getSelection().setBaseAndExtent(text, 0, text, text.length);
    }""")
    page.wait_for_function("document.querySelector('#as-pick').getClientRects().length > 0")
    page.click("#as-pick")
    page.wait_for_function("document.querySelector('#as-side-view').getClientRects().length > 0")
    page.fill("#as-side-input", "what is a redirect?")
    page.press("#as-side-input", "Enter")
    page.wait_for_selector("#as-side-convo .msg-agent a")

    page.click("#as-side-convo .msg-agent a")
    assert clicked(page) == [[GUIDE], [True]]
    assert page.locator("#as-side-view").is_visible()       # the side chat is still the one on screen


def test_a_link_in_an_items_description_still_opens_once(page):
    page.click('.board .f-card[data-item="7"]')
    page.wait_for_selector("#f-drawer .dr-desc a")
    page.click("#f-drawer .dr-desc a")
    assert clicked(page) == [[SPEC], [True]]


def test_a_link_in_a_session_conversation_still_opens_once(page):
    # The conversation of a session, as renderConversation draws an agent's message, clicked where it stands.
    page.evaluate("""(text) => {
      document.querySelector("#conversation").innerHTML = `<div class="turn msg-agent"><div class="md">${window.renderMarkdown(text)}</div></div>`;
      document.querySelector("#conversation a").click();
    }""", f"The pull request is at {PULL}")
    assert clicked(page) == [[PULL], [True]]


def test_a_link_in_a_view_that_keeps_its_clicks_to_itself_opens_all_the_same(page):
    # A view added later, whose own listener lets no click out of it: its links are caught before it hears them.
    page.evaluate("""(url) => {
      const view = document.createElement("div");
      view.innerHTML = `<p>See <a href="${url}"><b>the docs</b></a>.</p>`;
      view.addEventListener("click", (e) => e.stopPropagation());
      document.body.append(view);
      view.querySelector("b").click();
    }""", DOCS)
    assert page.evaluate("window.opened") == [DOCS]
    assert page.url == page.home and page.requests == []


def test_only_links_to_web_pages_are_handed_to_the_browser(page):
    page.evaluate("""() => {
      document.body.insertAdjacentHTML("beforeend", '<a id="script" href="javascript:void 0">run</a><a id="nowhere">nowhere</a>');
      document.querySelector("#script").click();
      document.querySelector("#nowhere").click();
    }""")
    assert clicked(page) == [[], [False, False]]
