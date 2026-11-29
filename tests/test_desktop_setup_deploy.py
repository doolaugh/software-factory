"""The setup wizard's Deploy step, in the real index.html, app.js and setup.js with the Python side
stubbed: the "already deployed here" screen keeps the runtime's status current while AWS is rolling
it out, and a deploy the app wasn't open for the end of is shown when setup is next opened.
Skipped where Playwright has no browser to run."""

import json
import time
from pathlib import Path

import pytest

pytest.importorskip("playwright.sync_api")

UI = Path(__file__).parent.parent / "desktop" / "ui"
ARN = "arn:aws:bedrock-agentcore:us-east-1:123456789012:runtime/cloudagent-x"

# What the page asks the Python side for (window.pywebview.api); anything else answers {}.
# `world` is what a test changes: the runtime's status, and the deploy the app knows of.
BRIDGE = """
const STAGES = [{ key: "account", label: "Checking the account" }, { key: "image", label: "Building and uploading the agent image" },
                { key: "settle", label: "Waiting for the agent runtime to be ready" }];
window.world = { status: "UPDATING", version: "6", readable: true, calls: [], seen: 0,
                 deploy: { started: false, running: false, stages: STAGES, ...DEPLOY } };
const backend = {
  get_settings: async () => ({ arn: ARN, region: "us-east-1", ui: {} }),
  list_sessions: async () => [], recent_repos: async () => [],
  check_connection: async () => ({ account: "123456789012", runtime: { status: "READY" } }),
  factory_overview: async () => ({ connected: true, paused: false, projects: [], working: [], needs: [] }),
  setup_state: async () => ({ profiles: ["work"], profile: "work", has_env_credentials: false, regions: ["us-east-1"], region: "us-east-1",
                              arn: ARN, model_id: "us.anthropic.claude-sonnet-5", alarm_email: "", deploy: world.deploy }),
  setup_use_account: async (profile, region) => {
    world.calls.push([profile, region]);
    const existing = world.readable
      ? { runtime_arn: ARN, runtime_status: world.status, stack_status: "UPDATE_COMPLETE", model_id: "us.anthropic.claude-sonnet-5",
          model_live: true, deployed_at: NOW - 600, runtime_version: world.version }
      : { runtime_arn: null, runtime_status: null, stack_status: null, model_id: null, model_live: false, deployed_at: null, runtime_version: null };
    return { account: "123456789012", arn: "arn:aws:iam::123456789012:user/dev", profile, region, existing, model_id: "us.anthropic.claude-sonnet-5" };
  },
  setup_check_requirements: async () => [],
  setup_models: async () => ({ region: "us-east-1", current: "us.anthropic.claude-sonnet-5", models: [], error: "" }),
  setup_github_accounts: async () => ({ default: "octo", error: "", accounts: [{ login: "octo", default: true, valid: true, kind: "classic", scopes: ["repo"], projects: 0 }] }),
  setup_deploy_status: async () => world.deploy,
  setup_deploy_seen: async () => { world.seen += 1; world.deploy = { ...world.deploy, unseen: false }; },
};
window.pywebview = { api: new Proxy(backend, { get: (target, name) => target[name] || (async () => ({})) }) };
"""


def open_app(browser, deploy=None):
    """The app with setup closed. Its clock is the test's to move, so nothing here waits for real seconds."""
    page = browser.new_page(viewport={"width": 1300, "height": 800})
    page.errors = []
    page.on("pageerror", lambda e: page.errors.append(str(e)))
    page.clock.install()
    page.add_init_script(f"const NOW = {time.time()}, ARN = {json.dumps(ARN)}, DEPLOY = {json.dumps(deploy or {})};{BRIDGE}")
    page.goto((UI / "index.html").as_uri())
    page.wait_for_function("window.Setup && window.CA")
    return page


def to_the_deploy_step(page):
    """Open setup and walk it to the Deploy step of an account that already has a deployment."""
    page.evaluate("window.Setup.open()")
    page.click('[data-su="check-account"]')
    for step in ("requirements", "github", "deploy"):
        page.click(f'.setup-foot [data-go="{step}"]:not([disabled])')
    page.wait_for_selector("#su-last-deploy")


def asked(page):
    return page.evaluate("world.calls.length")


def later(page, seconds=5):
    """Move the page's clock on, and let what that set off finish."""
    page.clock.run_for(seconds * 1000)
    page.wait_for_timeout(50)


def test_the_already_deployed_screen_keeps_up_with_a_rollout_until_it_settles(browser):
    page = open_app(browser)
    to_the_deploy_step(page)
    line = page.locator("#su-last-deploy")
    assert page.locator("#setup-body h1").inner_text() == "AWS Software Factory is already deployed here"
    assert "runtime version 6 · AWS is still rolling it out" in line.inner_text() and asked(page) == 1
    page.fill("#su-email", "ops@example")                           # half typed while it waits

    later(page)
    assert asked(page) == 2 and "AWS is still rolling it out" in line.inner_text()      # read again; nothing new yet
    assert page.evaluate("world.calls[1]") == ["work", "us-east-1"]
    page.evaluate("world.readable = false")                         # a read that fails says nothing about the runtime
    later(page)
    assert asked(page) == 3 and "AWS is still rolling it out" in line.inner_text()

    page.evaluate("Object.assign(world, { readable: true, status: 'READY', version: '7' })")
    later(page)
    assert asked(page) == 4 and line.inner_text().endswith("runtime version 7 · ready")
    assert page.input_value("#su-email") == "ops@example"           # only that line was drawn again
    later(page, 30)
    assert asked(page) == 4                                         # settled: nothing more to ask
    assert page.errors == []
    page.close()


