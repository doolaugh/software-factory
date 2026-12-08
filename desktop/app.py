"""AWS Software Factory desktop app: a native window (pywebview) over the same runtime
calls the CLI makes.

The UI lives in desktop/ui/. JavaScript calls the methods on `Api` (each call
runs on its own thread and resolves a Promise); streamed agent events are
pushed back with `window.cloudagent.onEvent(...)`.

Local state, shared with the CLI:
    ~/.cloudagent/sessions.json          session records (cli/sessions.py)
    ~/.cloudagent/config.json            AWS profile + region, runtime ARN (written by the setup wizard)
    ~/.cloudagent/deploy.{json,log,exit} the last deploy from the setup wizard: its record, output and exit code
    ~/.cloudagent/transcripts/<id>.json  conversation history per session
    ~/.cloudagent/runs/<id>.json         terminal command history per session
    ~/.cloudagent/previews/<id>/         web app screenshots per session (+ index.json)

The Factory side of the app (desktop/factory_api.py) keeps nothing locally:
it reads and steers the deployed factory's DynamoDB table.
"""

import base64
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import uuid
import webbrowser
from pathlib import Path
from urllib.parse import urlsplit

import boto3
import webview

from cli import runtime, sessions
from desktop import notifier
from desktop.assistant_api import AssistantApi
from desktop.factory_api import FactoryApi
from desktop.setup_api import SetupApi, apply_aws

UI_DIR = Path(__file__).parent / "ui"
CONFIG_FILE = sessions.STATE_DIR / "config.json"
TRANSCRIPT_DIR = sessions.STATE_DIR / "transcripts"
RUNS_DIR = sessions.STATE_DIR / "runs"
PREVIEWS_DIR = sessions.STATE_DIR / "previews"
MAX_SAVED_PREVIEWS = 60
MAX_SAVED_RUNS = 50
MAX_SAVED_RUN_CHARS = 300_000  # per run; the live view gets everything the agent sends

# Matches the runtime's idleRuntimeSessionTimeout (deploy/create_runtime.py).
# After this long without activity AgentCore shuts the session's microVM down.
IDLE_TIMEOUT_SECONDS = int(os.environ.get("IDLE_TIMEOUT_SECONDS", "900"))
PR_URL = re.compile(r"https://github\.com/[^\s/]+/[^\s/]+/pull/\d+")
# A page served from this Mac, on any port and path: what open_url opens besides https:// pages. The host ends at the
# port, the path or the end, so that http://localhost.example.com and http://localhost@example.com are not it.
LOCAL_PAGE = re.compile(r"http://(localhost|127\.0\.0\.1)(:\d+)?([/?#]\S*)?")


def _read_json(path: Path, default):
    try:
        return json.loads(path.read_text())
    except (FileNotFoundError, json.JSONDecodeError):
        return default


def _write_json(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=2))
    tmp.replace(path)


def _slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")[:32].strip("-") or "task"


class Transcript:
    """A session's conversation, stored as a flat event list. Consecutive text
    deltas are merged so the file holds whole paragraphs, not tokens.

    While a turn is streaming, the UI may load a snapshot mid-stream. Every
    add() bumps `seq`, and live events carry (run, seq), so the UI can drop
    live events that its snapshot already includes."""

    _runs = 0

    def __init__(self, session_id: str):
        self.path = TRANSCRIPT_DIR / f"{session_id}.json"
        self.events = _read_json(self.path, [])
        self.lock = threading.Lock()
        self.seq = 0
        Transcript._runs += 1
        self.run = Transcript._runs

    def add(self, event: dict) -> int:
        if event.get("type") == "text" and self.events and self.events[-1].get("type") == "text":
            self.events[-1]["text"] += event.get("text", "")
        else:
            self.events.append(dict(event))
        self.seq += 1
        return self.seq

    def snapshot(self) -> tuple[list, int]:
        with self.lock:
            return [dict(e) for e in self.events], self.seq

    def save(self) -> None:
        _write_json(self.path, self.events)


