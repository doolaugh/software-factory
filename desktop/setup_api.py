"""First-run setup for the desktop app: choose the AWS account, check what
the deploy needs, store the GitHub token, and deploy AWS Software Factory into that
account.

`SetupApi` is mixed into `desktop.app.Api`; the wizard in desktop/ui/setup.js
calls its `setup_*` methods. Everything is deployed into the user's own AWS
account by running deploy/deploy.sh with the chosen profile and region; the
app itself holds no cloud state beyond ~/.cloudagent/config.json. The deploy
is a process of its own that carries on when the app quits: its record, log
and exit code are files beside the config (deploy_files()).

Nothing here imports pywebview, so it can be tested without a window.
"""

import collections
import json
import os
import re
import shutil
import signal
import subprocess
import threading
import time
import uuid
from pathlib import Path

import boto3
import botocore.session
from botocore.exceptions import BotoCoreError, ClientError

from cli import sessions
from factory import http, secrets, store
from factory.trackers.github import API as GITHUB_API
from factory.trackers.github import GitHub

PROJECT_ROOT = Path(__file__).resolve().parent.parent
CONFIG_FILE = sessions.STATE_DIR / "config.json"   # the same file desktop/app.py reads
DEPLOY_SCRIPT = PROJECT_ROOT / "deploy" / "deploy.sh"
TOKEN_SECRET_ID = os.environ.get("GITHUB_TOKEN_SECRET_ID", "cloudagent/github-token")
RUNTIME_NAME = os.environ.get("AGENT_RUNTIME_NAME", "cloudagent")
# Regions where AgentCore Runtime's V2 platform (what deploy.sh asks for) is offered.
REGIONS = ["us-west-2", "us-east-1", "us-east-2", "eu-west-1", "ap-northeast-1"]
DEFAULT_MODEL = "us.anthropic.claude-sonnet-5"
# Apps launched from Finder get a bare PATH; these are where aws and docker usually live.
EXTRA_PATH = ["/opt/homebrew/bin", "/usr/local/bin", str(Path.home() / ".docker" / "bin"),
              "/Applications/Docker.app/Contents/Resources/bin"]
MAX_LOG_LINES = 4000

# deploy.sh announces each stage with "==> ..."; these map its lines to the wizard's steps.
STAGES = [
    ("account", "Checking the account", re.compile(r"^==> Account:")),
    ("registry", "Creating the image registry", re.compile(r"^==> (Ensuring ECR|Logging in to ECR)")),
    ("role", "Creating the sandbox's IAM role", re.compile(r"^==> (Ensuring IAM|Role ready)")),
    ("image", "Building and uploading the agent image", re.compile(r"^==> Building and pushing")),
    ("runtime", "Creating the agent runtime", re.compile(r"^==> Creating/updating AgentCore")),
    ("factory", "Deploying the factory (queue, scheduler, webhooks)", re.compile(r"^==> (Packaging|Creating deployment bucket|Deploying the factory)")),
    ("settle", "Waiting for the agent runtime to be ready", re.compile(r"^==> Waiting for the agent runtime")),
    ("ready", "Ready", re.compile(r"^==> Factory ready")),
]

# The deploy must outlive the app, so it is started through this wrapper, which leaves the script's
# exit code in a file whether or not the app is there to see it end. $0 is a name unique to this
# deploy (how _is_deploy recognises the process), $1 the script, $2 the exit-code file.
# Cancelling signals the whole process group. `trap :` lets the wrapper outlive that signal to record
# the code, where `trap ''` would be inherited by the script, which would then ignore it too.
DEPLOY_NAME = "cloudagent-deploy-"
DEPLOY_WRAPPER = 'trap : TERM INT HUP; bash "$1"; code=$?; echo "$code" > "$2.tmp" && mv "$2.tmp" "$2"; exit "$code"'
_LINE_END = re.compile(rb"\r\n|\n|\r(?!\Z)")     # a trailing \r may be half of a \r\n still being written


def deploy_files() -> tuple[Path, Path, Path]:
    """The deploy's record in the app's state directory: its state file, its log, and the
    file the wrapper leaves the script's exit code in."""
    home = CONFIG_FILE.parent
    return home / "deploy.json", home / "deploy.log", home / "deploy.exit"


def _is_deploy(pid: int, name: str) -> bool:
    """Whether process `pid` is the deploy that was started under `name`. A process id is
    reused once its process is gone, so the id alone doesn't say."""
    if not pid or not str(name).startswith(DEPLOY_NAME):
        return False
    try:
        if Path("/proc/self/cmdline").exists():
            command = Path(f"/proc/{int(pid)}/cmdline").read_bytes().replace(b"\0", b" ").decode(errors="replace")
        else:   # macOS has no /proc
            command = subprocess.run(["ps", "-ww", "-o", "command=", "-p", str(int(pid))], capture_output=True, text=True,
                                     errors="replace", timeout=10, env={**os.environ, "PATH": tool_path()}).stdout
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return False
    return name in command.split()


FAMILIES = ("fable", "mythos", "opus", "sonnet", "haiku")          # shown in this order, most capable first
MIN_VERSION = (4, 5)
_CLAUDE = re.compile(r"anthropic\.claude-(haiku|sonnet|opus|fable|mythos)-(\d+)(?:-(\d{1,2}))?(?=$|[-:.])")
# openai.gpt-<major>[.<minor>][-<variant>], with or without a trailing revision (-v1:0, -v1, -1:0, :0).
_GPT = re.compile(r"openai\.gpt-(\d+)(?:\.(\d+))?(?=$|[-:])")
_REVISION = re.compile(r"(?:-v\d+(?::\d+)?|-\d+:\d+|:\d+)$")
# amazon.ergo-<major>[.<minor>], with or without a trailing revision, and nothing else of Amazon's.
_ERGO = re.compile(r"amazon\.ergo-(\d+)(?:\.(\d+))?")
_GPT_NAME = re.compile(r"^GPT[\s-]*(?=\d)")   # "GPT" and what separates it from the version number: "GPT 5.4", "GPT-5.4"
GPT_EXCLUDED = "gpt-oss"            # the open-weight models and the gpt-oss-safeguard classifiers: not for agents or the chat
GPT_INPUT = {"TEXT", "IMAGE"}       # agents and the chat send screenshots


def _geo(region: str) -> str:
    return {"us": "us", "eu": "eu", "ap": "apac"}.get(region.split("-")[0], "us")


