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
    assert {m["provider"] for m in got + eu} == {"anthropic"}


def gpt(model_id, name="", inputs=("TEXT", "IMAGE"), **more):
    """A foundation model summary as Bedrock lists one of OpenAI's."""
    return {"modelId": model_id, "providerName": "OpenAI", "inputModalities": list(inputs), **({"modelName": name} if name else {}), **more}


CLAUDE = [
    {"modelId": "anthropic.claude-sonnet-4-5-20250929-v1:0", "modelName": "Claude Sonnet 4.5", "modelLifecycle": {"status": "LEGACY"}},
    {"modelId": "anthropic.claude-sonnet-5", "modelName": "Claude Sonnet 5"},                 # no inputModalities: not asked of Claude
    {"modelId": "anthropic.claude-fable-5-2", "modelName": "Claude Fable 5.2", "inputModalities": ["TEXT"]},
]
OPENAI = [
    gpt("openai.gpt-5.4", "GPT 5.4", modelLifecycle={"status": "LEGACY"}),                    # Bedrock writes some with a space
    gpt("openai.gpt-6.2", "GPT-6.2"),                                                         # only a global profile
    gpt("openai.gpt-6.2-sol"),                                                                # no name: built from the id
    gpt("openai.gpt-6.2-mini-v1:0"),
    gpt("openai.gpt-7.3-nova", "GPT-7.3 Nova"),
    gpt("openai.gpt-7", "GPT-7", inferenceTypesSupported=["ON_DEMAND"]),                      # no profile, called by its own id
    gpt("openai.gpt-6.1", "GPT-6.1"),                                                         # no profile, no on-demand
    gpt("openai.gpt-6.3", "GPT-6.3"),                                                         # its only profile is not active
    gpt("openai.gpt-6.2-text", "GPT-6.2 Text", inputs=("TEXT",)),                             # takes no images
    {"modelId": "openai.gpt-6.4", "modelName": "GPT-6.4"},                                    # says nothing of what it takes
    gpt("openai.gpt-oss-120b-1:0", "gpt-oss-120b"),
    gpt("openai.gpt-oss-safeguard-20b", "GPT OSS Safeguard 20B"),
    gpt("openai.gpt-oss-safeguard-7.1-max", "GPT OSS Safeguard 7.1 Max"),                     # a later one, with a version number
    gpt("openai.sora-3", "Sora 3"),
]
PROFILES = [{"inferenceProfileId": f"{scope}.{m}", "status": "ACTIVE"} for scope in ("us", "global") for m in (
    "anthropic.claude-sonnet-4-5-20250929-v1:0", "anthropic.claude-sonnet-5", "anthropic.claude-fable-5-2",
    "openai.gpt-5.4", "openai.gpt-6.2-sol", "openai.gpt-6.2-mini-v1:0", "openai.gpt-7.3-nova", "openai.gpt-6.2-text", "openai.gpt-6.4",
    "openai.gpt-oss-120b-1:0", "openai.gpt-oss-safeguard-20b", "openai.gpt-oss-safeguard-7.1-max", "openai.sora-3")] + [
    {"inferenceProfileId": "global.openai.gpt-6.2", "status": "ACTIVE"},
    {"inferenceProfileId": "us.openai.gpt-6.3", "status": "DEPRECATED"}]


