"""The setup wizard's backend: account selection, token storage, and the deploy runner."""

import json
import os
import time

import boto3
import pytest
from moto import mock_aws

from desktop import setup_api
from desktop.setup_api import SetupApi
from factory import http


class Api(SetupApi):
    """SetupApi with the two things it borrows from the window's Api."""

    def _config(self):
        try:
            config = json.loads(setup_api.CONFIG_FILE.read_text())
        except FileNotFoundError:
            config = {}
        config.setdefault("region", "us-west-2")
        config.setdefault("arn", "")
        return config

    def _factory_config(self):
        return "us-west-2", "cloudagent-factory"


@pytest.fixture
def api(tmp_path, monkeypatch):
    monkeypatch.setattr(setup_api, "CONFIG_FILE", tmp_path / "config.json")
    monkeypatch.setattr(SetupApi, "_setup_run", None)
    from factory import config as factory_config
    monkeypatch.setattr(factory_config, "REGION", factory_config.REGION)   # choosing an account changes it
    # moto has no AgentCore, and its CloudFormation needs extra packages; nothing is deployed in these tests.
    monkeypatch.setattr(SetupApi, "_setup_existing", lambda self, region: {"runtime_arn": None, "runtime_status": None, "stack_status": None})
    saved = {k: os.environ.get(k) for k in ("AWS_PROFILE", "AWS_REGION", "AWS_DEFAULT_REGION")}
    with mock_aws():
        yield Api()
    for key, value in saved.items():
        os.environ.pop(key, None) if value is None else os.environ.__setitem__(key, value)
    boto3.setup_default_session()


def test_model_follows_the_region():
    assert setup_api.model_for_region("us-east-2").startswith("us.")
    assert setup_api.model_for_region("eu-west-1").startswith("eu.")
    assert setup_api.model_for_region("ap-northeast-1").startswith("apac.")


def test_choosing_an_account_saves_it_and_forgets_another_accounts_runtime(api):
    api._save_config(arn="arn:aws:bedrock-agentcore:us-west-2:999999999999:runtime/cloudagent-x")
    with pytest.raises(ValueError):
        api.setup_use_account("", "nowhere")
    result = api.setup_use_account("", "us-east-2")
    assert result["account"] == "123456789012" and result["existing"]["stack_status"] is None
    config = api._config()
    assert (config["region"], config["profile"], config["arn"]) == ("us-east-2", "", "")
    assert os.environ["AWS_REGION"] == "us-east-2" and api.setup_state()["model_id"].startswith("us.")

    api.setup_adopt("arn:aws:bedrock-agentcore:us-east-2:123456789012:runtime/cloudagent-y")
    api.setup_use_account("", "us-east-2")                         # same account and region: kept
    assert api._config()["arn"].endswith("cloudagent-y")
    with pytest.raises(ValueError):
        api.setup_adopt("arn:aws:s3:::bucket")


def test_token_is_checked_with_github_then_stored(api, monkeypatch):
    api.setup_use_account("", "us-west-2")
    assert api.setup_token_status() == {"stored": False}

    accounts = {"ghp_" + "a" * 36: {"login": "octo", "kind": "classic", "scopes": ["repo"]},
                "ghp_" + "b" * 36: {"login": "octo", "kind": "classic", "scopes": ["gist"]}}

    def account(token):
        if token not in accounts:
            raise http.HttpError(401, "Bad credentials", "https://api.github.com/user")
        return accounts[token]
    monkeypatch.setattr(SetupApi, "_github_account", staticmethod(account))

    with pytest.raises(ValueError, match="doesn't look like"):
        api.setup_save_token("not a token")
    with pytest.raises(ValueError, match="rejected"):
        api.setup_save_token("ghp_" + "z" * 36)
    with pytest.raises(ValueError, match="'repo' scope"):
        api.setup_save_token("ghp_" + "b" * 36)
    saved = api.setup_save_token("  ghp_" + "a" * 36 + "\n")
    assert saved["login"] == "octo" and "token" not in saved
    client = boto3.client("secretsmanager", region_name="us-west-2")
    assert client.get_secret_value(SecretId="cloudagent/github-token")["SecretString"] == "ghp_" + "a" * 36
    assert api.setup_token_status()["login"] == "octo"

    accounts["github_pat_" + "c" * 40] = {"login": "octo", "kind": "fine-grained", "scopes": []}
    api.setup_save_token("github_pat_" + "c" * 40)                 # replaces the existing secret
    assert client.get_secret_value(SecretId="cloudagent/github-token")["SecretString"].startswith("github_pat_")


