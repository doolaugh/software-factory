"""The desktop app's UI in an ordinary browser, against a pretend factory.

    python -m desktop.dev_server            # then open http://127.0.0.1:8765/
    python -m desktop.dev_server --port 9000

It serves desktop/ui/ exactly as the app does and stands in for the desktop bridge: every
`pywebview.api.<method>(...)` the page makes is run on the real `Api` class. Underneath that,
nothing is real: AWS is moto's in-memory fake, GitHub and every other network call is refused,
the tracker is in memory, and ~/.cloudagent is a throwaway folder. There is one project, "demo",
with a few work items and a few past conversations in its chat's History. Everything is forgotten
when the server stops.

It is for reproducing and checking UI behavior (does this click save? does that form reload the
page?) without an AWS account, by hand or with a script in a headless browser. Two helpers are
added to the page for scripts:

    await demo.calls()    the bridge calls made so far: [{name, args, ok, error}], oldest first
    await demo.reset()    forget them

Needs the dev extras: pip install -e '.[desktop,dev]'
"""

import argparse
import base64
import json
import os
import sys
import tempfile
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

# Before anything imports boto3, cli.sessions or factory.config: a throwaway home folder and fake credentials.
HOME = tempfile.mkdtemp(prefix="cloudagent-demo-")
os.environ.update({
    "HOME": HOME, "AWS_REGION": "us-west-2", "AWS_DEFAULT_REGION": "us-west-2", "FACTORY_REGION": "us-west-2", "AWS_ACCESS_KEY_ID": "demo",
    "AWS_SECRET_ACCESS_KEY": "demo", "FACTORY_TABLE": "factory-demo", "FACTORY_BUCKET": "factory-demo",
    "GITHUB_TOKEN_SECRET_ID": "cloudagent/github-token",
})
for name in ("AWS_PROFILE", "AWS_SESSION_TOKEN", "GITHUB_TOKEN", "CLOUDAGENT_ARN"):
    os.environ.pop(name, None)

import boto3  # noqa: E402
from moto import mock_aws  # noqa: E402

from desktop import app, assistant_api, chat_history, setup_api  # noqa: E402
from factory import http, store, trackers  # noqa: E402
from factory.trackers.base import DependencyError, Issue, Tracker  # noqa: E402

REGION, ACCOUNT = "us-west-2", "123456789012"
UI = Path(__file__).parent / "ui"
TYPES = {".html": "text/html; charset=utf-8", ".js": "text/javascript; charset=utf-8", ".css": "text/css; charset=utf-8",
         ".svg": "image/svg+xml", ".png": "image/png", ".json": "application/json", ".woff2": "font/woff2"}
MAX_CALLS = 500
PIXEL = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNkYPhfDwAChwGA60e6kgAAAABJRU5ErkJggg=="   # a 1x1 PNG

# Runs before the app's own scripts: the bridge the desktop window would provide, and the helpers for scripts.
BRIDGE = """<script>
(() => {
  const post = async (path, body) => {
    const r = await fetch(path, { method: "POST", headers: { "Content-Type": "application/json", "X-Demo": "1" }, body: JSON.stringify(body) });
    const j = await r.json();
    if (j.error !== undefined) throw new Error(j.error);
    return j.result;
  };
  window.pywebview = { api: new Proxy({}, { get: (_, name) => (...args) => post("/__api", { name, args }) }) };
  window.demo = { calls: () => post("/__calls", {}), reset: () => post("/__calls", { reset: true }) };
})();
</script>"""


class DemoTracker(Tracker):
    """Issues kept in memory, shared by every project."""
    kind = "github"
    can_close = True
    can_depend = True
    issues: dict[str, Issue] = {}
    links: dict[str, list[str]] = {}   # issue id -> the ids of the issues it waits for
    next_id = 100

    def list_issues(self, label):
        return [i for i in self.issues.values() if i.open and label in i.labels]

    def list_backlog(self, label, limit=100):
        return [i for i in self.issues.values() if i.open and label not in i.labels][:limit]

    def get_issue(self, issue_id):
        return self.issues.get(str(issue_id))

    def comment(self, issue_id, text):
        pass

    def add_label(self, issue_id, label):
        issue = self.issues[str(issue_id)]
        if label not in issue.labels:
            issue.labels.append(label)

    def remove_label(self, issue_id, label):
        issue = self.issues[str(issue_id)]
        if label in issue.labels:
            issue.labels.remove(label)

    def close_issue(self, issue_id, completed=False):
        self.issues[str(issue_id)].open = False

    def create_issue(self, title, body, labels, parent_id=None):
        DemoTracker.next_id += 1
        ident = str(DemoTracker.next_id)
        self.issues[ident] = Issue(ident, title, body, f"https://github.com/acme/demo/issues/{ident}", list(labels), True, None)
        return self.issues[ident]

    def blocked_by(self, issue):
        return [self.issues[blocking_id] for blocking_id in self.links.get(issue.id, []) if blocking_id in self.issues]

    def add_dependency(self, issue_id, blocking_id):
        for ident in (issue_id, blocking_id):
            if str(ident) not in self.issues:
                raise DependencyError(f"there is no issue {self.ref(ident)}")
        waits_for = self.links.setdefault(str(issue_id), [])
        if str(blocking_id) not in waits_for:
            waits_for.append(str(blocking_id))

    def ref(self, issue_id):
        return f"#{issue_id}"