def test_the_model_picker_lists_gpt_models_after_the_claude_ones():
    got = setup_api.bedrock_models(OPENAI + CLAUDE, PROFILES, "us-east-1")
    claude = setup_api.claude_models(CLAUDE, PROFILES, "us-east-1")
    # The Claude part is what it was without OpenAI's models, whatever a Claude summary says of its input.
    assert got[:3] == claude and [m["id"] for m in claude] == [
        "us.anthropic.claude-fable-5-2", "us.anthropic.claude-sonnet-5", "us.anthropic.claude-sonnet-4-5-20250929-v1:0"]
    assert [m["provider"] for m in got] == ["anthropic"] * 3 + ["openai"] * 6
    # Then GPT, newest version first and by variant within a version. The geography's profile is preferred, then
    # the global one, then the model's own id where it can be called on demand.
    assert [(m["id"], m["name"], m["version"], m["scope"]) for m in got[3:]] == [
        ("us.openai.gpt-7.3-nova", "GPT-7.3 Nova", "7.3", "us"),
        ("openai.gpt-7", "GPT-7", "7", "region"),
        ("global.openai.gpt-6.2", "GPT-6.2", "6.2", "global"),
        ("us.openai.gpt-6.2-mini-v1:0", "GPT-6.2 Mini", "6.2", "us"),
        ("us.openai.gpt-6.2-sol", "GPT-6.2 Sol", "6.2", "us"),
        ("us.openai.gpt-5.4", "GPT-5.4", "5.4", "us"),
    ]
    assert got[4] == {"id": "openai.gpt-7", "name": "GPT-7", "family": "gpt", "version": "7", "scope": "region", "legacy": False, "provider": "openai"}
    assert {m["family"] for m in got[3:]} == {"gpt"} and [m["legacy"] for m in got[3:]] == [False] * 5 + [True]
    # Left out: no way to call it (6.1, and 6.3 whose profile is not active), no image input (6.2-text, 6.4),
    # everything gpt-oss, and what is not a GPT model.
    listed = " ".join(m["id"] for m in got)
    assert not any(left_out in listed for left_out in ("gpt-6.1", "gpt-6.3", "gpt-6.2-text", "gpt-6.4", "gpt-oss", "sora"))
    # Elsewhere there are only the global profiles to call them through.
    eu = setup_api.bedrock_models(OPENAI + CLAUDE, PROFILES, "eu-west-1")
    assert [m["id"] for m in eu[3:]] == ["global.openai.gpt-7.3-nova", "openai.gpt-7", "global.openai.gpt-6.2",
                                         "global.openai.gpt-6.2-mini-v1:0", "global.openai.gpt-6.2-sol", "global.openai.gpt-5.4"]
    assert {m["scope"] for m in eu[3:]} == {"global", "region"}


def test_every_gpt_name_begins_gpt_hyphen_version_and_the_rest_is_bedrocks():
    """Bedrock writes "GPT 5.4" with a space and "GPT-6.2 Sol" with a hyphen. The pickers show one spelling."""
    named = [gpt("openai.gpt-5.4", "GPT 5.4"), gpt("openai.gpt-5.5-pro", "GPT 5.5 Pro (Preview)"), gpt("openai.gpt-6.2-sol", "GPT-6.2 Sol"),
             gpt("openai.gpt-6", "GPT  6"), gpt("openai.gpt-7.3-nova"), gpt("openai.gpt-8")]
    profiles = [{"inferenceProfileId": f"us.{m['modelId']}"} for m in named]
    got = {m["id"]: m["name"] for m in setup_api.gpt_models(named, profiles, "us-east-1")}
    assert got == {"us.openai.gpt-5.4": "GPT-5.4", "us.openai.gpt-5.5-pro": "GPT-5.5 Pro (Preview)", "us.openai.gpt-6.2-sol": "GPT-6.2 Sol",
                   "us.openai.gpt-6": "GPT-6", "us.openai.gpt-7.3-nova": "GPT-7.3 Nova", "us.openai.gpt-8": "GPT-8"}   # the last two are built from the id
    # Only the separator after "GPT" changes: a name that does not begin "GPT" and a version is Bedrock's, untouched.
    odd = [gpt("openai.gpt-9", "OpenAI GPT 9"), gpt("openai.gpt-9.1", "GPT Turbo 9.1")]
    profiles = [{"inferenceProfileId": f"us.{m['modelId']}"} for m in odd]
    assert [m["name"] for m in setup_api.gpt_models(odd, profiles, "us-east-1")] == ["GPT Turbo 9.1", "OpenAI GPT 9"]
    # A Claude name is never touched.
    assert [m["name"] for m in setup_api.claude_models(CLAUDE, PROFILES, "us-east-1")] == ["Claude Fable 5.2", "Claude Sonnet 5", "Claude Sonnet 4.5"]


