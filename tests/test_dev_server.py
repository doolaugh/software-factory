"""The desktop UI itself, in a headless browser against the demo server: the things only a running page shows."""

import json
import socket
import subprocess
import sys
import time
from pathlib import Path

import pytest

from desktop import browser

ROOT = Path(__file__).resolve().parent.parent

OPEN_CONFIGURATION = """
await until(() => $('#f-project-list [data-project="demo"]'), "the demo project").then((row) => row.click());
await until(() => $('[data-ftab="settings"]'), "the Configuration tab").then((tab) => tab.click());
const form = await until(() => $("#f-settings-form"), "the settings form");
await sleep(1200);   // the account and model pickers load and repaint their fields
"""


@pytest.fixture(scope="module")
def demo():
    """The demo server on a free port, in its own process: it replaces HOME and AWS for the whole process."""
    try:
        browser.find_browser()
    except RuntimeError:
        pytest.skip("no Chrome-family browser installed")
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    server = subprocess.Popen([sys.executable, "-m", "desktop.dev_server", "--port", str(port)], cwd=ROOT,
                              stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    try:
        deadline = time.time() + 60
        while True:
            try:
                socket.create_connection(("127.0.0.1", port), timeout=0.5).close()
                break
            except OSError:
                assert server.poll() is None, f"the demo server exited:\n{server.stdout.read()}"
                assert time.time() < deadline, "the demo server never came up"
                time.sleep(0.2)
        yield f"http://127.0.0.1:{port}/"
    finally:
        server.terminate()
        server.wait(timeout=10)


def returned(report: str) -> dict:
    assert "The script returned:\n" in report, report
    return json.loads(report.split("The script returned:\n", 1)[1].split("\n", 1)[0])


def test_the_board_shows_the_demo_project(demo):
    report = browser.check_page(demo, """
        await until(() => $('#f-project-list [data-project="demo"]'), "the demo project").then((row) => row.click());
        await until(() => $("#view-factory").innerText.includes("Fix the login redirect"), "the board");
        return { text: $("#view-factory").innerText, failed: (await demo.calls()).filter((c) => !c.ok).map((c) => c.name + ": " + c.error) };
    """, wait_seconds=1, timeout_seconds=40)
    seen = returned(report)
    assert all(title in seen["text"] for title in ("Add a dark mode toggle", "Speed up the search page", "Tidy the README", "Write a changelog"))
    assert seen["failed"] == [] and "Uncaught errors" not in report


def test_saving_the_configuration_tab_saves(demo):
    """It once reloaded the page instead: the form has a field named "id", which hid the form's own id from the submit handler."""
    report = browser.check_page(demo, OPEN_CONFIGURATION + """
        const field = form.elements.max_tokens, before = field.value;
        field.value = "10000000"; field.dispatchEvent(new Event("input", { bubbles: true }));
        await demo.reset();
        $('button[type="submit"]', form).click();
        const saved = await until(async () => (await demo.calls()).find((c) => c.name === "factory_save_project"), "the save call", 5000);
        await until(() => $$(".toast").some((t) => t.textContent.includes("Saved")), "the Saved message", 5000);
        return { before, sent: saved.args[0].max_tokens, ok: saved.ok, shown: $("#f-settings-form").elements.max_tokens.value };
    """, wait_seconds=1, timeout_seconds=40)
    assert "navigated" not in report.split("Navigations")[0], report
    assert returned(report) == {"before": "4000000", "sent": "10000000", "ok": True, "shown": "10000000"}

    # And it is what the app shows the next time it is opened.
    again = browser.check_page(demo, OPEN_CONFIGURATION + "return { shown: form.elements.max_tokens.value };", wait_seconds=1, timeout_seconds=40)
    assert returned(again) == {"shown": "10000000"}


def test_the_review_says_which_checks_were_already_failing_and_shows_their_output(demo):
    """A check that failed before the agent's change isn't "1 failing"; and what it printed is one click away."""
    report = browser.check_page(demo, """
        await until(() => $('#f-project-list [data-project="demo"]'), "the demo project").then((row) => row.click());
        const card = await until(() => $$(".f-card").find((c) => c.innerText.includes("Fix the login redirect")), "the item in review");
        card.click();
        const review = await until(() => $('[data-item-action="review"]'), "the Review button");
        review.click();
        const chip = await until(() => $("#f-review-status [data-checks]"), "the Factory checks chip");
        const label = chip.innerText, cls = chip.className;
        chip.click();
        await until(() => $("#f-checks-body .f-run-check"), "the checks");
        const rows = $$("#f-checks-body .f-run-check").map((c) => [...c.children].map((part) => Math.round(part.getBoundingClientRect().top)));
        const shown = { label, cls, stacked: rows.every((tops) => tops.every((top, k) => k === 0 || top > tops[k - 1])), checks: $$("#f-checks-body .f-run-check").map((c) => c.textContent.replace(/\\s+/g, " ")),
                        open: $$("#f-checks-body details[open]").length, over: !$("#f-review-modal").hidden };
        $("[data-close-checks]").click();
        return { ...shown, closed: $("#f-checks-modal").hidden, reviewStillOpen: !$("#f-review-modal").hidden };
    """, wait_seconds=1, timeout_seconds=40)
    seen = returned(report)
    assert seen["label"] == "Factory checks: 1 already failing before this change" and "warn" in seen["cls"] and "bad" not in seen["cls"]
    compile_, test = seen["checks"]
    assert "compile" in compile_ and "Passed" in compile_
    assert "Already failing before this change · exit 1" in test and "9 failed, 34 passed, 46 errors" in test
    assert "No module named pytest" in test and "Setup commands" in test
    assert seen["open"] == 1 and seen["over"] and seen["closed"] and seen["reviewStillOpen"]
    assert seen["stacked"]      # each check reads top to bottom: its heading, the note, then the output
    assert "Uncaught errors" not in report


@pytest.mark.parametrize("width,height", [(1400, 900), (900, 600), (640, 480)])
def test_dialogs_fit_inside_a_small_window(demo, width, height):
    """The review once ran off the right edge: its column grew to fit the widest line in it instead of the window."""
    report = browser.check_page(demo, """
        await until(() => $('#f-project-list [data-project="demo"]'), "the demo project").then((row) => row.click());
        (await until(() => $$(".f-card").find((c) => c.innerText.includes("Fix the login redirect")), "the item in review")).click();
        (await until(() => $('[data-item-action="review"]'), "the Review button")).click();
        await until(() => $("#f-review-status [data-checks]"), "the review");
        await until(() => $$("#f-review-body .shots img").length >= 10, "the screenshots");
        const box = (el) => { const r = el.getBoundingClientRect(); return { left: Math.round(r.left), right: Math.round(r.right), top: Math.round(r.top), bottom: Math.round(r.bottom) }; };
        const review = box($("#f-review-modal .modal-card"));
        const inside = ["#f-review-github", "#f-review-modal [data-close]", "#f-review-foot .btn", "#f-review-status .rv-chip:nth-child(2)"].map((s) => box($(s)));
        $("#f-review-status [data-checks]").click();
        await until(() => $("#f-checks-body .f-run-check"), "the checks");
        return { window: [innerWidth, innerHeight], review, inside, checks: box($("#f-checks-modal .modal-card")) };
    """, wait_seconds=1, timeout_seconds=40, width=width, height=height)
    seen = returned(report)
    assert seen["window"] == [width, height]
    for card in (seen["review"], seen["checks"]):
        assert card["left"] >= 0 and card["top"] >= 0 and card["right"] <= width and card["bottom"] <= height, seen
    for part in seen["inside"]:     # the buttons and the long "Agent review" chip stay within the dialog
        assert seen["review"]["left"] <= part["left"] and part["right"] <= seen["review"]["right"] and part["bottom"] <= seen["review"]["bottom"], seen


def test_scrolled_details_in_an_items_history_stay_where_they_were_when_the_panel_repaints(demo):
    """The panel is repainted whole when anything in it changes; a long detail box used to jump back to its top."""
    report = browser.check_page(demo, """
        await until(() => $('#f-project-list [data-project="demo"]'), "the demo project").then((row) => row.click());
        (await until(() => $$(".f-card").find((c) => c.innerText.includes("Speed up the search page")), "the failed item")).click();
        const toggles = () => $$("#f-drawer .tl-toggle");
        await until(() => toggles().length >= 2, "two history entries with details");
        const failed = () => toggles().find((t) => t.closest(".tl-more").parentElement.innerText.includes("needs a human"));
        failed().click();
        const box = () => failed().closest(".tl-more").querySelector("pre");
        await until(() => box() && box().scrollHeight > box().clientHeight + 200, "a long detail box");
        const panel = $("#f-drawer .dr-body");
        box().scrollTop = 300; panel.scrollTop = 120;
        const first = box(), before = { box: box().scrollTop, panel: panel.scrollTop };
        toggles().find((t) => t !== failed()).click();          // anything that changes the panel repaints all of it
        await until(() => box() !== first, "the panel to repaint");
        return { before, box: box().scrollTop, panel: $("#f-drawer .dr-body").scrollTop };
    """, wait_seconds=1, timeout_seconds=40, width=1200, height=560)
    assert returned(report) == {"before": {"box": 300, "panel": 120}, "box": 300, "panel": 120}


def test_clicking_a_notification_opens_the_item_it_was_about(demo):
    """The click brings the window forward; the window then asks what was clicked and opens it."""
    report = browser.check_page(demo, """
        await until(() => $('#f-project-list [data-project="demo"]'), "the demo project");
        await sleep(500);
        await pywebview.api.notify("demo #102 needs you", "Fix the login redirect", { project: "demo", item_id: "102" });
        window.dispatchEvent(new Event("focus"));
        await until(() => $("#f-drawer h3")?.innerText.includes("Fix the login redirect"), "the item to open");
        window.dispatchEvent(new Event("focus"));           // coming forward again without a click changes nothing
        await sleep(300);
        return { title: $("#f-drawer h3").innerText, asked: (await demo.calls()).filter((c) => c.name === "notification_clicked").length };
    """, wait_seconds=1, timeout_seconds=40)
    assert returned(report) == {"title": "Fix the login redirect", "asked": 2}


def test_the_demo_chats_have_past_conversations_in_their_history(demo):
    report = browser.check_page(demo, """
        const rows = () => $$("#as-history-view [data-history-open]").map((row) => ({
            title: $(".as-history-title", row).textContent, date: $(".as-history-date", row).textContent, count: $(".as-history-count", row).textContent }));
        await until(() => $('#f-project-list [data-project="demo"]'), "the demo project").then((row) => row.click());
        await until(() => $('[data-ftab="assistant"]'), "the Assistant tab").then((tab) => tab.click());
        await until(() => $("#as-history"), "the History button").then((button) => button.click());
        await until(() => rows().length, "the project's past conversations");
        const project = rows(), listed = (await demo.calls()).filter((c) => c.name === "assistant_history").pop();
        const shot = await pywebview.api.assistant_history_search("demo", "search page slow");

        // A work item's chat has its own.
        await until(() => $('[data-ftab="board"]'), "the Board tab").then((tab) => tab.click());
        await until(() => $('.f-card[data-item="102"]'), "the item in review").then((card) => card.click());
        await until(() => $('[data-drawer-tab="chat"]'), "the item's Chat tab").then((tab) => tab.click());
        await until(() => $("#dr-main #as-history"), "the item's History button").then((button) => button.click());
        await until(() => rows().length, "the item's past conversations");
        return { project, item: rows(), args: listed.args, found: shot.conversations.length,
                 failed: (await demo.calls()).filter((c) => !c.ok).map((c) => c.name + ": " + c.error) };
    """, wait_seconds=1, timeout_seconds=40)
    seen = returned(report)
    assert [row["title"] for row in seen["project"]] == ["Why is the search page slow?", "Explain how this codebase is organised",
                                                         "Walk me through what pull request #5 changed",
                                                         "Suggest three improvements and file the best one as an issue"]   # newest first
    assert [row["count"] for row in seen["project"]] == ["6 messages", "2 messages", "4 messages", "2 messages"]
    assert all(row["date"] for row in seen["project"]) and seen["args"][:2] == ["demo", ""] and seen["found"] == 1
    assert seen["item"] == [{"title": "What did the agent change for the login redirect?", "date": seen["item"][0]["date"], "count": "4 messages"}]
    assert seen["failed"] == [] and "Uncaught errors" not in report


def test_a_search_in_the_demos_history_finds_what_was_said_and_shows_an_excerpt_of_it(demo):
    report = browser.check_page(demo, """
        const rows = () => $$("#as-history-view [data-history-open]").map((row) => ({
            title: $(".as-history-title", row).textContent, date: $(".as-history-date", row).textContent, excerpt: $(".as-history-excerpt", row)?.textContent ?? null }));
        const type = async (box, text) => {   // a key at a time, faster than the box waits before it searches
            for (const key of text) { box.value += key; box.dispatchEvent(new Event("input", { bubbles: true })); await sleep(10); }
        };
        await until(() => $('#f-project-list [data-project="demo"]'), "the demo project").then((row) => row.click());
        await until(() => $('[data-ftab="assistant"]'), "the Assistant tab").then((tab) => tab.click());
        await until(() => $("#as-history"), "the History button").then((button) => button.click());
        await until(() => rows().length === 4, "the project's past conversations");
        const box = $("#as-history-search"), focused = document.activeElement === box;
        await demo.reset();
        await type(box, "index");
        await until(() => rows().length === 2 && rows().every((row) => row.excerpt), "the results for index");
        const project = rows(), searched = (await demo.calls()).filter((c) => c.name === "assistant_history_search").map((c) => c.args);

        // A work item's chat searches its own.
        await until(() => $('[data-ftab="board"]'), "the Board tab").then((tab) => tab.click());
        await until(() => $('.f-card[data-item="102"]'), "the item in review").then((card) => card.click());
        await until(() => $('[data-drawer-tab="chat"]'), "the item's Chat tab").then((tab) => tab.click());
        await until(() => $("#dr-main #as-history"), "the item's History button").then((button) => button.click());
        await until(() => rows().length === 1, "the item's past conversations");
        await demo.reset();
        await type($("#dr-main #as-history-search"), "External");
        await until(() => rows().length === 1 && rows()[0].excerpt, "the result for external");
        const item = rows(), asked = (await demo.calls()).filter((c) => c.name === "assistant_history_search").map((c) => c.args);
        await type($("#dr-main #as-history-search"), " index");
        await until(() => !rows().length, "no result");
        return { focused, project, searched, item, asked, none: $("#dr-main .as-history-empty").textContent,
                 failed: (await demo.calls()).filter((c) => !c.ok).map((c) => c.name + ": " + c.error) };
    """, wait_seconds=1, timeout_seconds=40)
    seen = returned(report)
    assert seen["focused"] and seen["searched"] == [["demo", "index", ""]]
    # The word is in what was said, not in a title: each result shows where.
    assert [row["title"] for row in seen["project"]] == ["Why is the search page slow?", "Explain how this codebase is organised"]
    assert all("index" in row["excerpt"] and "index" not in row["title"].lower() and row["date"] for row in seen["project"]), seen["project"]
    assert seen["asked"] == [["demo", "External", "102"]]
    assert [row["title"] for row in seen["item"]] == ["What did the agent change for the login redirect?"] and "external" in seen["item"][0]["excerpt"]
    assert seen["none"] == "No past conversation matches “External index”."
    assert seen["failed"] == [] and "Uncaught errors" not in report