def _profiles_by_model(profiles: list[dict]) -> dict[str, dict]:
    """The active inference profiles, as {model id: {scope: profile id}}."""
    by_model: dict[str, dict] = {}
    for p in profiles:
        if p.get("status", "ACTIVE") != "ACTIVE":
            continue
        scope, _, base = p["inferenceProfileId"].partition(".")
        by_model.setdefault(base, {})[scope] = p["inferenceProfileId"]
    return by_model


def _how_to_call(m: dict, by_model: dict[str, dict], region: str) -> tuple[str, str] | None:
    """(id, scope) to call the foundation model `m` with from `region`: the inference profile
    for the region's geography, else the global one, else the bare model id when it can be
    called on demand. None when there is no way to call it."""
    ids = by_model.get(m["modelId"], {})
    if ids.get(_geo(region)):
        return ids[_geo(region)], _geo(region)
    if ids.get("global"):
        return ids["global"], "global"
    if "ON_DEMAND" in (m.get("inferenceTypesSupported") or []):
        return m["modelId"], "region"
    return None


def _unique(entries: list[dict]) -> list[dict]:
    """`entries` in order, with the first of each id and without the sort key."""
    seen, unique = set(), []
    for x in entries:
        if x["id"] not in seen:
            seen.add(x["id"]); x.pop("_v", None); unique.append(x)
    return unique


def claude_models(foundation: list[dict], profiles: list[dict], region: str) -> list[dict]:
    """Claude models from 4.5 on that this account can call in `region`, one entry per
    model: {id, name, family, version, scope, legacy, provider: "anthropic"}. Newer models
    are only served through inference profiles, so `id` is the profile for the region's
    geography, else the global one, else the bare model id when it can be called on demand."""
    by_model = _profiles_by_model(profiles)
    out = []
    for m in foundation:
        found = _CLAUDE.match(m["modelId"])
        if not found:
            continue
        family, major, minor = found.group(1), int(found.group(2)), int(found.group(3) or 0)
        if (major, minor) < MIN_VERSION:
            continue
        how = _how_to_call(m, by_model, region)
        if not how:
            continue                                  # no way to call it from this region
        version = f"{major}.{minor}" if found.group(3) else f"{major}"
        out.append({"id": how[0], "name": m.get("modelName") or f"Claude {family.title()} {version}",
                    "family": family, "version": version, "scope": how[1],
                    "legacy": (m.get("modelLifecycle") or {}).get("status") == "LEGACY",
                    "provider": "anthropic", "_v": (major, minor)})
    out.sort(key=lambda x: (FAMILIES.index(x["family"]), tuple(-n for n in x["_v"])))
    return _unique(out)


def gpt_models(foundation: list[dict], profiles: list[dict], region: str) -> list[dict]:
    """OpenAI GPT models that this account can call in `region` and that take text and
    images, one entry per model: {id, name, family: "gpt", version, scope, legacy,
    provider: "openai"}, newest version first and then by variant name. `id` is chosen as
    for Claude. Any id with "gpt-oss" in it is left out, and so is a model whose
    `inputModalities` lack TEXT or IMAGE. Bedrock writes some names "GPT 5.4" and others
    "GPT-6.2 Sol": every name here begins "GPT-<version>", and the rest of it is Bedrock's."""
    by_model = _profiles_by_model(profiles)
    out = []
    for m in foundation:
        if GPT_EXCLUDED in m["modelId"].lower():
            continue
        found = _GPT.match(m["modelId"])
        if not found or not GPT_INPUT <= set(m.get("inputModalities") or []):
            continue
        how = _how_to_call(m, by_model, region)
        if not how:
            continue                                  # no way to call it from this region
        major, minor = int(found.group(1)), int(found.group(2) or 0)
        version = f"{major}.{minor}" if found.group(2) else f"{major}"
        variant = _REVISION.sub("", m["modelId"][found.end():]).strip("-")
        built = " ".join([f"GPT-{version}"] + [word.title() for word in variant.split("-") if word])
        out.append({"id": how[0], "name": _GPT_NAME.sub("GPT-", m.get("modelName") or built, count=1), "family": "gpt", "version": version,
                    "scope": how[1], "legacy": (m.get("modelLifecycle") or {}).get("status") == "LEGACY",
                    "provider": "openai", "_v": (-major, -minor, variant)})
    out.sort(key=lambda x: x["_v"])
    return _unique(out)


def ergo_models(foundation: list[dict], profiles: list[dict], region: str) -> list[dict]:
    """Amazon Ergo models that can be called in `region`, one entry per model: {id, name:
    "Amazon Ergo <version>", family: "ergo", version, scope, legacy, provider: "amazon"},
    newest version first. Bedrock lists Ergo as inference profiles with no foundation model
    summary, so an entry is built from the active profiles alone: `id` is the profile for the
    region's geography, else the global one. Where a summary does exist, `legacy` is taken
    from it, and the bare model id is used when it can be called on demand, as for Claude.
    Bedrock states no modalities for Ergo, so none are asked for. No other Amazon model is
    listed."""
    by_model = _profiles_by_model(profiles)
    summaries: dict[str, dict] = {}
    for m in foundation:
        summaries.setdefault(m["modelId"], m)
    out = []
    for model_id in {*summaries, *by_model}:
        found = _ERGO.match(model_id)
        rest = model_id[found.end():] if found else ""
        if not found or (rest and not _REVISION.fullmatch(rest)):
            continue
        m = summaries.get(model_id) or {"modelId": model_id}
        how = _how_to_call(m, by_model, region)
        if not how:
            continue                                  # no way to call it from this region
        major, minor = int(found.group(1)), int(found.group(2) or 0)
        version = f"{major}.{minor}" if found.group(2) else f"{major}"
        out.append({"id": how[0], "name": f"Amazon Ergo {version}", "family": "ergo", "version": version,
                    "scope": how[1], "legacy": (m.get("modelLifecycle") or {}).get("status") == "LEGACY",
                    "provider": "amazon", "_v": (-major, -minor, model_id)})
    out.sort(key=lambda x: x["_v"])
    return _unique(out)


def bedrock_models(foundation: list[dict], profiles: list[dict], region: str) -> list[dict]:
    """What every model picker in the app offers, from Bedrock's foundation model summaries
    and inference profiles: claude_models(), then gpt_models(), then ergo_models(). Each entry
    has `provider` ("anthropic", "openai" or "amazon"), and no id is listed twice."""
    return _unique(claude_models(foundation, profiles, region) + gpt_models(foundation, profiles, region)
                   + ergo_models(foundation, profiles, region))