def test_gpt_oss_is_left_out_by_name_and_not_for_what_it_lacks():
    """An open-weight model or a safeguard classifier is not listed even with a profile, image input and a version number."""
    oss = [m for m in OPENAI if "gpt-oss" in m["modelId"]]
    assert len(oss) == 3 and all({"TEXT", "IMAGE"} <= set(m["inputModalities"]) for m in oss)
    assert all(any(p["inferenceProfileId"] == f"us.{m['modelId']}" for p in PROFILES) for m in oss)
    assert setup_api.bedrock_models(oss, PROFILES, "us-east-1") == []
    # The same summaries under a name without gpt-oss are listed: the name is what leaves them out.
    renamed = [{**m, "modelId": m["modelId"].replace("gpt-oss-safeguard-", "gpt-")} for m in oss[2:]]
    profile = [{"inferenceProfileId": f"us.{renamed[0]['modelId']}"}]
    assert [m["id"] for m in setup_api.bedrock_models(renamed, profile, "us-east-1")] == ["us.openai.gpt-7.1-max"]


def profiles(*ids, status="ACTIVE"):
    return [{"inferenceProfileId": i, "status": status} for i in ids]


# Amazon's side of Bedrock as it is today: Ergo is two inference profiles and no foundation model summary, and
# the models that do have summaries are not for the pickers.
AMAZON = [
    {"modelId": "amazon.nova-pro-v1:0", "modelName": "Nova Pro", "providerName": "Amazon", "inputModalities": ["TEXT", "IMAGE", "VIDEO"],
     "inferenceTypesSupported": ["ON_DEMAND"]},
    {"modelId": "amazon.titan-embed-text-v2:0", "modelName": "Titan Text Embeddings V2", "providerName": "Amazon", "inputModalities": ["TEXT"],
     "inferenceTypesSupported": ["ON_DEMAND"]},
]
ERGO_PROFILES = profiles("us.amazon.ergo-1.0", "global.amazon.ergo-1.0", "us.amazon.nova-pro-v1:0", "global.amazon.nova-2-lite-v1:0")
ERGO = {"id": "us.amazon.ergo-1.0", "name": "Amazon Ergo 1.0", "family": "ergo", "version": "1.0", "scope": "us", "legacy": False,
        "provider": "amazon"}


def test_the_model_picker_lists_amazon_ergo_from_its_inference_profiles_alone():
    """Bedrock has no foundation model summary for Ergo: no name, no modalities, no lifecycle status."""
    assert setup_api.bedrock_models(AMAZON, ERGO_PROFILES, "us-east-1") == [ERGO]
    assert setup_api.bedrock_models([], ERGO_PROFILES, "us-west-2") == [ERGO]             # with no summaries at all
    assert setup_api.ergo_models(AMAZON, ERGO_PROFILES, "us-east-1") == [ERGO]
    # The geography's profile, else the global one, as for every model.
    assert setup_api.bedrock_models(AMAZON, profiles("global.amazon.ergo-1.0"), "us-east-1") == [
        {**ERGO, "id": "global.amazon.ergo-1.0", "scope": "global"}]
    assert setup_api.bedrock_models(AMAZON, ERGO_PROFILES, "eu-west-1") == [{**ERGO, "id": "global.amazon.ergo-1.0", "scope": "global"}]
    assert setup_api.bedrock_models(AMAZON, profiles("eu.amazon.ergo-1.0", "us.amazon.ergo-1.0"), "eu-west-1") == [
        {**ERGO, "id": "eu.amazon.ergo-1.0", "scope": "eu"}]
    # Without a summary there is no bare id to call it by: another geography's profile is no way in.
    assert setup_api.bedrock_models(AMAZON, profiles("eu.amazon.ergo-1.0"), "us-east-1") == []
    # A profile that is not active gives no entry, and does not stand in the way of one that is.
    assert setup_api.bedrock_models(AMAZON, profiles("us.amazon.ergo-1.0", "global.amazon.ergo-1.0", status="DEPRECATED"), "us-east-1") == []
    mixed = profiles("us.amazon.ergo-1.0", status="DEPRECATED") + profiles("global.amazon.ergo-1.0")
    assert [m["id"] for m in setup_api.bedrock_models(AMAZON, mixed, "us-east-1")] == ["global.amazon.ergo-1.0"]