def _lagging(client, paginator):
    client.get_paginator = lambda name: paginator()
    return client


def test_setup_keeps_several_github_accounts_and_one_default(api, monkeypatch):
    api.setup_use_account("", "us-west-2")
    monkeypatch.setattr(SetupApi, "_account_cache", {})
    monkeypatch.setattr(SetupApi, "_just_added", {})
    accounts = {"ghp_" + "a" * 36: {"login": "octo", "kind": "classic", "scopes": ["repo"]},
                "ghp_" + "b" * 36: {"login": "octo-work", "kind": "classic", "scopes": ["repo", "workflow"]}}

    def account(token):
        if token not in accounts:
            raise http.HttpError(401, "Bad credentials", "https://api.github.com/user")
        return accounts[token]
    monkeypatch.setattr(SetupApi, "_github_account", staticmethod(account))
    client = boto3.client("secretsmanager", region_name="us-west-2")
    stored = lambda name: client.get_secret_value(SecretId=name)["SecretString"]  # noqa: E731

    assert api.setup_github_accounts() == {"default": "", "error": "", "accounts": []}
    first = api.setup_add_github_account("ghp_" + "a" * 36)       # the first account is the default
    assert first["added"]["default"] is True and first["default"] == "octo"
    # Secrets Manager's listing can lag behind a new secret; the account is listed straight away regardless.
    stale = type("Stale", (), {"paginate": lambda self, **kw: [{"SecretList": [{"Name": "cloudagent/github-token/octo"}]}]})
    monkeypatch.setattr(SetupApi, "_secrets_client", staticmethod(lambda region: _lagging(boto3.client("secretsmanager", region_name=region), stale)))
    second = api.setup_add_github_account("ghp_" + "b" * 36)
    monkeypatch.setattr(SetupApi, "_secrets_client", staticmethod(lambda region: boto3.client("secretsmanager", region_name=region)))
    assert second["added"]["default"] is False
    assert [(a["login"], a["default"], a["kind"], a["scopes"], a["valid"]) for a in second["accounts"]] == [
        ("octo", True, "classic", ["repo"], True), ("octo-work", False, "classic", ["repo", "workflow"], True)]
    assert "ghp_" not in json.dumps(second)                        # tokens never come back
    assert stored("cloudagent/github-token") == stored("cloudagent/github-token/octo") == "ghp_" + "a" * 36

    changed = api.setup_default_github_account("octo-work")
    assert changed["default"] == "octo-work" and stored("cloudagent/github-token") == "ghp_" + "b" * 36
    assert api.setup_token_status()["login"] == "octo-work"
    with pytest.raises(ValueError, match="is the default"):
        api.setup_remove_github_account("octo-work")
    assert [a["login"] for a in api.setup_remove_github_account("octo")["accounts"]] == ["octo-work"]

    # A token GitHub no longer accepts is listed as such, and the next one added takes over as default.
    del accounts["ghp_" + "b" * 36]
    SetupApi._account_cache.clear()
    broken = api.setup_github_accounts()["accounts"][0]
    assert broken["login"] == "octo-work" and broken["valid"] is False and "rejected" in broken["error"]
    client.delete_secret(SecretId="cloudagent/github-token/octo-work", ForceDeleteWithoutRecovery=True)
    assert api.setup_add_github_account("ghp_" + "a" * 36)["default"] == "octo"


