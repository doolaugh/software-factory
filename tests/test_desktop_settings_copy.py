"""The Settings dialog's Claude Code command: one code block as wide as its field, with a copy icon
inside it at the right end. The Codex command under it is the same block again, and one explanation under the
two says what running either does. The real index.html, styles.css and app.js in a headless Chromium with
the Python side stubbed. Skipped where Playwright has no browser to run."""

import json
from pathlib import Path

import pytest

pytest.importorskip("playwright.sync_api")

UI = Path(__file__).parent.parent / "desktop" / "ui"
# Longer than the dialog is wide, as the real one is.
COMMAND = ("claude mcp add --scope user software-factory -- /Applications/Software\\ Factory.app/Contents/MacOS/python "
           "-m desktop.mcp_server --region us-west-2 --table factory-prod")
CODEX = ("codex mcp add software-factory --env 'PYTHONPATH=/Users/me/Software Factory' -- "
         "'/Users/me/Software Factory/.venv/bin/python' -m desktop.mcp_server")
TOAST = "Copied. Paste it into Terminal."

# What app.js asks the Python side for (window.pywebview.api); anything else answers {}. What is copied is kept in window.copied.
BRIDGE = """
const backend = {
  get_settings: async () => ({ arn: "arn:aws:bedrock-agentcore:us-west-2:1:runtime/demo", region: "us-west-2", ui: {} }),
  list_sessions: async () => [], recent_repos: async () => [],
  factory_overview: async () => ({ connected: true, paused: false, projects: [], working: [], needs: [] }),
  factory_mcp_command: async () => ({ command: COMMAND, codex: CODEX }),
  factory_github_accounts: async () => ({ default: "acme", accounts: [{ login: "acme", default: true }] }),
  factory_default_model: async () => ({ model_id: "a-model" }), setup_models: async () => ({ models: [{ id: "a-model", name: "A model" }] }),
  setup_state: async () => ({ profiles: ["default"], profile: "default", has_env_credentials: false, regions: ["us-west-2"], region: "us-west-2",
                              arn: "", model_id: "a-model", alarm_email: "", deploy: { started: false, running: false } }),
};
window.pywebview = { api: new Proxy(backend, { get: (target, name) => target[name] || (async () => ({})) }) };
window.copied = [];
Object.defineProperty(navigator, "clipboard", { value: { writeText: async (text) => { window.copied.push(text); } } });
"""

# The explanation the two commands share: every piece of help text in their group, and where the group and its rows are.
SHARED = """() => {
  const box = (el) => { const b = el.getBoundingClientRect(); return { left: b.left, right: b.right, top: b.top, bottom: b.bottom }; };
  const group = document.querySelector(".set-clients"), form = document.querySelector("#settings-form");
  const said = (within) => [...within.querySelectorAll("small")].filter((el) => /Terminal/.test(el.textContent));
  return {
    help: said(group).map((el) => ({ id: el.id, text: el.textContent, shown: el.getClientRects().length > 0, ...box(el) })),
    everywhere: said(form).length, role: group.getAttribute("role"), described: group.getAttribute("aria-describedby"),
    fields: [...group.querySelectorAll(".field")].map((el) => el.querySelector("span").textContent),
    rows: [...group.querySelectorAll(".set-copy")].map(box), group: box(group),
  };
}"""