def test_ergo_is_known_by_the_shape_of_its_id_and_nothing_else_of_amazons_is_listed():
    # A later version is listed without a change, with or without a revision at the end of its id.
    later = profiles("us.amazon.ergo-2", "us.amazon.ergo-2.5-v1:0", "us.amazon.ergo-3:0", "us.amazon.ergo-10.1-v2", "us.amazon.ergo-4-1:0")
    assert [(m["id"], m["name"], m["version"]) for m in setup_api.bedrock_models([], later, "us-east-1")] == [
        ("us.amazon.ergo-10.1-v2", "Amazon Ergo 10.1", "10.1"),
        ("us.amazon.ergo-4-1:0", "Amazon Ergo 4", "4"),
        ("us.amazon.ergo-3:0", "Amazon Ergo 3", "3"),
        ("us.amazon.ergo-2.5-v1:0", "Amazon Ergo 2.5", "2.5"),
        ("us.amazon.ergo-2", "Amazon Ergo 2", "2"),
    ]
    # Amazon's other models have profiles, summaries, image input and on-demand use, and are not listed. Nor is
    # an id that only begins like Ergo's, or Ergo's id under another provider.
    others = profiles("us.amazon.nova-pro-v1:0", "us.amazon.nova-premier-v1:0", "global.amazon.nova-2-lite-v1:0", "us.amazon.titan-embed-text-v2:0",
                      "us.amazon.ergo-1.0-lite", "us.amazon.ergo-1.0.1", "us.amazon.ergo-", "us.amazon.ergo-next", "us.amazon.ergonomic-1.0",
                      "us.amazon.nova-ergo-1.0", "us.acme.amazon.ergo-1.0", "us.openai.ergo-1.0")
    summaries = AMAZON + [{"modelId": p["inferenceProfileId"].partition(".")[2], "inputModalities": ["TEXT", "IMAGE"],
                           "inferenceTypesSupported": ["ON_DEMAND"]} for p in others]
    assert setup_api.bedrock_models(summaries, others, "us-east-1") == []
    assert setup_api.bedrock_models(summaries, others + ERGO_PROFILES, "us-east-1") == [ERGO]


def test_ergo_versions_are_listed_newest_first_after_every_claude_and_gpt_model():
    two = PROFILES + ERGO_PROFILES + profiles("us.amazon.ergo-1.5", "global.amazon.ergo-1.5", "global.amazon.ergo-2.0")
    got = setup_api.bedrock_models(AMAZON + OPENAI + CLAUDE, two, "us-east-1")
    # What came before Ergo is what the list is without it.
    assert got[:9] == setup_api.bedrock_models(OPENAI + CLAUDE, PROFILES, "us-east-1")
    assert [m["provider"] for m in got] == ["anthropic"] * 3 + ["openai"] * 6 + ["amazon"] * 3
    assert [(m["id"], m["name"], m["scope"]) for m in got[9:]] == [
        ("global.amazon.ergo-2.0", "Amazon Ergo 2.0", "global"),
        ("us.amazon.ergo-1.5", "Amazon Ergo 1.5", "us"),
        ("us.amazon.ergo-1.0", "Amazon Ergo 1.0", "us"),
    ]
    assert all(m["family"] == "ergo" and not m["legacy"] and set(m) == set(ERGO) for m in got[9:])
    # No id is listed twice, whatever is given twice.
    doubled = setup_api.bedrock_models((AMAZON + OPENAI + CLAUDE) * 2, two * 2, "us-east-1")
    assert doubled == got and len({m["id"] for m in got}) == len(got) == 12