def test_a_failed_rollout_is_said_and_the_reading_stops(browser):
    page = open_app(browser)
    to_the_deploy_step(page)
    page.evaluate("world.status = 'UPDATE_FAILED'")
    later(page)
    assert "its last rollout failed (UPDATE_FAILED)" in page.locator("#su-last-deploy").inner_text()
    later(page, 30)
    assert asked(page) == 2 and page.errors == []
    page.close()


@pytest.mark.parametrize("leave", ["another step", "close setup"])
def test_the_status_is_not_read_once_the_wizard_has_left_that_screen(browser, leave):
    page = open_app(browser)
    to_the_deploy_step(page)
    later(page)
    assert asked(page) == 2
    page.click('.setup-foot [data-go="github"]' if leave == "another step" else "#setup-close")
    later(page, 30)
    assert asked(page) == 2
    if leave == "another step":                                     # and back on it, it is read again
        page.click('.setup-foot [data-go="deploy"]')
        later(page)
        assert asked(page) == 3
    assert page.errors == []
    page.close()


def test_a_deploy_that_finished_while_the_app_was_closed_is_shown_once_when_setup_opens(browser):
    page = open_app(browser, {"started": True, "running": False, "ok": True, "error": None, "stage": "ready", "elapsed": 412,
                              "lines": ["==> Factory ready"], "total_lines": 1, "runtime_arn": ARN, "unseen": True,
                              "account": "123456789012", "region": "us-east-1"})
    page.wait_for_selector(".toast.success")
    assert "finished while the app was closed" in page.locator(".toast.success").inner_text()
    page.evaluate("window.Setup.open()")
    page.wait_for_selector(".su-done")
    assert "running in account 123456789012 (us-east-1)" in page.locator(".su-done .setup-lede").inner_text()
    assert page.evaluate("world.seen") == 1

    page.click("#setup-close")
    page.evaluate("window.Setup.open()")                            # the closing screen has been seen: the account as it is now
    page.wait_for_selector("#su-last-deploy")
    assert page.locator(".su-done").count() == 0 and page.evaluate("world.seen") == 1
    assert page.errors == []
    page.close()


def test_a_deploy_that_failed_while_the_app_was_closed_is_shown_with_its_log(browser):
    page = open_app(browser, {"started": True, "running": False, "ok": False, "stage": "image", "elapsed": 95, "total_lines": 2,
                              "error": "The deploy was interrupted while building and uploading the agent image.",
                              "lines": ["==> Building and pushing ARM64 image", "#12 pushing layers"], "runtime_arn": None,
                              "unseen": True, "account": "123456789012", "region": "us-east-1"})
    page.evaluate("window.Setup.open()")
    page.wait_for_selector("#su-log")
    assert page.locator("#setup-body h1").inner_text() == "The deploy didn't finish"
    assert "interrupted while building" in page.locator(".dr-note.bad").inner_text()
    assert page.locator("#su-log").inner_text().splitlines() == ["==> Building and pushing ARM64 image", "#12 pushing layers"]
    assert page.locator(".su-stage.bad").inner_text() == "Building and uploading the agent image"
    assert page.locator('[data-su="deploy"]').inner_text() == "Deploy again"
    assert page.evaluate("world.seen") == 1 and page.errors == []
    page.close()


def test_a_deploy_still_running_when_the_app_opens_is_followed_to_its_end(browser):
    running = {"started": True, "running": True, "ok": None, "error": None, "stage": "image", "elapsed": 60, "total_lines": 1,
               "lines": ["==> Building and pushing ARM64 image"], "runtime_arn": None, "unseen": False,
               "account": "123456789012", "region": "us-east-1"}
    page = open_app(browser, running)
    page.evaluate("window.Setup.open()")                            # straight to the progress screen, at its stage
    page.wait_for_selector(".su-stage.now")
    assert page.locator("#setup-body h1").inner_text() == "Deploying to your account…"
    assert page.locator(".su-stage.now").inner_text() == "Building and uploading the agent image"
    page.click("#setup-close")

    page.evaluate("world.deploy = { ...world.deploy, running: false, ok: true, stage: 'ready', lines: [], unseen: true }")
    later(page, 2)                                                  # it ends with setup closed: said now, shown when setup opens
    page.wait_for_selector(".toast.success")
    assert page.evaluate("world.seen") == 0
    page.evaluate("window.Setup.open()")
    page.wait_for_selector(".su-done")
    assert page.evaluate("world.seen") == 1 and page.errors == []
    page.close()