# The field's parts, the command's scrolling, and how the icon button is drawn.
MEASURE = """() => {
  const box = (el) => { const b = el.getBoundingClientRect(); return { left: b.left, right: b.right, top: b.top, bottom: b.bottom, width: b.width, height: b.height }; };
  const block = document.querySelector(".set-copy"), field = block.closest(".field"), code = block.querySelector("#set-mcp");
  const button = block.querySelector("#set-mcp-copy"), icon = button.querySelector("svg");
  const range = document.createRange();
  range.selectNodeContents(code);
  const look = (el) => { const c = getComputedStyle(el); return { background: c.backgroundColor, border: c.borderTopWidth, shadow: c.boxShadow, color: c.color, outline: c.outlineStyle, radius: c.borderTopLeftRadius }; };
  return {
    field: box(field), help: box(document.querySelector("#set-clients-help")), other: box(document.querySelector("#set-arn")),
    block: box(block), holds: [...block.children].map((el) => el.id), buttons: field.querySelectorAll("button").length,
    code: box(code), text: box(range), across: code.clientWidth, whole: code.scrollWidth, scrolled: code.scrollLeft,
    selectable: getComputedStyle(code).userSelect,
    button: box(button), icon: box(icon), label: button.textContent.trim(),
    looks: { block: look(block), code: look(code), button: look(button) }, focused: document.activeElement === button,
  };
}"""
CLEAR = "rgba(0, 0, 0, 0)"

# The two command fields side by side: what each is called and holds, where its parts are, and how they are drawn.
# `help` is whatever explanation a field has to itself: none, now that the two share one.
BOTH = """() => {
  const box = (el) => { const b = el.getBoundingClientRect(); return { left: b.left, right: b.right, width: b.width, height: b.height }; };
  const look = (el) => { const c = getComputedStyle(el); return [c.backgroundColor, c.borderTopWidth, c.borderTopLeftRadius, c.boxShadow, c.color, c.font, c.padding, c.outlineStyle]; };
  return [...document.querySelectorAll(".set-copy")].map((block) => {
    const field = block.closest(".field"), code = block.querySelector("code"), button = block.querySelector("button");
    return {
      name: field.querySelector("span").textContent, help: [...field.querySelectorAll("small")].map((el) => el.textContent), top: block.getBoundingClientRect().top,
      bottom: block.getBoundingClientRect().bottom,
      holds: [...block.children].map((el) => el.id), command: code.textContent, across: code.clientWidth, whole: code.scrollWidth,
      label: button.getAttribute("aria-label"), title: button.title, icon: button.innerHTML,
      boxes: [block, button, button.querySelector("svg")].map(box), offset: block.getBoundingClientRect().right - button.getBoundingClientRect().right,
      looks: [block, code, button].map(look), focused: document.activeElement === button,
    };
  });
}"""


def open_settings(browser, scheme="light"):
    page = browser.new_page(viewport={"width": 1100, "height": 900}, color_scheme=scheme)
    page.errors = []
    page.on("pageerror", lambda e: page.errors.append(str(e)))
    page.add_init_script(f"const COMMAND = {json.dumps(COMMAND)}, CODEX = {json.dumps(CODEX)};{BRIDGE}")
    page.goto((UI / "index.html").as_uri())
    page.click("#settings-btn")
    page.wait_for_function("document.querySelector('#set-mcp').textContent")
    return page


def middle(box):
    return (box["top"] + box["bottom"]) / 2