def _wait(api):
    for _ in range(100):
        status = api.setup_deploy_status()
        if not status["running"]:
            return status
        time.sleep(0.05)
    raise AssertionError("the deploy never finished")


def test_deploy_follows_the_script_and_saves_the_runtime(api, tmp_path, monkeypatch):
    api.setup_use_account("", "us-east-2")
    script = tmp_path / "deploy" / "deploy.sh"
    script.parent.mkdir()
    script.write_text('echo "==> Account: 1   Region: $AWS_REGION"\necho "==> Building and pushing ARM64 image"\n'
                      'echo "model=$BEDROCK_MODEL_ID dotenv=$CLOUDAGENT_SKIP_DOTENV email=$FACTORY_ALARM_EMAIL"\n'
                      'echo "==> Creating/updating AgentCore Runtime"\n'
                      'echo "agentRuntimeArn: arn:aws:bedrock-agentcore:us-east-2:123456789012:runtime/cloudagent-new"\n'
                      'echo "==> Factory ready"\n')
    monkeypatch.setenv("CLOUDAGENT_DEPLOY_SCRIPT", str(script))
    with pytest.raises(ValueError):
        api.setup_deploy({"alarm_email": "nope"})
    api.setup_deploy({"alarm_email": "ops@example.com"})
    status = _wait(api)
    assert status["ok"] and status["stage"] == "ready" and status["runtime_arn"].endswith("cloudagent-new")
    assert "==> Account: 1   Region: us-east-2" in status["lines"]
    assert "model=us.anthropic.claude-sonnet-5 dotenv=1 email=ops@example.com" in status["lines"]
    assert api._config()["arn"].endswith("cloudagent-new")
    assert api.setup_deploy_status(since=status["total_lines"])["lines"] == []


def test_a_failed_deploy_says_where_and_why(api, tmp_path, monkeypatch):
    api.setup_use_account("", "us-west-2")
    script = tmp_path / "deploy" / "deploy.sh"
    script.parent.mkdir()
    script.write_text('echo "==> Ensuring IAM execution role"\necho "An error occurred (AccessDenied) when calling CreateRole" >&2\nexit 254\n')
    monkeypatch.setenv("CLOUDAGENT_DEPLOY_SCRIPT", str(script))
    api.setup_deploy({})
    status = _wait(api)
    assert status["ok"] is False and "IAM role" in status["error"] and "AccessDenied" in status["error"]
    assert api._config()["arn"] == ""