def test_a_foundation_model_summary_for_ergo_says_whether_it_is_legacy_and_nothing_about_its_input():
    """Should Bedrock come to list Ergo as a foundation model, `legacy` is its, and the GPT rule on modalities is not applied."""
    summaries = [
        {"modelId": "amazon.ergo-1.0", "modelName": "Ergo", "providerName": "Amazon", "modelLifecycle": {"status": "LEGACY"}},   # no inputModalities
        {"modelId": "amazon.ergo-2.0", "providerName": "Amazon", "inputModalities": ["TEXT"], "modelLifecycle": {"status": "ACTIVE"}},
        {"modelId": "amazon.ergo-3.0", "providerName": "Amazon", "inferenceTypesSupported": ["ON_DEMAND"]},                      # no profile
        {"modelId": "amazon.ergo-4.0", "providerName": "Amazon"},                                                                # no way to call it
    ]
    got = setup_api.bedrock_models(summaries + AMAZON, ERGO_PROFILES + profiles("us.amazon.ergo-2.0"), "us-east-1")
    assert [(m["id"], m["name"], m["scope"], m["legacy"]) for m in got] == [
        ("amazon.ergo-3.0", "Amazon Ergo 3.0", "region", False),
        ("us.amazon.ergo-2.0", "Amazon Ergo 2.0", "us", False),
        ("us.amazon.ergo-1.0", "Amazon Ergo 1.0", "us", True),
    ]
    assert got[2] == {**ERGO, "legacy": True}


class ListedBedrock:
    """Bedrock's model listing. Like the other fakes it ignores the provider it is asked for, and it pages the profiles."""

    def __init__(self):
        self.providers = []

    def list_foundation_models(self, byProvider=None, **_):
        self.providers.append(byProvider)
        return {"modelSummaries": CLAUDE + OPENAI}

    def list_inference_profiles(self, nextToken=None, **_):
        half = len(PROFILES) // 2
        return {"inferenceProfileSummaries": PROFILES[half:]} if nextToken else {"inferenceProfileSummaries": PROFILES[:half], "nextToken": "more"}


def test_setup_lists_both_providers_models_once_each_and_keeps_claude_as_the_default(api, monkeypatch):
    bedrock = ListedBedrock()
    monkeypatch.setattr(setup_api.boto3, "client", lambda service, **_: bedrock)
    api._save_config(region="us-east-1")
    got = api.setup_models()
    assert bedrock.providers == ["Anthropic", "OpenAI", "Amazon"]
    assert got["error"] == "" and got["models"] == setup_api.bedrock_models(CLAUDE + OPENAI, PROFILES, "us-east-1")
    ids = [m["id"] for m in got["models"]]
    assert len(ids) == len(set(ids)) == 9 and ids[0] == "us.anthropic.claude-fable-5-2" and ids[-1] == "us.openai.gpt-5.4"
    # Listing GPT models changes no default.
    assert got["current"] == setup_api.model_for_region("us-east-1") == setup_api.DEFAULT_MODEL == "us.anthropic.claude-sonnet-5"


class BedrockWithErgo(ListedBedrock):
    """Bedrock as it lists Ergo today. It answers each provider with that provider's summaries, so Amazon's has
    Nova and Titan and nothing for Ergo, which is only among the inference profiles."""

    def list_foundation_models(self, byProvider=None, **_):
        self.providers.append(byProvider)
        return {"modelSummaries": {"Anthropic": CLAUDE, "OpenAI": OPENAI, "Amazon": AMAZON}[byProvider]}

    def list_inference_profiles(self, nextToken=None, **_):
        return {"inferenceProfileSummaries": ERGO_PROFILES} if nextToken else {"inferenceProfileSummaries": PROFILES, "nextToken": "more"}