@pytest.mark.parametrize("scheme", ["light", "dark"])
def test_the_command_is_one_block_as_wide_as_the_field_with_the_copy_icon_inside_it(browser, scheme):
    page = open_settings(browser, scheme)
    at = page.evaluate(MEASURE)
    block, button, icon, code = at["block"], at["button"], at["icon"], at["code"]

    # One block with the edges of the field, of the help text under it and of the other fields; no button beside it.
    for edges in (at["field"], at["help"], at["other"]):
        assert block["left"] == pytest.approx(edges["left"], abs=0.1) and block["right"] == pytest.approx(edges["right"], abs=0.1), at
    assert at["holds"] == ["set-mcp", "set-mcp-copy"] and at["buttons"] == 1
    # The block is the shape that is filled in; the command and the icon button are drawn on it with nothing of their own.
    looks = at["looks"]
    assert looks["block"]["background"] != CLEAR and looks["block"]["radius"] != "0px"
    assert looks["code"]["background"] == CLEAR
    assert looks["button"]["background"] == CLEAR and looks["button"]["border"] == "0px" and looks["button"]["shadow"] == "none"

    # The icon: no words, about 16px in a hit area of 24px or more, inside the block at its right end and in its middle.
    assert at["label"] == "" and icon["width"] == pytest.approx(16, abs=0.1) and icon["height"] == pytest.approx(16, abs=0.1)
    assert button["width"] >= 24 and button["height"] >= 24
    assert block["left"] < button["left"] and button["right"] < block["right"] and block["right"] - button["right"] < 12, at
    assert block["top"] <= button["top"] and button["bottom"] <= block["bottom"], at
    assert middle(button) == pytest.approx(middle(block), abs=0.6) and middle(icon) == pytest.approx(middle(button), abs=0.6), at

    # The command is one line, too long for the block; it scrolls in the room left of the icon and can be selected.
    assert at["whole"] > at["across"] and at["scrolled"] == 0 and at["selectable"] == "text"
    assert block["left"] < code["left"] and code["right"] <= button["left"], at
    page.evaluate("document.querySelector('#set-mcp').scrollLeft = 1e6")
    end = page.evaluate(MEASURE)
    assert end["scrolled"] > 0 and end["button"] == button and end["block"] == block   # the icon has not moved
    assert end["text"]["right"] <= end["code"]["right"] + 0.5 <= button["left"] + 0.5, end   # the command's end shows, clear of the icon
    assert page.errors == []
    page.close()


def test_clicking_the_icon_copies_the_whole_command_and_says_so(browser):
    page = open_settings(browser)
    page.click("#set-mcp-copy")
    page.wait_for_selector(".toast.success")
    assert page.evaluate("window.copied") == [COMMAND]   # all of it, not only what shows
    assert page.inner_text(".toast.success").strip() == TOAST
    assert page.errors == []
    page.close()


def test_the_icon_is_a_named_button_the_keyboard_reaches_with_a_focus_ring(browser):
    page = open_settings(browser)
    named = page.get_by_role("button", name="Copy command")
    assert named.count() == 1 and named.get_attribute("id") == "set-mcp-copy" and named.get_attribute("title") == "Copy"
    rest = page.evaluate(MEASURE)["looks"]["button"]
    assert rest["outline"] == "none"

    page.focus("#set-model")   # a field above it; Tab from there, past the chat history's checkbox and whatever the account rows hold
    for _ in range(8):
        page.keyboard.press("Tab")
        if page.evaluate(MEASURE)["focused"]:
            break
    at = page.evaluate(MEASURE)
    assert at["focused"] and at["looks"]["button"]["outline"] == "solid", at

    for presses, key in enumerate(["Enter", "Space"], start=1):
        page.keyboard.press(key)
        page.wait_for_function("(n) => window.copied.length === n", arg=presses)
    assert page.evaluate("window.copied") == [COMMAND, COMMAND]
    assert page.locator(".toast.success").count() == 2

    # Muted at rest, darker under the pointer.
    page.hover("#set-arn")
    page.hover("#set-mcp-copy")
    page.wait_for_function("(rest) => getComputedStyle(document.querySelector('#set-mcp-copy')).color !== rest", arg=rest["color"])
    assert page.errors == []
    page.close()


def test_the_setup_button_reads_setup_and_still_opens_the_wizard(browser):
    page = open_settings(browser)
    button = page.locator("#open-setup")
    assert button.inner_text().strip() == "Setup" and button.get_attribute("class") == "btn btn-ghost"
    assert page.evaluate("[...document.querySelectorAll('button')].filter((b) => /run setup/i.test(b.textContent)).length") == 0
    assert page.is_hidden("#setup")

    button.click()   # closes the dialog and opens the wizard, as before
    page.wait_for_selector("#setup-body select")   # its first step, drawn from setup_state
    assert page.is_visible("#setup") and page.is_hidden("#settings-modal")
    assert page.errors == []
    page.close()