def test_the_model_picker_lists_claude_from_4_5_on_with_the_right_profile():
    foundation = [
        {"modelId": "anthropic.claude-sonnet-4-5-20250929-v1:0", "modelName": "Claude Sonnet 4.5", "modelLifecycle": {"status": "LEGACY"}},
        {"modelId": "anthropic.claude-opus-4-1-20250805-v1:0", "modelName": "Claude Opus 4.1"},          # too old
        {"modelId": "anthropic.claude-opus-4-6-v1", "modelName": "Claude Opus 4.6"},
        {"modelId": "anthropic.claude-sonnet-5", "modelName": "Claude Sonnet 5"},
        {"modelId": "anthropic.claude-sonnet-5-5", "modelName": "Claude Sonnet 5.5"},
        {"modelId": "anthropic.claude-fable-5-2", "modelName": "Claude Fable 5.2"},
        {"modelId": "anthropic.claude-mythos-5-2", "modelName": "Claude Mythos 5.2", "inferenceTypesSupported": ["ON_DEMAND"]},
        {"modelId": "anthropic.claude-haiku-5-5", "modelName": "Claude Haiku 5.5"},                       # no profile, no on-demand
        {"modelId": "anthropic.claude-3-5-haiku-plus-20241202-v1:0", "modelName": "Claude 3.5 Haiku Plus"},
    ]
    profiles = [{"inferenceProfileId": f"{scope}.{m}"} for m in (
        "anthropic.claude-sonnet-4-5-20250929-v1:0", "anthropic.claude-opus-4-1-20250805-v1:0", "anthropic.claude-opus-4-6-v1",
        "anthropic.claude-sonnet-5", "anthropic.claude-sonnet-5-5", "anthropic.claude-fable-5-2") for scope in ("us", "global")]
    profiles.append({"inferenceProfileId": "global.anthropic.claude-haiku-5-5"})
    got = setup_api.claude_models(foundation, profiles, "us-east-1")
    assert [(m["id"], m["version"]) for m in got] == [
        ("us.anthropic.claude-fable-5-2", "5.2"),
        ("anthropic.claude-mythos-5-2", "5.2"),
        ("us.anthropic.claude-opus-4-6-v1", "4.6"),
        ("us.anthropic.claude-sonnet-5-5", "5.5"),
        ("us.anthropic.claude-sonnet-5", "5"),
        ("us.anthropic.claude-sonnet-4-5-20250929-v1:0", "4.5"),
        ("global.anthropic.claude-haiku-5-5", "5.5"),
    ]
    assert got[5]["legacy"] and got[6]["scope"] == "global"
    # Outside the US the geography's profile wins, and the global one fills in where there is none.
    eu = setup_api.claude_models(foundation, profiles, "eu-west-1")
    assert eu[0]["id"] == "global.anthropic.claude-fable-5-2"


def test_running_setup_again_starts_from_the_deployed_model(api, monkeypatch):
    monkeypatch.setattr(setup_api.SetupApi, "_setup_existing",
                        lambda self, region: {"runtime_arn": "arn:aws:bedrock-agentcore:us-east-2:1:runtime/x", "runtime_status": None, "stack_status": None, "model_id": "us.anthropic.claude-opus-5-5"})
    assert api.setup_use_account("", "us-east-2")["model_id"] == "us.anthropic.claude-opus-5-5"
    api.setup_adopt("arn:aws:bedrock-agentcore:us-east-2:1:runtime/x")
    assert api._config()["model_id"] == "us.anthropic.claude-opus-5-5"


def test_a_deploy_waits_for_the_runtime_and_a_failed_rollout_fails_it(api, tmp_path, monkeypatch):
    """The runtime is only updated when AgentCore has rolled it out, so that is the deploy's last stage."""
    api.setup_use_account("", "us-east-2")
    script = tmp_path / "deploy" / "deploy.sh"
    script.parent.mkdir()
    head = ('echo "==> Creating/updating AgentCore Runtime"\n'
            'echo "agentRuntimeArn: arn:aws:bedrock-agentcore:us-east-2:123456789012:runtime/cloudagent-new"\n'
            'echo "==> Waiting for the agent runtime to be ready"\necho "runtime status: UPDATING"\n')
    monkeypatch.setenv("CLOUDAGENT_DEPLOY_SCRIPT", str(script))
    assert [key for key, _, _ in setup_api.STAGES][-2:] == ["settle", "ready"]

    script.write_text(head + 'echo "error: the agent runtime is UPDATE_FAILED: the image could not be pulled"\nexit 1\n')
    api.setup_deploy({})
    status = _wait(api)
    assert status["ok"] is False and status["stage"] == "settle"
    assert "UPDATE_FAILED: the image could not be pulled" in status["error"]
    assert api._config()["arn"] == ""                                  # a rollout that failed isn't a deployment to use

    script.write_text(head + 'echo "runtime status: READY"\necho "==> Factory ready"\n')
    api.setup_deploy({})
    status = _wait(api)
    assert status["ok"] and status["stage"] == "ready" and api._config()["arn"].endswith("cloudagent-new")