class DemoApi(app.Api):
    """The app's Api with the deployment it would look up in AWS already answered."""

    def _factory(self) -> dict:
        return {"TableName": "factory-demo", "BucketName": "factory-demo", "WebhookUrl": "https://demo.invalid/webhook/"}

    def check_connection(self) -> dict:
        return {"account": ACCOUNT, "arn": f"arn:aws:iam::{ACCOUNT}:user/demo",
                "runtime": {"status": "READY", "platformVersion": "V1", "version": "1"}}

    def open_url(self, url: str) -> None:   # no browser windows from a demo
        return None

    def notify(self, title: str, body: str = "", about: dict | None = None) -> None:   # nor notifications
        self.notified = about

    def notification_clicked(self) -> dict | None:
        """The last notification's subject, once, as if the person had clicked it."""
        about, self.notified = getattr(self, "notified", None), None
        return about

    # Bedrock and GitHub aren't there to ask, so the pickers that list from them are empty.
    def setup_models(self) -> dict:
        return {"region": REGION, "current": store.default_model(), "models": [], "error": "The demo has no Bedrock to list models from."}

    def assistant_models(self) -> dict:
        return {"models": [], "error": "The demo has no Bedrock to list models from."}

    def factory_related_repos(self, project_id: str) -> dict:
        return {"candidates": [], "suggested": []}


def _offline(method, url, *args, **kwargs):
    raise http.HttpError(503, "The demo server is offline: nothing leaves this Mac.", url)