def test_codex_has_a_command_of_its_own_under_claude_code_drawn_the_same(browser):
    page = open_settings(browser)
    claude, codex = page.evaluate(BOTH)   # the two of them, in this order
    assert (claude["name"], codex["name"]) == ("Claude Code", "Codex") and claude["top"] < codex["top"]
    assert codex["holds"] == ["set-codex", "set-codex-copy"] and codex["command"] == CODEX and claude["command"] == COMMAND
    assert claude["help"] == codex["help"] == []   # neither repeats the explanation: see the test below
    # The same block, icon and drawing as the one above, with a name that tells the two buttons apart.
    assert codex["boxes"] == claude["boxes"] and codex["offset"] == claude["offset"] and codex["looks"] == claude["looks"]
    assert codex["icon"] == claude["icon"] and codex["title"] == "Copy" and codex["label"] == "Copy Codex command"
    assert codex["whole"] > codex["across"]   # one line that scrolls, not wrapped
    assert page.errors == []
    page.close()


def test_one_explanation_under_the_two_commands_covers_both_clients(browser):
    page = open_settings(browser)
    at = page.evaluate(SHARED)
    # Said once in the whole dialog, in the group the two rows are in, and shown.
    assert at["fields"] == ["Claude Code", "Codex"] and len(at["help"]) == 1 and at["everywhere"] == 1, at
    said = at["help"][0]
    text = said["text"]
    assert said["shown"] and text.count("Terminal") == 1 and text.count("Claude Code") == 1 and text.count("Codex") == 1
    # What it told each client's reader before: how to set it up, what the client can then do, and what it can't.
    for part in ("once in Terminal", "read the board, file issues and send instructions to the agents from any folder",
                 "change a project's code through this; that stays with the agents"):
        assert part in text, text
    # Under both rows, as wide as they are, and tied to the group for a screen reader.
    claude, codex = at["rows"]
    assert claude["bottom"] < codex["top"] and codex["bottom"] < said["top"] and said["bottom"] <= at["group"]["bottom"] + 0.1, at
    assert said["top"] - codex["bottom"] == pytest.approx(5, abs=0.6)   # as close as any field's help is to its control
    for row in (claude, codex):
        assert row["left"] == pytest.approx(said["left"], abs=0.1) and row["right"] == pytest.approx(said["right"], abs=0.1), at
    assert at["role"] == "group" and at["described"] == said["id"] == "set-clients-help"
    assert page.errors == []
    page.close()


def test_each_icon_copies_its_own_client_s_whole_command(browser):
    page = open_settings(browser)
    for presses, (button, command) in enumerate([("#set-mcp-copy", COMMAND), ("#set-codex-copy", CODEX), ("#set-mcp-copy", COMMAND)], start=1):
        page.click(button)
        page.wait_for_function("(n) => window.copied.length === n", arg=presses)
        assert page.evaluate("window.copied.at(-1)") == command   # all of it, and never the other client's
    assert page.locator(".toast.success").count() == 3
    assert page.errors == []
    page.close()


def test_the_codex_icon_copies_the_whole_codex_command_by_pointer_and_by_keyboard(browser):
    page = open_settings(browser)
    page.click("#set-codex-copy")
    page.wait_for_selector(".toast.success")
    assert page.evaluate("window.copied") == [CODEX]   # all of it, quotes and all, and not the command above
    assert page.inner_text(".toast.success").strip() == TOAST

    page.focus("#set-mcp-copy")
    for _ in range(2):   # the next button after Claude Code's icon; a browser may stop on the scrolling command on the way
        page.keyboard.press("Tab")
        if page.evaluate(BOTH)[1]["focused"]:
            break
    codex = page.evaluate(BOTH)[1]
    assert codex["focused"] and codex["looks"][2][-1] == "solid", codex
    for presses, key in enumerate(["Enter", "Space"], start=2):
        page.keyboard.press(key)
        page.wait_for_function("(n) => window.copied.length === n", arg=presses)
    assert page.evaluate("window.copied") == [CODEX, CODEX, CODEX]
    assert page.locator(".toast.success").count() == 3
    assert page.errors == []
    page.close()