def test_waiting_for_the_runtime_ends_on_ready_failure_or_timeout(capsys):
    import importlib.util
    spec = importlib.util.spec_from_file_location("wait_runtime", setup_api.PROJECT_ROOT / "deploy" / "wait_runtime.py")
    wait_runtime = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(wait_runtime)

    class Client:
        def __init__(self, *answers):
            self.answers, self.asked = list(answers), []

        def get_agent_runtime(self, agentRuntimeId):
            self.asked.append(agentRuntimeId)
            return self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]

    now = [0.0]
    tick = lambda seconds: now.__setitem__(0, now[0] + seconds)  # noqa: E731
    run = lambda client, timeout=900: wait_runtime.wait(client, "cloudagent-abc", timeout, sleep=tick, clock=lambda: now[0])  # noqa: E731

    client = Client({"status": "UPDATING"}, {"status": "UPDATING"}, {"status": "READY", "agentRuntimeVersion": "7"})
    assert run(client) == (True, "runtime ready: version 7") and client.asked == ["cloudagent-abc"] * 3
    assert capsys.readouterr().out.splitlines() == ["runtime status: UPDATING", "runtime status: READY"]   # each status once

    ok, message = run(Client({"status": "UPDATING"}, {"status": "UPDATE_FAILED", "failureReason": "the image could not be pulled"}))
    assert not ok and "UPDATE_FAILED: the image could not be pulled" in message
    ok, message = run(Client({"status": "UPDATING"}), timeout=20)
    assert not ok and "still UPDATING after 20 seconds" in message


# ---- a deploy outlives the app ----------------------------------------------------------------

ARN_LINE = 'echo "agentRuntimeArn: arn:aws:bedrock-agentcore:us-east-2:123456789012:runtime/cloudagent-new"\n'


def _script(tmp_path, monkeypatch, body):
    script = tmp_path / "deploy" / "deploy.sh"
    script.parent.mkdir(exist_ok=True)
    script.write_text(body)
    monkeypatch.setenv("CLOUDAGENT_DEPLOY_SCRIPT", str(script))


def _held(tmp_path, then=""):
    """A deploy that gets as far as building the image and waits there for tmp_path/go (20 seconds at most)."""
    return ('echo "==> Account: 1   Region: $AWS_REGION"\necho "==> Building and pushing ARM64 image"\n'
            f'for i in $(seq 200); do [ -e "{tmp_path}/go" ] && break; sleep 0.1; done\n' + then)


def _until(what, message):
    for _ in range(200):
        if what():
            return
        time.sleep(0.05)
    raise AssertionError(message)


def _reopened(monkeypatch):
    """The app after quitting and opening again: nothing in memory, the same state directory."""
    monkeypatch.setattr(SetupApi, "_setup_run", None)
    return Api()


def _state(tmp_path):
    return json.loads((tmp_path / "deploy.json").read_text())


def test_a_deploy_still_running_is_picked_up_by_the_next_app_session(api, tmp_path, monkeypatch):
    api.setup_use_account("", "us-east-2")
    _script(tmp_path, monkeypatch, _held(tmp_path, 'echo "==> Creating/updating AgentCore Runtime"\n' + ARN_LINE + 'echo "==> Factory ready"\n'))
    api.setup_deploy({})
    _until(lambda: api.setup_deploy_status()["stage"] == "image", "the deploy never got to the image")
    state = _state(tmp_path)
    assert state["pid"] == SetupApi._setup_run["proc"].pid and state["region"] == "us-east-2" and state["account"] == "123456789012"
    assert state["log"] == str(tmp_path / "deploy.log") and abs(state["started"] - time.time()) < 60

    again = _reopened(monkeypatch)
    status = again.setup_state()["deploy"]
    assert status["started"] and status["running"] and status["stage"] == "image" and not status["unseen"]
    assert status["lines"] == ["==> Account: 1   Region: us-east-2", "==> Building and pushing ARM64 image"]
    assert (status["account"], status["region"]) == ("123456789012", "us-east-2")
    with pytest.raises(RuntimeError, match="already running"):
        again.setup_deploy({})
    with pytest.raises(RuntimeError, match="already running"):          # nor from a session that hasn't looked yet
        _reopened(monkeypatch).setup_deploy({})

    again = _reopened(monkeypatch)
    (tmp_path / "go").touch()
    status = _wait(again)
    assert status["ok"] and status["stage"] == "ready" and status["unseen"] and status["total_lines"] == 5
    assert again._config()["arn"].endswith("cloudagent-new")