def seed() -> None:
    """One project with an item in most columns of the board."""
    boto3.client("dynamodb", region_name=REGION).create_table(
        TableName="factory-demo", BillingMode="PAY_PER_REQUEST",
        AttributeDefinitions=[{"AttributeName": n, "AttributeType": "S"} for n in ("pk", "sk", "gsi1pk", "gsi1sk")],
        KeySchema=[{"AttributeName": "pk", "KeyType": "HASH"}, {"AttributeName": "sk", "KeyType": "RANGE"}],
        GlobalSecondaryIndexes=[{"IndexName": "status-index", "Projection": {"ProjectionType": "ALL"},
                                 "KeySchema": [{"AttributeName": "gsi1pk", "KeyType": "HASH"}, {"AttributeName": "gsi1sk", "KeyType": "RANGE"}]}])
    store.reset()
    vault = boto3.client("secretsmanager", region_name=REGION)
    for name in ("cloudagent/github-token", "cloudagent/github-token/demo-user"):
        vault.create_secret(Name=name, SecretString="demo-token")
    store.set_default_model("us.anthropic.claude-sonnet-5")
    store.put_project({"id": "demo", "repo_url": "https://github.com/acme/demo", "base_branch": "main",
                       "tracker": {"type": "github"}, "trigger_label": "factory", "max_agents": 2}, new=True)
    tracker = DemoTracker({}, {})
    for title, status, extra in [
        ("Add a dark mode toggle", store.READY, {}),
        ("Fix the login redirect", store.IN_REVIEW, {"branch": "factory/102-login-redirect", "pr_number": 7,
                                                    "pr_url": "https://github.com/acme/demo/pull/7"}),
        ("Speed up the search page", store.FAILED, {"error": "The checks failed three times."}),
        ("Tidy the README", store.DONE, {"pr_number": 5, "pr_url": "https://github.com/acme/demo/pull/5"}),
    ]:
        issue = tracker.create_issue(title, f"{title}.\n\nAcceptance: it works and the checks pass.", ["factory"])
        store.upsert_item("demo", issue.id, {"title": title, "body": issue.body, "url": issue.url})
        if status != store.READY:
            item = store.get_item("demo", issue.id)
            store.update_unlocked("demo", issue.id, (item["status"],), status=status, **extra)
        store.add_event("demo", issue.id, "synced", "Picked up from the tracker")
    tracker.create_issue("Write a changelog", "Not handed to the agents yet.", [])
    store.add_event("demo", "103", "failed", "the checks failed three times; needs a human",
                    detail="\n".join(f"| Step {n} | What the agent reported about the search page on line {n} of its summary. |" for n in range(1, 81)))
    store.add_event("demo", "103", "context", "3 relevant files: search.py, index.py, tests/test_search.py", files=["search.py", "index.py", "tests/test_search.py"])

    def check(name, command, code, seconds, **more):
        return {"name": name, "command": command, "exit_code": code, "seconds": seconds, "timed_out": False, "passed": code == 0, **more}

    compile_, test = ("compile", "python -m py_compile app.py"), ("test", "python -m pytest -q")
    store.add_event("demo", "102", "baseline", "2 checks (detected); already failing: test", checks=[check(*compile_, 0, 0.2), check(*test, 1, 0.0)])
    after = [check(*compile_, 0, 0.2, already_failing=False), check(*test, 1, 12.8, already_failing=True)]
    store.add_event("demo", "102", "checks", "passed, except test: already failing before the change, so not held against it", checks=after, round=0)
    store.add_event("demo", "102", "review", "approve: The redirect now keeps the page the person asked for, the tests cover a missing and an external "
                    "target, and I found no blocking defects. One note: the default page is still hard-coded in two places.")
    bucket = boto3.client("s3", region_name=REGION)
    bucket.create_bucket(Bucket="factory-demo", CreateBucketConfiguration={"LocationConstraint": REGION})
    outputs = {"checks-before.json": [{**check(*test, 1, 0.0), "stdout": "", "stderr": "/usr/local/bin/python: No module named pytest"}],
               "checks.json": [{**after[0], "stdout": "", "stderr": ""},
                               {**after[1], "stdout": "E   ResourceNotFoundException: Requested resource not found\n9 failed, 34 passed, 46 errors in 12.07s", "stderr": ""}],
               "diff.patch": "diff --git a/app.py b/app.py\n--- a/app.py\n+++ b/app.py\n@@ -1,2 +1,2 @@\n def after_login(next_page):\n-    return '/'\n+    return next_page or '/'"
                             "   # a long line, as real diffs have: " + "the page the person asked for before signing in, " * 6 + "\n"}
    for name, body in outputs.items():
        bucket.put_object(Bucket="factory-demo", Key=f"runs/demo/102/attempt-1/{name}", Body=(body if isinstance(body, str) else json.dumps(body)).encode())
    for n in range(1, 11):   # what the agent saw: a row of screenshots, wider than a small window
        bucket.put_object(Bucket="factory-demo", Key=f"runs/demo/102/attempt-1/screenshot-{n:02d}.png", Body=base64.b64decode(PIXEL),
                          Metadata={"page": "http://localhost:3000/login", "size": "1280x800"})
    seed_history()


def seed_history() -> None:
    """Past conversations for the chat's History: four of the project's chat, one of them with a screenshot,
    and one of the chat of the item in review. They are written as "New chat" writes them, into the
    throwaway home folder. For the History's search, some words were said in them and are in no title:
    "index" in two of the project's, so a search for it shows two results with their excerpts, and
    "external" in the item's."""
    history = chat_history.LocalHistory(assistant_api.CHATS)
    now = time.time()

    def archive(item_id: str, ago: float, turns: list[tuple[str, str]], shot: bool = False) -> None:
        """One conversation that ended `ago` seconds ago: what the person asked and what the assistant
        answered, a minute apart. With `shot`, the first message has a screenshot attached."""
        ident, started = uuid.uuid4().hex, now - ago - 60 * (2 * len(turns) - 1)
        images, shown, attached = None, {}, []
        if shot:
            image_id = f"{uuid.uuid4().hex[:12]}.png"
            images = Path(tempfile.mkdtemp(dir=HOME))
            (images / image_id).write_bytes(base64.b64decode(PIXEL))
            shown = {"images": [{"id": image_id, "name": "search-page.png"}]}
            attached = [{"image": {"format": "png", "source": {"file": image_id}}}]
        events, messages = [], []
        for asked, answered in turns:
            for type_, role, text in (("user", "user", asked), ("text", "assistant", answered)):
                first = not events
                events.append({"id": uuid.uuid4().hex[:10], "type": type_, "v": len(events) + 1, "at": started + 60 * len(events),
                               "text": text, **(shown if first else {})})
                messages.append({"role": role, "content": [*(attached if first else []), {"text": text}]})
        history.save("demo", item_id, {
            "id": ident, "title": turns[0][0].splitlines()[0][:80], "created_at": events[0]["at"], "active_at": events[-1]["at"],
            "messages": messages, "events": events,
            "usage": {"input_tokens": 1800 * len(turns), "output_tokens": 240 * len(turns), "cache_read_tokens": 0, "cache_write_tokens": 0},
        }, images=images)

    hour, day = 3600, 86400
    archive("", 20 * 60, [
        ("Why is the search page slow?", "Every keystroke runs the query again and nothing is cached. `search.py` builds the index on each request."),
        ("Would a cache fix it?", "Mostly. Building the index once at start-up takes the request from about 900 ms to 40 ms."),
        ("File that as an issue", "Filed as #103, \"Speed up the search page\", and handed to the agents."),
    ], shot=True)
    archive("", 1 * day + 2 * hour, [
        ("Explain how this codebase is organised", "`app.py` holds the routes, `search.py` and `index.py` the search, and `tests/` one file for each."),
    ])
    archive("", 6 * day, [
        ("Walk me through what pull request #5 changed", "It rewrote the README: the install steps come first, and the dead links are gone."),
        ("Anything risky in it?", "No. It changes no code, and the checks passed."),
    ])
    archive("", 40 * day, [
        ("Suggest three improvements and file the best one as an issue",
         "A dark mode toggle, a faster search page and a changelog. The first is the smallest, so I filed it as #101."),
    ])
    archive("102", 3 * hour, [
        ("What did the agent change for the login redirect?", "`after_login` now returns the page you asked for before signing in, and falls back to `/`."),
        ("Is an external target refused?", "Yes: a target on another host is dropped, and the tests cover it."),
    ])