class Api(FactoryApi, SetupApi, AssistantApi):
    def __init__(self):
        saved = _read_json(CONFIG_FILE, {})
        if "profile" in saved:   # the account chosen in the setup wizard; otherwise leave the environment alone
            apply_aws(saved.get("profile", ""), saved.get("region") or os.environ.get("AWS_REGION", "us-west-2"))
        self._window = None
        self._busy: set[str] = set()
        self._live: dict[str, Transcript] = {}  # transcripts of turns currently streaming
        self._pending: dict[str, tuple[dict, dict]] = {}  # created by start_task, not yet running
        self._exec: dict[str, dict] = {}  # session name -> the terminal command currently running
        self._lock = threading.Lock()
        try:
            self._setup_resume()   # a deploy that was still running, or ended unseen, when the app last quit
        except Exception:  # noqa: BLE001 - the app opens regardless; setup looks again when it is opened
            pass

        def expire_history() -> None:   # archived Assistant conversations past their days, if the rule is on
            try:
                self._assistant_expire_history()
            except Exception:  # noqa: BLE001 - the app opens regardless; the check runs again at the next start
                pass

        threading.Thread(target=expire_history, daemon=True).start()

    # ---- config -----------------------------------------------------------

    def _config(self) -> dict:
        config = _read_json(CONFIG_FILE, {})
        config.setdefault("arn", os.environ.get("CLOUDAGENT_ARN", ""))
        config.setdefault("region", os.environ.get("AWS_REGION", "us-west-2"))
        return config

    def get_settings(self) -> dict:
        return self._config()

    def save_settings(self, arn: str, region: str) -> dict:
        arn, region = arn.strip(), region.strip()
        if arn and not arn.startswith("arn:aws:bedrock-agentcore:"):
            raise ValueError("That doesn't look like an AgentCore runtime ARN (arn:aws:bedrock-agentcore:...)")
        config = {**_read_json(CONFIG_FILE, {}), "arn": arn, "region": region or "us-west-2"}
        _write_json(CONFIG_FILE, config)
        return self._config()

    def save_ui_pref(self, key: str, value) -> None:
        """Remember a UI preference (e.g. background motion) across launches."""
        config = _read_json(CONFIG_FILE, {})
        config.setdefault("ui", {})[key] = value
        _write_json(CONFIG_FILE, config)

    def check_connection(self) -> dict:
        """Confirm AWS credentials work and the configured runtime is reachable."""
        config = self._config()
        identity = boto3.client("sts", region_name=config["region"]).get_caller_identity()
        result = {"account": identity["Account"], "arn": identity["Arn"], "runtime": None}
        if config["arn"]:
            runtime_id = config["arn"].rsplit("/", 1)[-1]
            info = boto3.client("bedrock-agentcore-control", region_name=config["region"]).get_agent_runtime(
                agentRuntimeId=runtime_id
            )
            result["runtime"] = {
                "status": info.get("status"),
                "platformVersion": info.get("platformVersion"),
                "version": info.get("agentRuntimeVersion"),
            }
        return result

    # ---- sessions -----------------------------------------------------------

    def _view(self, name: str, record: dict) -> dict:
        last_active = record.get("last_active") or record.get("created_at") or 0
        if name in self._busy:
            status = "running"
        elif name in self._exec:
            status = "idle"  # a live command keeps the sandbox awake
        elif record.get("stopped") or (last_active and time.time() - last_active > IDLE_TIMEOUT_SECONDS):
            status = "ended"
        elif not last_active:
            status = "unknown"  # started from an older CLI that didn't record timestamps
        else:
            status = "idle"
        return {
            "name": name,
            "repo": record.get("repo", ""),
            "base_branch": record.get("base_branch", "main"),
            "task": record.get("task", name),
            "branch": record.get("branch"),
            "pr_url": record.get("pr_url"),
            "created_at": record.get("created_at"),
            "last_active": last_active or None,
            "status": status,
            "idle_timeout": IDLE_TIMEOUT_SECONDS,
            "exec_running": name in self._exec,
        }

    def list_sessions(self) -> list[dict]:
        state = sessions.load()
        views = [self._view(name, rec) for name, rec in state.items()]
        return sorted(views, key=lambda v: v["last_active"] or 0, reverse=True)

    def get_session(self, name: str) -> dict:
        state = sessions.load()
        if name not in state:
            raise KeyError(f"no session named '{name}'")
        view = self._view(name, state[name])
        live = self._live.get(name)
        if live:
            view["events"], view["seq"] = live.snapshot()
            view["run"] = live.run
        else:
            view["events"] = Transcript(state[name]["session_id"]).events
        return view

    def recent_repos(self) -> list[str]:
        repos = []
        for view in self.list_sessions():
            if view["repo"] and view["repo"] not in repos:
                repos.append(view["repo"])
        return repos[:10]

    def _update(self, name: str, **fields) -> None:
        with self._lock:
            state = sessions.load()
            if name in state:
                state[name].update(fields)
                sessions.save(state)

    # ---- actions ------------------------------------------------------------

    def start_task(self, repo: str, base_branch: str, task: str) -> dict:
        """Create the session record. The UI then opens it and calls
        run_pending(), so it's listening before the first event arrives."""
        config = self._config()
        if not config["arn"]:
            raise ValueError("Set your runtime ARN in Settings first.")
        repo, task = repo.strip(), task.strip()
        if not re.match(r"^https://github\.com/[^/\s]+/[^/\s]+?(\.git)?/?$", repo):
            raise ValueError("Repository must be a GitHub URL like https://github.com/owner/repo")
        if not task:
            raise ValueError("Describe the task for the agent.")
        base_branch = base_branch.strip() or "main"

        with self._lock:
            state = sessions.load()
            name = base = _slug(task)
            n = 2
            while name in state:
                name, n = f"{base}-{n}", n + 1
            now = time.time()
            state[name] = {
                "session_id": runtime.new_session_id(),
                "arn": config["arn"],
                "region": config["region"],
                "repo": repo.rstrip("/"),
                "base_branch": base_branch,
                "task": task,
                "created_at": now,
                "last_active": now,
            }
            sessions.save(state)

        payload = {"prompt": task, "repo_url": repo.rstrip("/"), "base_branch": base_branch}
        self._pending[name] = (payload, {"type": "user", "text": task, "kind": "task"})
        return self.get_session(name)

    def run_pending(self, name: str) -> None:
        payload, user_event = self._pending.pop(name)
        self._run(name, payload, user_event)

    def send_message(self, name: str, text: str) -> None:
        text = text.strip()
        if not text:
            raise ValueError("Message is empty.")
        self._run(name, {"prompt": text}, {"type": "user", "text": text, "kind": "followup"})

    def open_pr(self, name: str, note: str = "") -> None:
        note = note.strip()
        label = "Open a pull request" + (f" — {note}" if note else "")
        self._run(name, {"action": "open_pr", "prompt": note}, {"type": "user", "text": label, "kind": "pr"})

    def get_diff(self, name: str) -> dict:
        record = sessions.load()[name]
        for event in runtime.events(record["arn"], record["region"], record["session_id"], {"action": "diff"}):
            if event.get("type") == "diff":
                self._update(name, last_active=time.time(), branch=event.get("branch"))
                return event
            if event.get("type") == "error":
                raise RuntimeError(event.get("message", "failed to load changes"))
        raise RuntimeError("The agent didn't return any changes.")

    def stop_session(self, name: str) -> None:
        record = sessions.load()[name]
        try:
            runtime.stop(record["arn"], record["region"], record["session_id"])
        except Exception as exc:  # noqa: BLE001 - an already-expired session is fine to mark stopped
            if "ResourceNotFound" not in type(exc).__name__ and "not found" not in str(exc).lower():
                raise
        self._update(name, stopped=True)

    def delete_session(self, name: str) -> None:
        with self._lock:
            state = sessions.load()
            record = state.pop(name, None)
            sessions.save(state)
        if record:
            (TRANSCRIPT_DIR / f"{record['session_id']}.json").unlink(missing_ok=True)
            (RUNS_DIR / f"{record['session_id']}.json").unlink(missing_ok=True)
            shutil.rmtree(PREVIEWS_DIR / record["session_id"], ignore_errors=True)

    def notify(self, title: str, body: str = "", about: dict | None = None) -> None:
        """A macOS notification, for when something starts waiting for the person
        while the app is in the background. Off with the "notifications" preference.
        `about` ({"project", "item_id"}) is what to open if the person clicks it."""
        if sys.platform != "darwin" or (self._config().get("ui") or {}).get("notifications") == "off":
            return
        if notifier.post(f"{title}", body, about if isinstance(about, dict) else None):
            return
        # The helper couldn't be built on this Mac. This still tells the person, but macOS files it under Script Editor.
        text = lambda value: json.dumps(" ".join(str(value or "").split())[:180])  # noqa: E731 - quoted for AppleScript
        try:
            subprocess.Popen(["osascript", "-e", f"display notification {text(body)} with title \"AWS Software Factory\" "
                                                 f"subtitle {text(title)}"],
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except OSError:
            pass

    def notification_clicked(self) -> dict | None:
        """What the last notification was about, once, if the person clicked it. The window asks when it comes forward."""
        return notifier.clicked()

    def open_url(self, url: str) -> None:
        """Open a web page in the person's browser: any https:// page, or one served from this Mac. Anything else
        (plain http to another host, file:, javascript:, ...) is ignored."""
        if isinstance(url, str) and (url.startswith("https://") or LOCAL_PAGE.fullmatch(url)):
            webbrowser.open(url)

    # ---- streaming ------------------------------------------------------------

    def _emit(self, name: str, event: dict, meta: dict | None = None) -> None:
        if self._window:
            self._window.evaluate_js(
                f"window.cloudagent && window.cloudagent.onEvent({json.dumps(name)}, {json.dumps(event)}, {json.dumps(meta)})"
            )

    def _record(self, name: str, transcript: Transcript, event: dict) -> None:
        """Append to the transcript and push to the UI atomically w.r.t. snapshots."""
        with transcript.lock:
            seq = transcript.add(event)
            self._emit(name, event, {"run": transcript.run, "seq": seq})

    def _run(self, name: str, payload: dict, user_event: dict) -> None:
        with self._lock:
            if name in self._busy:
                raise RuntimeError("The agent is still working on this session.")
            if name in self._exec:
                raise RuntimeError("A command is still running in the Terminal tab. Stop it or wait for it to finish.")
            record = sessions.load().get(name)
            if record is None:
                raise KeyError(f"no session named '{name}'")
            self._busy.add(name)
            transcript = Transcript(record["session_id"])
            self._live[name] = transcript

        self._update(name, last_active=time.time(), stopped=False)
        self._emit(name, {"type": "session", "status": "running"})
        self._record(name, transcript, {**user_event, "ts": time.time()})
        transcript.save()

        threading.Thread(target=self._stream, args=(name, record, payload, transcript), daemon=True).start()

    def _stream(self, name: str, record: dict, payload: dict, transcript: Transcript) -> None:
        started = time.time()
        saw_done = False
        try:
            for event in runtime.events(record["arn"], record["region"], record["session_id"], payload):
                kind = event.get("type")
                if kind == "heartbeat":
                    continue
                if kind == "tool_result":
                    match = PR_URL.search(event.get("output", ""))
                    if match and event.get("status") == "success":
                        self._update(name, pr_url=match.group(0))
                        self._emit(name, {"type": "session", "pr_url": match.group(0)})
                elif kind == "error" and "must include 'repo_url'" in event.get("message", ""):
                    event = {
                        "type": "error",
                        "message": "This sandbox has shut down (sessions end after "
                        f"{IDLE_TIMEOUT_SECONDS // 60} minutes idle), so its checkout is gone. Start a new task to continue.",
                    }
                    self._update(name, stopped=True)
                elif kind == "preview":
                    # Keep the image out of the transcript; the UI loads it on demand.
                    event = {"type": "preview", **self._save_preview(name, event)}
                elif kind == "done":
                    saw_done = True
                    event = {**event, "duration": round(time.time() - started, 1)}
                    if event.get("branch"):
                        self._update(name, branch=event["branch"])
                self._record(name, transcript, event)
                if kind != "text":
                    transcript.save()
        except Exception as exc:  # noqa: BLE001 - show any AWS/network failure in the conversation
            self._record(name, transcript, {"type": "error", "message": f"{type(exc).__name__}: {exc}"})
        finally:
            if not saw_done:
                self._record(name, transcript, {"type": "done", "duration": round(time.time() - started, 1)})
            transcript.save()
            with self._lock:
                self._busy.discard(name)
                self._live.pop(name, None)
            self._update(name, last_active=time.time())
            state = sessions.load()
            if name in state:
                self._emit(name, {"type": "session", **self._view(name, state[name])})

    # ---- preview --------------------------------------------------------------
    # The sandbox runs the repo's web app in the background and screenshots it
    # (agent/preview.py). Screenshots - the agent's and the user's - are saved
    # under PREVIEWS_DIR/<session_id>/ with an index of their metadata.

    def _previews_dir(self, name: str) -> Path:
        return PREVIEWS_DIR / sessions.load()[name]["session_id"]

    def _save_preview(self, name: str, event: dict) -> dict:
        folder = self._previews_dir(name)
        folder.mkdir(parents=True, exist_ok=True)
        shot = {k: v for k, v in event.items() if k not in ("type", "image")}
        shot["id"] = uuid.uuid4().hex[:10]
        (folder / f"{shot['id']}.jpg").write_bytes(base64.b64decode(event.get("image", "")))
        with self._lock:
            index = _read_json(folder / "index.json", [])
            index.append(shot)
            for old in index[:-MAX_SAVED_PREVIEWS]:
                (folder / f"{old['id']}.jpg").unlink(missing_ok=True)
            _write_json(folder / "index.json", index[-MAX_SAVED_PREVIEWS:])
        return shot

    def _preview_call(self, name: str, payload: dict, want: str) -> dict:
        """Invoke one preview action and return its `want` event."""
        record = sessions.load().get(name)
        if record is None:
            raise KeyError(f"no session named '{name}'")
        if self._view(name, record)["status"] == "ended":
            raise RuntimeError("This sandbox has shut down, so there's no app to preview.")
        for event in runtime.events(record["arn"], record["region"], record["session_id"], payload):
            if event.get("type") == want:
                self._update(name, last_active=time.time())
                return event
            if event.get("type") == "error":
                msg = event.get("message", "preview failed")
                if "no repo checked out" in msg:
                    self._update(name, stopped=True)
                    msg = "This sandbox has shut down, so there's no app to preview."
                raise RuntimeError(msg)
        raise RuntimeError("The sandbox didn't respond.")

    def get_previews(self, name: str) -> list[dict]:
        return _read_json(self._previews_dir(name) / "index.json", [])

    def get_preview_image(self, name: str, shot_id: str) -> str:
        if not re.fullmatch(r"[0-9a-f]{10}", shot_id):
            raise ValueError("bad screenshot id")
        data = (self._previews_dir(name) / f"{shot_id}.jpg").read_bytes()
        return "data:image/jpeg;base64," + base64.b64encode(data).decode()

    def preview_status(self, name: str) -> dict:
        return self._preview_call(name, {"action": "preview_status"}, "preview_status")

    def preview_start(self, name: str, command: str, port) -> dict:
        command = command.strip()
        if not command:
            raise ValueError("Enter the command that starts the app.")
        if not str(port).strip().isdigit():
            raise ValueError("Enter the port the app listens on.")
        if name in self._busy:
            raise RuntimeError("The agent is working. Start the app when it finishes.")
        return self._preview_call(name, {"action": "preview_start", "command": command, "port": int(port), "timeout": 300},
                                  "preview_status")

    def preview_stop(self, name: str) -> dict:
        return self._preview_call(name, {"action": "preview_stop"}, "preview_status")

    def preview_capture(self, name: str, path: str = "/", viewport: str = "desktop", full_page: bool = False) -> dict:
        event = self._preview_call(name, {"action": "preview", "path": path or "/", "viewport": viewport,
                                          "full_page": bool(full_page)}, "preview")
        return self._save_preview(name, event)

    # ---- terminal -------------------------------------------------------------
    # Runs are stored as {key, command, started, chunks: [[stream, text], ...],
    # code, duration, status, ...}. Live output events carry the chunk index `n`
    # so a UI that loaded get_runs() mid-command can skip chunks it already has.

    def _runs_path(self, name: str) -> Path:
        return RUNS_DIR / f"{sessions.load()[name]['session_id']}.json"

    def get_runs(self, name: str) -> list[dict]:
        runs = _read_json(self._runs_path(name), [])
        live = self._exec.get(name)
        if live:
            with live["lock"]:
                runs.append({**live["run"], "chunks": list(live["run"]["chunks"])})
        return runs

    def clear_runs(self, name: str) -> None:
        self._runs_path(name).unlink(missing_ok=True)

    def run_command(self, name: str, command: str, timeout: int = 600) -> str:
        command = command.strip()
        if not command:
            raise ValueError("Type a command to run.")
        with self._lock:
            record = sessions.load().get(name)
            if record is None:
                raise KeyError(f"no session named '{name}'")
            if name in self._busy:
                raise RuntimeError("The agent is working in the repo. Run your command when it finishes.")
            if name in self._exec:
                raise RuntimeError("A command is already running. Stop it first.")
            if self._view(name, record)["status"] == "ended":
                raise RuntimeError("This sandbox has shut down, so there's nothing to run commands in.")
            run = {"key": uuid.uuid4().hex[:10], "command": command, "started": time.time(), "chunks": [],
                   "code": None, "duration": None, "status": "running"}
            self._exec[name] = {"run": run, "exec_id": None, "cancel": False, "lock": threading.Lock()}

        self._update(name, last_active=time.time())
        self._emit(name, {"type": "term_start", **{k: run[k] for k in ("key", "command", "started")}})
        self._emit(name, {"type": "session", "exec_running": True})
        threading.Thread(target=self._stream_command, args=(name, record, timeout), daemon=True).start()
        return run["key"]

    def stop_command(self, name: str) -> None:
        live = self._exec.get(name)
        if not live:
            return
        live["cancel"] = True
        if live["exec_id"]:
            record = sessions.load()[name]
            try:
                for _ in runtime.events(record["arn"], record["region"], record["session_id"],
                                        {"action": "exec_kill", "id": live["exec_id"]}):
                    pass
            except Exception:  # noqa: BLE001 - closing our stream below still ends the command
                pass

    def _stream_command(self, name: str, record: dict, timeout: int) -> None:
        live = self._exec[name]
        run = live["run"]
        payload = {"action": "exec", "command": run["command"], "timeout": timeout}
        try:
            for event in runtime.events(record["arn"], record["region"], record["session_id"], payload):
                kind = event.get("type")
                if kind == "exec_start":
                    live["exec_id"] = event["id"]
                elif kind == "exec_output":
                    with live["lock"]:
                        run["chunks"].append([event.get("stream", "stdout"), event.get("text", "")])
                        n = len(run["chunks"]) - 1
                        self._emit(name, {"type": "term_output", "key": run["key"], "n": n,
                                          "stream": event.get("stream", "stdout"), "text": event.get("text", "")})
                elif kind == "exec_exit":
                    run.update(code=event.get("code"), duration=event.get("duration"), status="done",
                               timed_out=event.get("timed_out"), killed=event.get("killed"), truncated=event.get("truncated"))
                elif kind == "error":
                    msg = event.get("message", "command failed")
                    if "must include 'repo_url'" in msg or "no repo checked out" in msg:
                        msg = "This sandbox has shut down, so its checkout is gone."
                        self._update(name, stopped=True)
                    run.update(status="error", error=msg)
        except Exception as exc:  # noqa: BLE001 - surface AWS/network failures in the terminal
            run.update(status="error", error=f"{type(exc).__name__}: {exc}")
        finally:
            if run["status"] == "running":  # stream ended without an exit event
                run.update(status="error", error="Lost the connection to the sandbox before the command finished.")
            with self._lock:
                self._exec.pop(name, None)
            self._save_run(name, run)
            self._update(name, last_active=time.time())
            self._emit(name, {"type": "term_exit", **{k: v for k, v in run.items() if k != "chunks"}})
            state = sessions.load()
            if name in state:
                self._emit(name, {"type": "session", **self._view(name, state[name])})

    def _save_run(self, name: str, run: dict) -> None:
        merged, size = [], 0
        for stream, text in run["chunks"]:
            if size >= MAX_SAVED_RUN_CHARS:
                merged.append(["system", "\n[older output not saved - it was too long]\n"])
                break
            text = text[: MAX_SAVED_RUN_CHARS - size]
            size += len(text)
            if merged and merged[-1][0] == stream:
                merged[-1][1] += text
            else:
                merged.append([stream, text])
        path = self._runs_path(name)
        runs = _read_json(path, [])
        runs.append({**run, "chunks": merged})
        _write_json(path, runs[-MAX_SAVED_RUNS:])


def _page(url: str) -> tuple[str, str, str]:
    """What page a URL is, whatever its query and fragment."""
    parts = urlsplit(url)
    return parts.scheme.lower(), parts.netloc.lower(), parts.path


def keep_on_ui(window, open_url) -> None:
    """Keep the app's window on the app's own UI. The window has no back button and no address bar, so a page
    from anywhere else would leave the app unusable until it is quit.

    pywebview has no way to refuse a navigation (its macOS backend allows every one that is not a
    target="_blank" link), so this looks at what the window shows each time a page has loaded. The first page is
    the UI. Any other page after that is put back to the UI, and its URL is handed to `open_url`, which opens it
    in the person's browser if it is one the app opens. The UI catches clicks on links itself (app.js), so this
    is for whatever gets past that."""
    home: list[str] = []

    def loaded() -> None:
        url = window.get_current_url()
        if not url:
            return
        if not home:
            home.append(url)
        elif _page(url) != _page(home[0]):
            window.load_url(home[0])
            open_url(url)

    window.events.loaded += loaded


def main() -> None:
    api = Api()
    window = webview.create_window(
        "AWS Software Factory",
        url=str(UI_DIR / "index.html"),
        js_api=api,
        width=1280,
        height=840,
        min_size=(900, 600),
        background_color="#1d1611" if _prefers_dark() else "#fbf1e3",
    )
    api._window = window
    keep_on_ui(window, api.open_url)
    webview.start(debug=os.environ.get("CLOUDAGENT_DEBUG") == "1")


def _prefers_dark() -> bool:
    if sys.platform != "darwin":
        return False
    import subprocess

    out = subprocess.run(["defaults", "read", "-g", "AppleInterfaceStyle"], capture_output=True, text=True)
    return out.stdout.strip() == "Dark"


if __name__ == "__main__":
    main()