def test_a_deploy_that_ended_while_the_app_was_closed_is_reported_once(api, tmp_path, monkeypatch):
    api.setup_use_account("", "us-east-2")
    _script(tmp_path, monkeypatch, 'echo "==> Creating/updating AgentCore Runtime"\n' + ARN_LINE + 'echo "==> Factory ready"\n')
    api.setup_deploy({})
    monkeypatch.setattr(SetupApi, "_setup_run", None)                    # the app quits before the deploy ends
    _until((tmp_path / "deploy.exit").exists, "the deploy never ended")
    assert api._config()["arn"] == ""                                    # nobody was there to save it

    again = _reopened(monkeypatch)
    status = again.setup_deploy_status()                                 # already settled: nothing to wait for
    assert status["started"] and not status["running"] and status["ok"] and status["unseen"]
    assert status["stage"] == "ready" and status["runtime_arn"].endswith("cloudagent-new") and "==> Factory ready" in status["lines"]
    assert again._config()["arn"].endswith("cloudagent-new")

    # Until setup has shown it, every session reports it; what a success saves is saved only the first time.
    again._save_config(arn="")
    later = _reopened(monkeypatch)
    assert later.setup_state()["deploy"]["unseen"] and later._config()["arn"] == ""
    later.setup_deploy_seen()
    assert later.setup_deploy_status()["unseen"] is False
    assert _reopened(monkeypatch).setup_deploy_status()["started"] is False


def test_a_deploy_that_failed_while_the_app_was_closed_says_where_and_why(api, tmp_path, monkeypatch):
    api.setup_use_account("", "us-west-2")
    _script(tmp_path, monkeypatch, 'echo "==> Ensuring IAM execution role"\necho "An error occurred (AccessDenied) when calling CreateRole" >&2\nexit 254\n')
    api.setup_deploy({})
    monkeypatch.setattr(SetupApi, "_setup_run", None)
    _until((tmp_path / "deploy.exit").exists, "the deploy never ended")
    assert (tmp_path / "deploy.exit").read_text().strip() == "254"

    status = _reopened(monkeypatch).setup_deploy_status()
    assert status["ok"] is False and not status["running"] and status["unseen"] and status["stage"] == "role"
    assert "IAM role" in status["error"] and "AccessDenied" in status["error"]
    assert status["lines"] == ["==> Ensuring IAM execution role", "An error occurred (AccessDenied) when calling CreateRole"]
    assert api._config()["arn"] == ""


def test_cancel_stops_a_deploy_from_an_earlier_session(api, tmp_path, monkeypatch):
    api.setup_use_account("", "us-west-2")
    _script(tmp_path, monkeypatch, _held(tmp_path, 'echo "==> Factory ready"\n'))
    api.setup_deploy({})
    _until(lambda: api.setup_deploy_status()["stage"] == "image", "the deploy never got to the image")
    pid = _state(tmp_path)["pid"]

    again = _reopened(monkeypatch)
    again.setup_cancel_deploy()
    status = _wait(again)
    assert status["ok"] is False and "cancelled" in status["error"] and status["stage"] == "image"
    assert not setup_api._is_deploy(pid, _state(tmp_path)["name"])      # the script is gone
    assert "==> Factory ready" not in status["lines"]
    # The session after that one is told the same, not that the deploy failed on its own.
    assert "cancelled" in _reopened(monkeypatch).setup_deploy_status()["error"]