def list_bedrock_models(region: str) -> list[dict]:
    """bedrock_models() for `region`, listed live from Bedrock: what every model picker in
    the app offers. Raises ClientError or BotoCoreError when Bedrock can't be read."""
    bedrock = boto3.client("bedrock", region_name=region)
    foundation = []
    for provider in ("Anthropic", "OpenAI", "Amazon"):   # Amazon: for an Ergo summary, where Bedrock has one
        foundation += bedrock.list_foundation_models(byProvider=provider)["modelSummaries"]
    profiles, token = [], None
    while True:
        page = bedrock.list_inference_profiles(typeEquals="SYSTEM_DEFINED", maxResults=1000,
                                               **({"nextToken": token} if token else {}))
        profiles += page.get("inferenceProfileSummaries", [])
        token = page.get("nextToken")
        if not token:
            break
    return bedrock_models(foundation, profiles, region)


def model_for_region(region: str) -> str:
    """Bedrock inference profiles are named for a geography; guess the one
    that serves `region`. The wizard verifies it with a real call."""
    prefix = {"us": "us", "eu": "eu", "ap": "apac"}.get(region.split("-")[0], "us")
    return f"{prefix}.{DEFAULT_MODEL.split('.', 1)[1]}"


def tool_path() -> str:
    parts = os.environ.get("PATH", "").split(os.pathsep)
    return os.pathsep.join(parts + [p for p in EXTRA_PATH if p not in parts])


def _aws_message(exc: Exception) -> str:
    if isinstance(exc, ClientError):
        error = exc.response.get("Error", {})
        return f"{error.get('Code', 'AWS error')}: {error.get('Message', '')}".strip(": ")
    return str(exc) or type(exc).__name__


# A tool for the model check to send. No model has to call it; Bedrock only has to take the request.
PROBE_TOOL = {"toolSpec": {"name": "echo", "description": "Repeat a line of text.",
                           "inputSchema": {"json": {"type": "object", "properties": {"text": {"type": "string"}},
                                                    "required": ["text"]}}}}


def model_problem(region: str, model_id: str) -> tuple[str, str] | None:
    """Ask Bedrock whether agents can use `model_id`, with two one-token Converse calls: a plain
    one, then the same one with a tool definition. None when Bedrock takes both; otherwise
    (what, Bedrock's error), where what is "access" (Bedrock won't run the model for this account)
    or "tools" (it runs, and the request with a tool is refused as invalid, so the model takes no
    tool definitions and an agent, which works through tools, could do nothing with it). The two
    requests differ only in the tool. Anything else that fails the second call (throttling, a
    timeout, access) is "access": it doesn't show that the model lacks tool support."""
    request = {"modelId": model_id, "messages": [{"role": "user", "content": [{"text": "hi"}]}],
               "inferenceConfig": {"maxTokens": 1}}
    try:
        client = boto3.client("bedrock-runtime", region_name=region)
        client.converse(**request)
    except (ClientError, BotoCoreError) as exc:
        return "access", _aws_message(exc)[:200]
    try:
        client.converse(**request, toolConfig={"tools": [PROBE_TOOL]})
    except (ClientError, BotoCoreError) as exc:
        refused = isinstance(exc, ClientError) and exc.response.get("Error", {}).get("Code") == "ValidationException"
        return "tools" if refused else "access", _aws_message(exc)[:200]
    return None


def apply_aws(profile: str, region: str) -> None:
    """Make every boto3 client in this process (and the deploy script) use
    `profile` and `region`, and drop anything cached from another account."""
    if profile:
        os.environ["AWS_PROFILE"] = profile
    else:
        os.environ.pop("AWS_PROFILE", None)
    os.environ["AWS_REGION"] = os.environ["AWS_DEFAULT_REGION"] = region
    boto3.setup_default_session()
    from factory import config as factory_config
    from desktop.factory_api import FactoryApi
    with FactoryApi._factory_state_lock:        # one step for the threads loading the app's views: see the locks on FactoryApi
        factory_config.REGION = region
        FactoryApi._factory_switches += 1       # a stack lookup that is still out asked the account just left
        FactoryApi._factory_stack = None
        FactoryApi._factory_backlogs.clear()
        store.reset()                           # last: every thread makes its next table handle from the values above
    secrets.get.cache_clear()