def make_handler(api: DemoApi):
    calls: list[dict] = []
    lock = threading.Lock()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def _send(self, status: int, body: bytes, content_type: str) -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _local(self) -> bool:
            """Only this machine's own pages: no other site's script, and no DNS-rebound host name."""
            return (self.headers.get("Host") or "").split(":")[0] in ("127.0.0.1", "localhost")

        def do_GET(self):
            if not self._local():
                return self._send(403, b"forbidden", "text/plain")
            path = self.path.split("?")[0].split("#")[0]
            target = (UI / ("index.html" if path == "/" else path.lstrip("/"))).resolve()
            if UI.resolve() not in target.parents or not target.is_file():
                return self._send(404, b"not found", "text/plain")
            body = target.read_bytes()
            if target.name == "index.html":
                body = body.replace(b"<head>", b"<head>" + BRIDGE.encode(), 1)
            self._send(200, body, TYPES.get(target.suffix, "application/octet-stream"))

        def do_POST(self):
            if not self._local() or self.headers.get("X-Demo") != "1":
                return self._send(403, b"forbidden", "text/plain")
            try:
                data = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
            except ValueError:
                return self._send(400, b"bad request", "text/plain")
            if self.path == "/__calls":
                with lock:
                    if data.get("reset"):
                        calls.clear()
                    out = {"result": list(calls)}
            else:
                name, args = str(data.get("name", "")), data.get("args") or []
                record = {"name": name, "args": args, "ok": True, "error": None}
                try:
                    method = None if name.startswith("_") else getattr(api, name, None)
                    if not callable(method):
                        raise AttributeError(f"The app has no method named '{name}'.")
                    out = {"result": method(*args)}
                except Exception as exc:  # noqa: BLE001 - the page gets the message, as it does in the app
                    message = str(exc.args[0]) if isinstance(exc, KeyError) and exc.args else str(exc) or type(exc).__name__
                    record.update(ok=False, error=message)
                    out = {"error": message}
                    print(f"{name} failed: {message}", flush=True)
                with lock:
                    calls.append(record)
                    del calls[:-MAX_CALLS]
            self._send(200, json.dumps(out, default=str).encode(), "application/json")

    return Handler


def main() -> None:
    parser = argparse.ArgumentParser(description="Serve the desktop UI in a browser against a pretend factory.")
    parser.add_argument("--port", type=int, default=8765)
    port = parser.parse_args().port

    mock_aws().start()
    http.request = _offline
    trackers.for_project = lambda project: DemoTracker(project, {})
    setup_api.SetupApi._github_account = staticmethod(lambda token: {"login": "demo-user", "kind": "classic", "scopes": ["repo", "workflow"]})
    assistant_api.webbrowser.open = app.webbrowser.open = lambda url: None
    app.CONFIG_FILE.parent.mkdir(parents=True, exist_ok=True)
    app.CONFIG_FILE.write_text(json.dumps({"arn": f"arn:aws:bedrock-agentcore:{REGION}:{ACCOUNT}:runtime/demo", "region": REGION}))
    seed()

    server = ThreadingHTTPServer(("127.0.0.1", port), make_handler(DemoApi()))
    print(f"AWS Software Factory demo UI at http://127.0.0.1:{port}/  (pretend AWS and GitHub; nothing is saved)", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    sys.exit(main())