def test_setup_lists_ergo_after_the_other_models_and_keeps_claude_as_the_default(api, monkeypatch):
    bedrock = BedrockWithErgo()
    monkeypatch.setattr(setup_api.boto3, "client", lambda service, **_: bedrock)
    api._save_config(region="us-east-1")
    got = api.setup_models()
    assert bedrock.providers == ["Anthropic", "OpenAI", "Amazon"]          # Amazon's is asked for, should it come to have Ergo
    assert got["error"] == "" and got["models"] == setup_api.bedrock_models(CLAUDE + OPENAI, PROFILES, "us-east-1") + [ERGO]
    assert len(got["models"]) == 10
    assert got["current"] == setup_api.DEFAULT_MODEL == "us.anthropic.claude-sonnet-5"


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


class Bedrock:
    """Stands in for the `bedrock-runtime` client: records each Converse request, and fails the plain
    call or the one that carries tools with the error it was given."""

    def __init__(self, plain=None, tools=None):
        self.plain, self.tools, self.requests = plain, tools, []

    def converse(self, **request):
        self.requests.append(request)
        error = self.tools if "toolConfig" in request else self.plain
        if error:
            raise error
        return {"output": {"message": {"role": "assistant", "content": [{"text": "Hi"}]}}, "stopReason": "max_tokens"}


def aws_error(code, message):
    from botocore.exceptions import ClientError
    return ClientError({"Error": {"Code": code, "Message": message}}, "Converse")


DENIED = ("AccessDeniedException", "You don't have access to the model with the specified model ID.")
NO_TOOLS = ("ValidationException", "This model doesn't support tool use.")


@pytest.fixture
def bedrock(monkeypatch):
    """Puts a `Bedrock` in place of the real client and returns it; no call leaves the machine."""
    def use(**errors):
        fake = Bedrock(**{kind: aws_error(*error) for kind, error in errors.items()})
        real = boto3.client
        monkeypatch.setattr(setup_api.boto3, "client",
                            lambda service, **kw: fake if service == "bedrock-runtime" else real(service, **kw))
        return fake
    return use


def test_a_model_is_asked_twice_and_the_second_request_carries_a_tool(bedrock):
    fake = bedrock()
    SetupApi._require_model("us-east-2", "openai.gpt-oss-120b-1:0")
    plain, with_tool = fake.requests                               # exactly two calls
    assert "toolConfig" not in plain and plain["inferenceConfig"] == {"maxTokens": 1}
    assert plain["modelId"] == with_tool["modelId"] == "openai.gpt-oss-120b-1:0"
    tools = with_tool["toolConfig"]["tools"]
    assert len(tools) == 1 and tools[0]["toolSpec"]["name"] and tools[0]["toolSpec"]["inputSchema"]["json"]["type"] == "object"
    assert "toolChoice" not in with_tool["toolConfig"]             # the model need not call it
    assert with_tool["inferenceConfig"] == {"maxTokens": 1} and with_tool["messages"] == plain["messages"]


def test_a_model_bedrock_wont_run_is_refused_with_how_to_enable_it(bedrock):
    fake = bedrock(plain=DENIED)
    with pytest.raises(RuntimeError) as refused:
        SetupApi._require_model("us-east-2", "us.anthropic.claude-opus-5-5")
    assert str(refused.value) == ("Bedrock wouldn't run us.anthropic.claude-opus-5-5 in us-east-2: AccessDeniedException: "
                                  "You don't have access to the model with the specified model ID. "
                                  "Enable access to it in the Bedrock console, or choose another model.")
    assert len(fake.requests) == 1                                 # the call with a tool is not made


def test_a_model_that_takes_no_tool_definitions_is_refused_without_advice_about_access(bedrock):
    fake = bedrock(tools=NO_TOOLS)
    with pytest.raises(RuntimeError) as refused:
        SetupApi._require_model("us-east-2", "acme.text-only-v1:0")
    message = str(refused.value)
    assert message.startswith("acme.text-only-v1:0 can't be used by agents: it doesn't accept tool definitions")
    assert "This model doesn't support tool use." in message and message.endswith("Choose another model.")
    assert "Enable access" not in message and "console" not in message
    assert len(fake.requests) == 2


@pytest.mark.parametrize("error", [("ThrottlingException", "Too many requests, slow down."),
                                   ("AccessDeniedException", "Not allowed to call the model with tools."),
                                   ("ModelTimeoutException", "The model took too long.")])