class SetupApi:
    _setup_run: dict | None = None
    _setup_lock = threading.RLock()     # re-entrant: setup_deploy looks for an earlier deploy while holding it

    # ---- where things stand ------------------------------------------------

    def setup_state(self) -> dict:
        """What the wizard opens with: saved choices and the AWS profiles on this machine."""
        config = self._config()
        try:
            profiles = sorted(botocore.session.Session().available_profiles)
        except BotoCoreError:
            profiles = []
        region = config.get("region") or "us-west-2"
        return {
            "profiles": profiles, "profile": config.get("profile", os.environ.get("AWS_PROFILE", "")),
            "has_env_credentials": bool(os.environ.get("AWS_ACCESS_KEY_ID")),
            "regions": REGIONS, "region": region, "arn": config.get("arn", ""),
            "model_id": config.get("model_id") or model_for_region(region),
            "alarm_email": config.get("alarm_email", ""), "deploy": self.setup_deploy_status(),
        }

    def setup_use_account(self, profile: str, region: str) -> dict:
        """Switch the app to an AWS profile and region, confirm the credentials
        work, and report what's already deployed there."""
        profile, region = (profile or "").strip(), (region or "").strip()
        if not re.fullmatch(r"[a-z]{2}(-[a-z]+)+-\d", region):
            raise ValueError("Choose a region.")
        previous = self._config()
        apply_aws(profile, region)
        try:
            identity = boto3.client("sts", region_name=region).get_caller_identity()
        except (ClientError, BotoCoreError) as exc:
            apply_aws(previous.get("profile", ""), previous.get("region") or "us-west-2")
            message = _aws_message(exc)
            if "SSO" in message or "sso" in message or "Token has expired" in message:
                hint = f" Sign in first: run `aws sso login{' --profile ' + profile if profile else ''}` in a terminal."
            elif "locate credentials" in message or "NoCredentials" in type(exc).__name__:
                hint = " Run `aws configure` in a terminal to add credentials, then try again."
            else:
                hint = ""
            raise RuntimeError(f"Those credentials didn't work: {message}.{hint}") from None

        existing = self._setup_existing(region)
        self._save_config(profile=profile, region=region, account=identity["Account"])
        # The model saved in the factory's settings is the one in use; a deployment that has one
        # reads it at the start of each run, so it can change without a redeploy ("model_live").
        saved = self._saved_model()
        existing = {**existing, "model_id": saved or existing.get("model_id"), "model_live": bool(saved)}
        # A different account means the saved runtime isn't this one's.
        account_in_arn = (previous.get("arn") or "").split(":")[4:5]
        if previous.get("arn") and (account_in_arn != [identity["Account"]] or f":{region}:" not in previous["arn"]):
            self._save_config(arn="")
        # Start from the model the deployment here already uses, so running setup again keeps it.
        same_place = previous.get("region") == region and previous.get("profile", profile) == profile
        model_id = existing.get("model_id") or (same_place and previous.get("model_id")) or model_for_region(region)
        return {"account": identity["Account"], "arn": identity["Arn"], "profile": profile, "region": region,
                "existing": existing, "model_id": model_id}

    def _setup_existing(self, region: str) -> dict:
        """An AWS Software Factory deployment already in this account and region, if any."""
        # `deployed_at` (epoch seconds) and `runtime_version`: when the runtime was last updated, which
        # every deploy does, so it is when this deployment was last deployed.
        found = {"runtime_arn": None, "runtime_status": None, "stack_status": None, "model_id": None,
                 "deployed_at": None, "runtime_version": None}
        try:
            client = boto3.client("bedrock-agentcore-control", region_name=region)
            for page in client.get_paginator("list_agent_runtimes").paginate():
                for runtime in page.get("agentRuntimes", []):
                    if runtime.get("agentRuntimeName") == RUNTIME_NAME:
                        found.update(runtime_arn=runtime.get("agentRuntimeArn"), runtime_status=runtime.get("status"))
                        detail = client.get_agent_runtime(agentRuntimeId=runtime["agentRuntimeId"])
                        found["model_id"] = (detail.get("environmentVariables") or {}).get("BEDROCK_MODEL_ID") or None
                        found["runtime_status"] = detail.get("status") or found["runtime_status"]
                        found["runtime_version"] = detail.get("agentRuntimeVersion") or None
                        updated = detail.get("lastUpdatedAt")
                        found["deployed_at"] = int(updated.timestamp()) if hasattr(updated, "timestamp") else None
        except (ClientError, BotoCoreError, KeyError):
            pass
        try:
            _, stack_name = self._factory_config()
            stack = boto3.client("cloudformation", region_name=region).describe_stacks(StackName=stack_name)["Stacks"][0]
            found["stack_status"] = stack.get("StackStatus")
        except (ClientError, BotoCoreError):
            pass
        return found

    def setup_adopt(self, runtime_arn: str, model_id: str = "") -> None:
        """Use a deployment that already exists in the account instead of deploying.
        It keeps its model, unless it can switch without a redeploy and `model_id` asks for another."""
        if not runtime_arn.startswith("arn:aws:bedrock-agentcore:"):
            raise ValueError("That isn't an AgentCore runtime ARN.")
        region = runtime_arn.split(":")[3]
        self._save_config(arn=runtime_arn)
        saved = self._saved_model()
        model_id = (model_id or "").strip()
        if saved and model_id and model_id != saved:
            self._require_model(region, model_id)
            store.set_default_model(model_id)
            saved = model_id
        deployed = saved or self._setup_existing(region).get("model_id")
        if deployed:
            self._save_config(model_id=deployed)

    def _saved_model(self) -> str | None:
        """The default model in the factory's settings, when there is a factory that has one."""
        factory = getattr(self, "_factory", None)
        if not factory:
            return None
        try:
            factory()
            return store.get_settings().get("model_id") or None
        except Exception:  # noqa: BLE001 - not deployed yet, or unreachable
            return None

    @staticmethod
    def _require_model(region: str, model_id: str) -> None:
        """Raise unless agents can use `model_id` in this account. Makes two one-token calls to it
        (`model_problem`): a plain one, which shows Bedrock runs the model here, then one with a tool
        definition, which a model that can't work as an agent refuses."""
        if not re.fullmatch(r"[A-Za-z0-9.:/_-]{3,200}", model_id or ""):
            raise ValueError("That isn't a Bedrock model id.")
        problem = model_problem(region, model_id)
        if problem and problem[0] == "tools":
            raise RuntimeError(f"{model_id} can't be used by agents: it doesn't accept tool definitions "
                               f"({problem[1]}). Choose another model.")
        if problem:
            raise RuntimeError(f"Bedrock wouldn't run {model_id} in {region}: {problem[1]} "
                               "Enable access to it in the Bedrock console, or choose another model.")

    def _save_config(self, **fields) -> None:
        try:
            config = json.loads(CONFIG_FILE.read_text())
        except (FileNotFoundError, json.JSONDecodeError):
            config = {}
        config.update(fields)
        CONFIG_FILE.parent.mkdir(parents=True, exist_ok=True)
        tmp = CONFIG_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(config, indent=2))
        tmp.replace(CONFIG_FILE)

    # ---- model ---------------------------------------------------------------

    def setup_models(self) -> dict:
        """The models the agents can use in the configured region, for the wizard's picker:
        Claude (4.5 and later), then OpenAI GPT, then Amazon Ergo (setup_api.bedrock_models).
        Listed live from Bedrock; empty with an error if it can't be read."""
        config = self._config()
        region = config.get("region") or "us-west-2"
        current = config.get("model_id") or model_for_region(region)
        try:
            models = list_bedrock_models(region)
        except (ClientError, BotoCoreError) as exc:
            return {"region": region, "current": current, "models": [], "error": _aws_message(exc)[:200]}
        return {"region": region, "current": current, "models": models, "error": ""}

    # ---- requirements ------------------------------------------------------

    def setup_check_requirements(self, model_id: str = "") -> list[dict]:
        """What the deploy needs on this machine and in the account. Each
        check is {key, label, ok, detail, fix, blocking}."""
        path = tool_path()
        region = self._config().get("region") or "us-west-2"
        checks = []

        def run(*command, timeout=15):
            try:
                done = subprocess.run(command, capture_output=True, text=True, timeout=timeout, env={**os.environ, "PATH": path})
                return done.returncode, (done.stdout or done.stderr).strip()
            except (OSError, subprocess.TimeoutExpired) as exc:
                return 1, str(exc)

        aws = shutil.which("aws", path=path)
        code, out = run(aws, "--version") if aws else (1, "")
        checks.append({"key": "awscli", "label": "AWS CLI", "ok": bool(aws) and code == 0, "blocking": True,
                       "detail": out.split()[0] if aws and code == 0 else "not installed",
                       "fix": "Install it: brew install awscli (or see aws.amazon.com/cli)."})

        docker = shutil.which("docker", path=path)
        code, out = run(docker, "info", "--format", "{{.ServerVersion}}") if docker else (1, "")
        checks.append({"key": "docker", "label": "Docker is running", "ok": bool(docker) and code == 0, "blocking": True,
                       "detail": f"Docker {out}" if docker and code == 0 else "installed but not running" if docker else "not installed",
                       "fix": "Open Docker Desktop and wait for it to start." if docker
                              else "Install Docker Desktop (docker.com/products/docker-desktop), then open it."})
        if docker and code == 0:
            code, out = run(docker, "buildx", "version")
            checks.append({"key": "buildx", "label": "Docker can build ARM64 images", "ok": code == 0, "blocking": True,
                           "detail": out.split("\n")[0][:60] if code == 0 else "buildx is missing",
                           "fix": "Update Docker Desktop; buildx ships with current versions."})

        model_id = (model_id or "").strip() or model_for_region(region)
        problem = model_problem(region, model_id)
        if not problem:
            checks.append({"key": "bedrock", "label": "Bedrock model access", "ok": True, "blocking": False,
                           "detail": model_id, "fix": ""})
        elif problem[0] == "tools":
            checks.append({"key": "bedrock", "label": "Bedrock model access", "ok": False, "blocking": False,
                           "detail": f"{model_id} doesn't accept tool definitions ({problem[1]})",
                           "fix": "Agents work through tools, so they can't use this model. "
                                  "Choose a different model below."})
        else:
            checks.append({"key": "bedrock", "label": "Bedrock model access", "ok": False, "blocking": False,
                           "detail": problem[1],
                           "fix": f"In the AWS console, open Bedrock in {region} and enable access to the model "
                                  f"({model_id}), or choose a different model below. Agents can't run without it, "
                                  "but you can deploy first."})
        return checks

    # ---- GitHub token ------------------------------------------------------

    @staticmethod
    def _checked_github_token(token: str) -> tuple[str, dict]:
        """A pasted token, verified with GitHub: (token, whose it is). Raises with what's wrong."""
        token = (token or "").strip()
        if not re.fullmatch(r"[A-Za-z0-9_]{20,255}", token):
            raise ValueError("That doesn't look like a GitHub token (it starts with ghp_ or github_pat_).")
        try:
            account = SetupApi._github_account(token)
        except http.HttpError as exc:
            if exc.status == 401:
                raise ValueError("GitHub rejected that token. Check that you copied all of it and that it hasn't expired.") from None
            raise RuntimeError(f"GitHub didn't accept the token: {exc}") from None
        if account["kind"] == "classic" and "repo" not in account["scopes"]:
            raise ValueError("That token is missing the 'repo' scope, which agents need to push branches and open "
                             "pull requests. Create one with 'repo' ticked.")
        return token, account

    @staticmethod
    def _store_secret(client, secret_id: str, value: str, description: str) -> None:
        try:
            client.put_secret_value(SecretId=secret_id, SecretString=value)
        except ClientError as exc:
            if exc.response["Error"]["Code"] != "ResourceNotFoundException":
                raise RuntimeError(f"Couldn't store the token: {_aws_message(exc)}") from None
            try:
                client.create_secret(Name=secret_id, SecretString=value, Description=description)
            except ClientError as inner:
                raise RuntimeError(f"Couldn't store the token: {_aws_message(inner)}") from None

    @staticmethod
    def _github_account(token: str) -> dict:
        user, headers = GitHub("", token).call("GET", f"{GITHUB_API}/user", absolute=True)
        scopes = headers.get("X-OAuth-Scopes") or headers.get("x-oauth-scopes")
        return {"login": user["login"], "kind": "classic" if scopes is not None else "fine-grained",
                "scopes": [s.strip() for s in (scopes or "").split(",") if s.strip()]}

    def setup_token_status(self) -> dict:
        """Whether a default GitHub token is stored in this account, and whose it is.
        The token itself never leaves this process."""
        try:
            token = self._read_token(self._secrets_client(self._github_region()), self._account_secret_id())
        except RuntimeError as exc:
            return {"stored": False, "error": str(exc)}
        if token is None:
            return {"stored": False}
        return {"stored": True, **self._whose(token)}

    def setup_save_token(self, token: str) -> dict:
        """Check a GitHub token with GitHub, then store it in Secrets Manager
        where the agents and the factory read it. Same as adding an account."""
        return {"stored": True, "valid": True, **self._add_account(self._github_region(), token)}

    # ---- GitHub accounts ---------------------------------------------------
    #
    # Each connected GitHub account's token is its own secret, named <default secret>/<login>.
    # The default secret itself holds a copy of the default account's token: it is what a
    # project that hasn't chosen an account uses, and what Tasks and the CLI use. The names sit
    # under the default secret's, so the roles the deploy creates, which may read
    # "<default secret>*", can read all of them. A project chooses one with its github_secret_id.
    #
    # The helpers are static and take the region, so FactoryApi can use them on its own.

    _account_cache: dict = {}          # token -> (expires, account): spares GitHub a lookup per listing
    # Secrets Manager's listing lags behind a secret it has just created, by seconds to minutes.
    # Accounts added from this app are remembered here meanwhile, so they are listed at once.
    _just_added: dict = {}             # login -> when to stop vouching for it

    @staticmethod
    def _account_secret_id(login: str = "") -> str:
        base = os.environ.get("GITHUB_TOKEN_SECRET_ID") or TOKEN_SECRET_ID
        return f"{base}/{login}" if login else base

    @staticmethod
    def _secrets_client(region: str):
        return boto3.client("secretsmanager", region_name=region)

    @staticmethod
    def _read_token(client, secret_id: str) -> str | None:
        """The token in a secret, or None when there is no such secret."""
        try:
            raw = client.get_secret_value(SecretId=secret_id)["SecretString"]
        except ClientError as exc:
            # A secret that was just removed answers InvalidRequestException until AWS finishes deleting it.
            if exc.response["Error"]["Code"] in ("ResourceNotFoundException", "InvalidRequestException"):
                return None
            raise RuntimeError(f"Couldn't read the GitHub token: {_aws_message(exc)}") from None
        except BotoCoreError as exc:
            raise RuntimeError(f"Couldn't read the GitHub token: {exc}") from None
        # The secret is a bare token, or JSON with a "token" field (factory/secrets.py reads both).
        return (json.loads(raw).get("token", "") if raw.strip().startswith("{") else raw.strip()) or None

    @staticmethod
    def _whose(token: str) -> dict:
        """Who a stored token belongs to, asked of GitHub: login, kind and scopes with
        valid=True, or valid=False and what's wrong with it."""
        cached = SetupApi._account_cache.get(token)
        if cached and cached[0] > time.time():
            return {**cached[1], "valid": True}
        try:
            account = SetupApi._github_account(token)
        except http.HttpError as exc:
            return {"valid": False, "error": "GitHub rejected the stored token (expired or revoked)." if exc.status == 401 else str(exc)[:200]}
        except Exception as exc:  # noqa: BLE001 - offline, DNS
            return {"valid": False, "error": f"Couldn't reach GitHub: {exc}"[:200]}
        SetupApi._account_cache[token] = (time.time() + 300, account)
        return {**account, "valid": True}

    @staticmethod
    def _list_accounts(region: str, projects=()) -> dict:
        """The connected GitHub accounts, the default one first. Logins only; tokens stay in AWS."""
        client = SetupApi._secrets_client(region)
        base = SetupApi._account_secret_id()
        prefix = base + "/"
        try:
            pages = client.get_paginator("list_secrets").paginate(Filters=[{"Key": "name", "Values": [prefix]}])
            logins = sorted({s["Name"][len(prefix):] for page in pages for s in page["SecretList"]
                             if s["Name"].startswith(prefix) and "DeletedDate" not in s}, key=str.lower)
        except (ClientError, BotoCoreError) as exc:
            raise RuntimeError(f"Couldn't list the GitHub accounts: {_aws_message(exc)}") from None
        recent = [login for login, until in SetupApi._just_added.items() if until > time.time()]
        logins = sorted({*logins, *(r for r in recent if r.lower() not in {x.lower() for x in logins})}, key=str.lower)
        default_token = SetupApi._read_token(client, base)
        rows = []
        for login in logins:
            token = SetupApi._read_token(client, prefix + login)
            if token:
                rows.append({"kind": "", "scopes": [], **SetupApi._whose(token), "login": login, "default": token == default_token})
        if default_token and not any(row["default"] for row in rows):
            # The default token has no secret of its own: stored before accounts had names, or its
            # account's own secret holds a different token. GitHub says whose it is.
            owner = SetupApi._whose(default_token)
            same = next((row for row in rows if row["login"].lower() == owner.get("login", "").lower()), None)
            if same:
                same["default"] = True
            else:
                rows.append({"login": "", "kind": "", "scopes": [], **owner, "default": True})
        in_use = collections.Counter(p.get("github_secret_id") or "" for p in projects)
        for row in rows:
            row["projects"] = in_use[prefix + row["login"]] + (in_use[""] if row["default"] else 0)
        rows.sort(key=lambda row: (not row["default"], row["login"].lower()))
        default = next((row for row in rows if row["default"]), None)
        return {"default": default["login"] if default else "", "error": (default or {}).get("error", ""), "accounts": rows}

    @staticmethod
    def _add_account(region: str, token: str) -> dict:
        """Check a token with GitHub and store it as a connected account. The first one becomes
        the default; adding an account that's already connected replaces its token."""
        token, account = SetupApi._checked_github_token(token)
        client = SetupApi._secrets_client(region)
        base, named = SetupApi._account_secret_id(), SetupApi._account_secret_id(account["login"])
        default_token = SetupApi._read_token(client, base)
        if default_token is None:
            is_default = True
        elif (current := SetupApi._read_token(client, named)) is not None:
            is_default = current == default_token
        else:
            # Also the default when the default token is this account's, or no longer works at all.
            owner = SetupApi._whose(default_token)
            is_default = not owner["valid"] or owner["login"].lower() == account["login"].lower()
        SetupApi._store_secret(client, named, token,
                               f"GitHub token for {account['login']}, used by AWS Software Factory projects connected through that account")
        if is_default:
            SetupApi._store_secret(client, base, token,
                                   "GitHub token AWS Software Factory uses by default to clone, push and open pull requests")
        secrets.get.cache_clear()
        SetupApi._just_added[account["login"]] = time.time() + 600
        return {**account, "default": is_default}

    @staticmethod
    def _set_default_account(region: str, login: str, projects=(), pin=None) -> None:
        """Make a connected account the default for new projects. Projects that were on the
        previous default stay on it: `pin(project_id, secret_id)` records that for each."""
        client = SetupApi._secrets_client(region)
        base = SetupApi._account_secret_id()
        token = SetupApi._read_token(client, SetupApi._account_secret_id(SetupApi._login(login)))
        if token is None:
            raise ValueError(f"The GitHub account '{login}' isn't connected. Add its token first.")
        previous = SetupApi._read_token(client, base)
        if previous == token:
            return
        following = [p for p in projects if not p.get("github_secret_id")]
        if previous and following and pin:
            was = SetupApi._list_accounts(region)["default"]
            if was:      # unknown when GitHub rejects the old token; those projects move to the new default
                keep = SetupApi._account_secret_id(was)
                if SetupApi._read_token(client, keep) is None:
                    SetupApi._store_secret(client, keep, previous, f"GitHub token for {was}, used by AWS Software Factory "
                                                                   "projects connected through that account")
                for project in following:
                    pin(project["id"], keep)
        SetupApi._store_secret(client, base, token,
                               "GitHub token AWS Software Factory uses by default to clone, push and open pull requests")
        secrets.get.cache_clear()

    @staticmethod
    def _remove_account(region: str, login: str, projects=()) -> None:
        """Forget a connected account and delete its token from AWS."""
        login = SetupApi._login(login)
        secret_id = SetupApi._account_secret_id(login)
        if any(row["default"] and row["login"].lower() == login.lower() for row in SetupApi._list_accounts(region)["accounts"]):
            raise ValueError(f"{login} is the default GitHub account. Make another account the default first.")
        using = sorted(p["id"] for p in projects if p.get("github_secret_id") == secret_id)
        if using:
            raise RuntimeError(f"{login} is still used by {', '.join(using)}. Move those projects to another account first.")
        try:
            SetupApi._secrets_client(region).delete_secret(SecretId=secret_id, ForceDeleteWithoutRecovery=True)
        except ClientError as exc:
            if exc.response["Error"]["Code"] != "ResourceNotFoundException":
                raise RuntimeError(f"Couldn't remove the account: {_aws_message(exc)}") from None
        SetupApi._just_added.pop(login, None)
        secrets.get.cache_clear()

    @staticmethod
    def _login(login: str) -> str:
        login = str(login or "").strip()
        if not re.fullmatch(r"[A-Za-z0-9-]{1,39}", login):
            raise ValueError("That isn't a GitHub account name.")
        return login

    def _github_region(self) -> str:
        return self._config().get("region") or "us-west-2"

    def _github_projects(self, strict: bool = False) -> list:
        """The factory's projects, for what each account is used by. Setup runs before the
        factory exists, so no factory means no projects; `strict` raises on any other failure."""
        factory = getattr(self, "_factory", None)
        if not factory:
            return []
        try:
            factory()
            return store.list_projects()
        except Exception as exc:  # noqa: BLE001
            if strict and "isn't deployed" not in str(exc):
                raise
            return []

    def setup_github_accounts(self) -> dict:
        """The GitHub accounts stored in this AWS account: whose each token is, whether it
        still works, which is the default, and how many projects use it."""
        return self._list_accounts(self._github_region(), self._github_projects())

    def setup_add_github_account(self, token: str) -> dict:
        """Check a token with GitHub and store it. Returns the account and the new list."""
        added = self._add_account(self._github_region(), token)
        return {"added": added, **self.setup_github_accounts()}

    def setup_default_github_account(self, login: str) -> dict:
        """Make an account the default for new projects; existing projects keep theirs."""
        self._set_default_account(self._github_region(), login, self._github_projects(strict=True),
                                  lambda project_id, secret_id: store.update_project(project_id, github_secret_id=secret_id))
        return self.setup_github_accounts()

    def setup_remove_github_account(self, login: str) -> dict:
        self._remove_account(self._github_region(), login, self._github_projects(strict=True))
        return self.setup_github_accounts()

    # ---- deploy ------------------------------------------------------------
    #
    # The deploy is a process of its own, not of the app: its output goes to a log file and its
    # record to a state file, both in the app's state directory (deploy_files()), so quitting the
    # app neither stops it nor loses it. `_setup_run` is this app session's view of it; a session
    # that has none picks the deploy up from the state file (_setup_resume).

    def setup_deploy(self, options: dict | None = None) -> dict:
        """Run deploy/deploy.sh against the chosen account in the background.
        Poll setup_deploy_status() for progress."""
        options = options or {}
        config = self._config()
        with self._setup_lock:
            run = self._setup_resume()      # one an earlier app session started counts too
            if run and run["running"]:
                raise RuntimeError("A deploy is already running.")
            script = Path(os.environ.get("CLOUDAGENT_DEPLOY_SCRIPT") or DEPLOY_SCRIPT)
            if not script.exists():
                raise RuntimeError(f"The deploy script is missing ({script}).")
            email = str(options.get("alarm_email") or "").strip()
            if email and not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", email):
                raise ValueError("That doesn't look like an email address.")
            model_id = str(options.get("model_id") or "").strip() or model_for_region(config.get("region") or "us-west-2")
            self._save_config(alarm_email=email, model_id=model_id)
            env = {**os.environ, "PATH": tool_path(), "AWS_REGION": config["region"], "AWS_DEFAULT_REGION": config["region"],
                   "CLOUDAGENT_SKIP_DOTENV": "1", "BEDROCK_MODEL_ID": model_id, "FACTORY_ALARM_EMAIL": email,
                   "GITHUB_TOKEN_SECRET_ID": TOKEN_SECRET_ID, "AWS_PAGER": "", "BUILDKIT_PROGRESS": "plain"}
            if config.get("profile"):
                env["AWS_PROFILE"] = config["profile"]
            else:
                env.pop("AWS_PROFILE", None)
            _, log_file, exit_file = deploy_files()
            log_file.parent.mkdir(parents=True, exist_ok=True)
            exit_file.unlink(missing_ok=True)                      # the previous deploy's
            name = DEPLOY_NAME + uuid.uuid4().hex
            # Nothing of the deploy's is a pipe to the app, so it carries on when the app quits.
            with open(log_file, "wb") as log:
                proc = subprocess.Popen(["bash", "-c", DEPLOY_WRAPPER, name, str(script), str(exit_file)],
                                        cwd=str(script.parent.parent), env=env, stdin=subprocess.DEVNULL, stdout=log,
                                        stderr=subprocess.STDOUT, start_new_session=True)
            run = self._setup_new_run({"pid": proc.pid, "name": name, "started": time.time(), "region": config["region"],
                                       "account": config.get("account", ""), "log": str(log_file)}, proc)
            SetupApi._setup_run = run
            self._setup_record(run)
        threading.Thread(target=self._setup_follow, args=(run,), daemon=True).start()
        return self.setup_deploy_status()

    @staticmethod
    def _setup_new_run(state: dict, proc: subprocess.Popen | None = None) -> dict:
        """This session's view of a deploy: `state` is what its state file holds, and `proc` the
        process when this session started it (a deploy from an earlier session is known by its id)."""
        _, log_file, exit_file = deploy_files()
        return {"proc": proc, "pid": int(state["pid"]), "name": str(state["name"]), "started": float(state["started"]),
                "region": str(state.get("region") or ""), "account": str(state.get("account") or ""),
                "log": Path(state.get("log") or log_file), "exit": exit_file,
                "cancelled": bool(state.get("cancelled")), "settled": bool(state.get("settled")), "seen": bool(state.get("seen")),
                "running": True, "ok": None, "error": None, "lines": [], "stage": "account", "finished": None,
                "runtime_arn": None, "dropped": 0, "reader": None, "partial": b""}

    def _setup_record(self, run: dict) -> None:
        """Write the deploy's state file: what a later app session needs to pick this deploy up."""
        with self._setup_lock:
            if SetupApi._setup_run is not run:
                return
            state = {"pid": run["pid"], "name": run["name"], "started": run["started"], "region": run["region"],
                     "account": run["account"], "log": str(run["log"]), "cancelled": run["cancelled"],
                     "settled": run["settled"], "seen": run["seen"]}
            state_file = deploy_files()[0]
            try:
                tmp = state_file.with_suffix(".tmp")
                tmp.write_text(json.dumps(state, indent=2))
                tmp.replace(state_file)
            except OSError:
                pass        # the deploy itself is unaffected; only a later session would miss it

    def _setup_resume(self) -> dict | None:
        """The deploy this app session knows of. When it knows of none, the one an earlier
        session recorded: still running, it is followed from here on; ended, how it went is
        settled now. One whose outcome has already been shown is history, and isn't picked up."""
        with self._setup_lock:
            run = SetupApi._setup_run
            if run:
                return run
            state_file, _, exit_file = deploy_files()
            try:
                run = self._setup_new_run(json.loads(state_file.read_text()))
            except (OSError, ValueError, KeyError, TypeError, AttributeError):
                return None
            # The id on record is only the deploy's while that process is still the deploy.
            running = not exit_file.exists() and _is_deploy(run["pid"], run["name"])
            if run["seen"] and not running:
                return None
            SetupApi._setup_run = run
            if running:
                self._setup_read(run)       # where it has got to, before anyone is told it is running
                threading.Thread(target=self._setup_follow, args=(run,), daemon=True).start()
            else:
                self._setup_follow(run)     # nothing to wait for: read the log and settle it
            return run

    @staticmethod
    def _setup_alive(run: dict) -> bool:
        """Whether the deploy's process is still there. Never true of another process that has
        since been given the same id."""
        proc = run["proc"]
        return proc.poll() is None if proc else _is_deploy(run["pid"], run["name"])

    def _setup_follow(self, run: dict) -> None:
        """Read the deploy's log as it grows until its process has ended, then settle how it went."""
        asked = 0.0
        try:
            while True:
                if SetupApi._setup_run is not run:
                    return                  # no longer the deploy this session is following
                ended = run["exit"].exists()
                # A process this session started is asked about with a poll(); another one by
                # looking it up, which costs more, so once a second.
                if not ended and (run["proc"] or time.monotonic() - asked >= 1):
                    ended, asked = not self._setup_alive(run), time.monotonic()
                grew = self._setup_read(run)        # after asking, so everything written before the end is read
                if ended:
                    break
                if not grew:
                    time.sleep(0.1)
        finally:
            if run["reader"]:
                run["reader"].close()
        last = run["partial"].rstrip(b"\r")         # a last line with no newline after it
        if last:
            self._setup_line(run, last.decode(errors="replace"))
        self._setup_finish(run)

    def _setup_read(self, run: dict) -> bool:
        """Take in the lines the log has gained since it was last read; whether there was anything."""
        try:
            if not run["reader"]:
                run["reader"] = open(run["log"], "rb")
            chunk = run["reader"].read()
        except OSError:
            return False
        *lines, run["partial"] = _LINE_END.split(run["partial"] + chunk)
        for line in lines:
            self._setup_line(run, line.decode(errors="replace"))
        return bool(chunk)

    @staticmethod
    def _setup_line(run: dict, line: str) -> None:
        run["lines"].append(line)
        if len(run["lines"]) > MAX_LOG_LINES:
            run["dropped"] += len(run["lines"]) - MAX_LOG_LINES
            del run["lines"][:-MAX_LOG_LINES]
        for key, _, pattern in STAGES:
            if pattern.search(line):
                run["stage"] = key
        match = re.match(r"^agentRuntimeArn: (arn:aws:bedrock-agentcore:\S+)", line)
        if match:
            run["runtime_arn"] = match.group(1)

    def _setup_finish(self, run: dict) -> None:
        """The deploy's process has ended: work out how it went, and after a success save what
        it deployed. The same whether it ended under this session's eyes or while no app was open."""
        if run["proc"]:
            try:
                run["proc"].wait(timeout=10)        # it has written its exit code and is on its way out
            except subprocess.TimeoutExpired:
                pass
        try:
            code = int(run["exit"].read_text().strip())
        except (OSError, ValueError):
            code = None                             # it never got to write one: it was killed, or the machine went down
        try:    # When it ended, which for a deploy that ended with no app open is not now.
            ended_at = (run["exit"] if code is not None else run["log"]).stat().st_mtime
        except OSError:
            ended_at = time.time()
        run["finished"] = max(ended_at, run["started"])
        if code == 0 and run["runtime_arn"]:
            if not run["settled"]:                  # once, not again each time an unseen outcome is read
                self._save_config(arn=run["runtime_arn"])
                from desktop.factory_api import FactoryApi
                with FactoryApi._factory_state_lock:
                    FactoryApi._factory_stack = None
                # The model just deployed becomes the saved default, which is what runs read from now on.
                try:
                    if getattr(self, "_factory", None) and self._config().get("model_id"):
                        self._factory()
                        store.set_default_model(self._config()["model_id"])
                except Exception as exc:  # noqa: BLE001 - the deploy itself succeeded; agents fall back to the deployed model
                    run["lines"].append(f"(couldn't save the default model in the factory's settings: {exc})")
            run["ok"] = True
        else:
            run["ok"] = False
            label = self._stage_label(run["stage"])
            label = label[:1].lower() + label[1:]
            if run["cancelled"]:
                run["error"] = "Deploy cancelled. Anything already created stays in the account; deploying again picks up where it left off."
            elif code is None:
                run["error"] = (f"The deploy was interrupted while {label}: its process ended without finishing, as it does when "
                                "this machine restarts. Anything already created stays in the account; deploying again picks up "
                                "where it left off.")
            else:
                tail = [text for text in run["lines"][-40:] if text.strip()]
                problem = next((text for text in reversed(tail) if re.search(r"error|denied|not authorized|failed|invalid", text, re.I)), tail[-1] if tail else "")
                run["error"] = f"The deploy stopped while {label}: {problem.strip()[:400]}"
        run["settled"] = True
        self._setup_record(run)
        run["running"] = False

    @staticmethod
    def _stage_label(key: str) -> str:
        return next((label for k, label, _ in STAGES if k == key), key)

    def setup_deploy_status(self, since: int = 0) -> dict:
        """Progress of the current (or last) deploy; `since` is how many log
        lines the caller already has. `unseen` says it has ended and the wizard
        hasn't yet shown how (setup_deploy_seen)."""
        run = self._setup_resume()
        stages = [{"key": key, "label": label} for key, label, _ in STAGES if key != "ready"]
        if not run:
            return {"started": False, "running": False, "stages": stages}
        return {
            "started": True, "running": run["running"], "ok": run["ok"], "error": run["error"], "stage": run["stage"],
            "stages": stages, "elapsed": round((run["finished"] or time.time()) - run["started"]),
            "lines": run["lines"][max(0, since - run["dropped"]):], "total_lines": run["dropped"] + len(run["lines"]),
            "runtime_arn": run["runtime_arn"], "unseen": not run["running"] and not run["seen"],
            "account": run["account"], "region": run["region"],
        }

    def setup_deploy_seen(self) -> None:
        """The wizard has shown how the last deploy ended, so a later app session needn't."""
        with self._setup_lock:
            run = SetupApi._setup_run
            if run and not run["running"] and not run["seen"]:
                run["seen"] = True
                self._setup_record(run)

    def setup_cancel_deploy(self) -> None:
        with self._setup_lock:
            run = self._setup_resume()
            if not run or not run["running"]:
                return
            run["cancelled"] = True
            self._setup_record(run)             # a later app session should know why it stopped, too
            # Signal the deploy and nothing else: a process id on record may by now belong to another process.
            if not self._setup_alive(run):
                return
            try:
                os.killpg(os.getpgid(run["pid"]), signal.SIGTERM)
            except (ProcessLookupError, PermissionError):
                pass