def test_a_process_that_is_not_the_deploy_is_never_signalled(api, tmp_path, monkeypatch):
    import subprocess
    api.setup_use_account("", "us-west-2")
    signalled = []
    monkeypatch.setattr(setup_api.os, "killpg", lambda *args: signalled.append(args))

    # The id on record now belongs to something else: the deploy is over, and that process is left alone.
    other = subprocess.Popen(["sleep", "30"])
    try:
        (tmp_path / "deploy.log").write_text("==> Building and pushing ARM64 image\n")
        (tmp_path / "deploy.json").write_text(json.dumps({"pid": other.pid, "name": "cloudagent-deploy-0123", "started": time.time() - 60,
                                                          "region": "us-west-2", "account": "123456789012", "log": str(tmp_path / "deploy.log")}))
        assert not setup_api._is_deploy(other.pid, "cloudagent-deploy-0123") and not setup_api._is_deploy(other.pid, "")
        again = _reopened(monkeypatch)
        status = again.setup_deploy_status()
        assert status["started"] and not status["running"] and status["ok"] is False
        again.setup_cancel_deploy()
        assert signalled == [] and other.poll() is None
    finally:
        other.kill()
        other.wait()

    # And when the deploy's own process goes away between two looks, its id isn't signalled either.
    _script(tmp_path, monkeypatch, _held(tmp_path))
    again.setup_deploy({})
    again = _reopened(monkeypatch)
    assert again.setup_deploy_status()["running"]
    monkeypatch.setattr(setup_api, "_is_deploy", lambda pid, name: False)
    again.setup_cancel_deploy()
    assert signalled == []
    (tmp_path / "go").touch()
    _until((tmp_path / "deploy.exit").exists, "the deploy never ended")


def test_a_deploy_that_ended_without_an_exit_code_was_interrupted_and_can_be_started_again(api, tmp_path, monkeypatch):
    import signal
    api.setup_use_account("", "us-east-2")
    _script(tmp_path, monkeypatch, _held(tmp_path))
    api.setup_deploy({})
    _until(lambda: api.setup_deploy_status()["stage"] == "image", "the deploy never got to the image")
    proc = SetupApi._setup_run["proc"]
    monkeypatch.setattr(SetupApi, "_setup_run", None)
    os.killpg(proc.pid, signal.SIGKILL)                                  # as a restart does: no chance to record anything
    proc.wait()
    assert not (tmp_path / "deploy.exit").exists()

    again = _reopened(monkeypatch)
    status = again.setup_deploy_status()
    assert status["ok"] is False and not status["running"] and status["unseen"] and status["stage"] == "image"
    assert "interrupted while building and uploading the agent image" in status["error"]
    assert status["lines"][-1] == "==> Building and pushing ARM64 image"

    _script(tmp_path, monkeypatch, 'echo "==> Creating/updating AgentCore Runtime"\n' + ARN_LINE + 'echo "==> Factory ready"\n')
    again.setup_deploy({})
    status = _wait(again)
    assert status["ok"] and status["lines"][0] == "==> Creating/updating AgentCore Runtime"   # a new log, not the old one's tail
    assert again._config()["arn"].endswith("cloudagent-new")


def test_the_log_is_followed_line_by_line_and_capped(api, tmp_path, monkeypatch):
    api.setup_use_account("", "us-west-2")
    monkeypatch.setattr(setup_api, "MAX_LOG_LINES", 50)
    _script(tmp_path, monkeypatch, 'echo "==> Account: 1"\nfor i in $(seq 120); do echo "line $i"; done\n'
                                   'printf "step 1\\rstep 2\\r\\nno newline at the end"\nexit 3\n')
    api.setup_deploy({})
    status = _wait(api)
    assert status["total_lines"] == 124 and len(status["lines"]) == 50
    assert status["lines"][-4:] == ["line 120", "step 1", "step 2", "no newline at the end"]
    assert api.setup_deploy_status(since=122)["lines"] == ["step 2", "no newline at the end"]
    assert status["stage"] == "account" and "no newline at the end" in status["error"]