def test_another_failure_of_the_call_with_a_tool_does_not_say_the_model_lacks_tools(bedrock, error):
    bedrock(tools=error)
    with pytest.raises(RuntimeError) as refused:
        SetupApi._require_model("us-east-2", "us.anthropic.claude-opus-5-5")
    message = str(refused.value)
    assert message.startswith(f"Bedrock wouldn't run us.anthropic.claude-opus-5-5 in us-east-2: {error[0]}: {error[1]}")
    assert "Enable access" in message and "tool definitions" not in message


def test_what_is_not_a_model_id_is_refused_without_a_call(bedrock):
    fake = bedrock()
    for typed in ("", "no", "a model id", "us.anthropic.claude; rm -rf", "x" * 201):
        with pytest.raises(ValueError, match="That isn't a Bedrock model id."):
            SetupApi._require_model("us-east-2", typed)
    assert fake.requests == []


def test_the_wizards_bedrock_row_says_which_of_the_two_checks_failed(api, bedrock, monkeypatch):
    monkeypatch.setattr(setup_api, "tool_path", lambda: "")        # no AWS CLI or Docker here: those rows just fail
    row = lambda model_id="": next(c for c in api.setup_check_requirements(model_id) if c["key"] == "bedrock")  # noqa: E731

    fake = bedrock()
    assert row(" openai.gpt-oss-120b-1:0 ") == {"key": "bedrock", "label": "Bedrock model access", "ok": True, "blocking": False,
                                                 "detail": "openai.gpt-oss-120b-1:0", "fix": ""}
    assert ["toolConfig" in r for r in fake.requests] == [False, True]
    assert row()["detail"] == "us.anthropic.claude-sonnet-5"       # nothing chosen: the region's default model

    bedrock(plain=DENIED)
    denied = row("us.anthropic.claude-opus-5-5")
    assert denied["ok"] is False and denied["blocking"] is False
    assert denied["detail"] == "AccessDeniedException: You don't have access to the model with the specified model ID."
    assert denied["fix"] == ("In the AWS console, open Bedrock in us-west-2 and enable access to the model "
                             "(us.anthropic.claude-opus-5-5), or choose a different model below. Agents can't run without it, "
                             "but you can deploy first.")

    bedrock(tools=NO_TOOLS)
    refused = row("acme.text-only-v1:0")
    assert refused["ok"] is False and refused["blocking"] is False and refused["label"] == "Bedrock model access"
    assert "acme.text-only-v1:0 doesn't accept tool definitions" in refused["detail"]
    assert "This model doesn't support tool use." in refused["detail"]
    assert "Choose a different model below." in refused["fix"] and "console" not in refused["fix"] + refused["detail"]

    bedrock(tools=("ThrottlingException", "Too many requests, slow down."))
    throttled = row("us.anthropic.claude-opus-5-5")
    assert throttled["detail"].startswith("ThrottlingException") and "enable access" in throttled["fix"]


def test_the_wizard_keeps_the_saved_model_when_the_new_one_takes_no_tools(api, bedrock, monkeypatch):
    saved = []
    monkeypatch.setattr(SetupApi, "_saved_model", lambda self: "us.anthropic.claude-sonnet-5")
    monkeypatch.setattr(setup_api.store, "set_default_model", saved.append)
    arn = "arn:aws:bedrock-agentcore:us-east-2:123456789012:runtime/cloudagent-y"
    api._save_config(model_id="us.anthropic.claude-sonnet-5")

    bedrock(tools=NO_TOOLS)
    with pytest.raises(RuntimeError, match="doesn't accept tool definitions"):
        api.setup_adopt(arn, "acme.text-only-v1:0")
    assert saved == [] and api._config()["model_id"] == "us.anthropic.claude-sonnet-5"

    bedrock()
    api.setup_adopt(arn, "openai.gpt-oss-120b-1:0")
    assert saved == ["openai.gpt-oss-120b-1:0"] and api._config()["model_id"] == "openai.gpt-oss-120b-1:0"
