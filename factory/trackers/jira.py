"""Jira Cloud (REST API v3).

Project config:  {"type": "jira", "base_url": "https://acme.atlassian.net",
                  "project_key": "ENG", "issue_type": "Task", "secret_id": "..."}
Secret:          {"email": "bot@acme.com", "token": "<Atlassian API token>"}

Jira stores rich text as Atlassian Document Format (a JSON tree), so issue
bodies are flattened to plain text on the way in and wrapped in paragraphs on
the way out.
"""

import base64

from .. import http
from .base import Issue, Tracker, priority_from_labels

_PRIORITY = {"highest": 0, "blocker": 0, "critical": 0, "high": 2, "medium": 5, "low": 7, "lowest": 9}
_FIELDS = ["summary", "description", "labels", "status", "priority"]


def adf_to_text(node) -> str:
    if not isinstance(node, dict):
        return ""
    kind = node.get("type")
    if kind == "text":
        return node.get("text", "")
    if kind == "hardBreak":
        return "\n"
    if kind in ("mention", "emoji", "status"):
        return (node.get("attrs") or {}).get("text", "")
    if kind in ("inlineCard", "blockCard"):
        return (node.get("attrs") or {}).get("url", "")
    inner = "".join(adf_to_text(child) for child in node.get("content", []))
    if kind == "codeBlock":
        return f"```\n{inner}\n```\n"
    if kind == "listItem":
        return f"- {inner.strip()}\n"
    if kind in ("paragraph", "heading", "blockquote", "tableRow"):
        return inner + "\n"
    return inner


def text_to_adf(text: str) -> dict:
    blocks = []
    for block in (text or "").split("\n\n"):
        content = []
        for i, line in enumerate(block.split("\n")):
            if i:
                content.append({"type": "hardBreak"})
            if line:
                content.append({"type": "text", "text": line})
        if content:
            blocks.append({"type": "paragraph", "content": content})
    return {"type": "doc", "version": 1, "content": blocks or [{"type": "paragraph", "content": []}]}


class JiraTracker(Tracker):
    kind = "jira"

    def __init__(self, project: dict, credentials: dict):
        super().__init__(project, credentials)
        self.base = self.settings.get("base_url", "").rstrip("/")
        self.key = self.settings.get("project_key", "")
        if not self.base.startswith("https://") or not self.key:
            raise ValueError("a jira tracker needs an https base_url and a project_key")
        basic = base64.b64encode(f"{credentials.get('email', '')}:{credentials.get('token', '')}".encode()).decode()
        self.headers = {"Authorization": f"Basic {basic}"}

    def _call(self, method: str, path: str, body=None):
        return http.request(method, f"{self.base}/rest/api/3{path}", headers=self.headers, body=body)[0]

    def _issue(self, raw: dict) -> Issue:
        fields = raw.get("fields") or {}
        labels = fields.get("labels") or []
        priority = _PRIORITY.get(((fields.get("priority") or {}).get("name") or "").lower())
        done = ((fields.get("status") or {}).get("statusCategory") or {}).get("key") == "done"
        return Issue(
            id=raw["key"], title=fields.get("summary") or "", body=adf_to_text(fields.get("description")).strip(),
            url=f"{self.base}/browse/{raw['key']}", labels=labels, open=not done,
            priority=priority if priority is not None else priority_from_labels(labels),
        )

    def _search(self, jql: str, limit: int | None = 1000) -> list[Issue]:
        issues, token = [], None
        while True:
            body = {"jql": jql, "fields": _FIELDS, "maxResults": min(100, limit or 100)}
            if token:
                body["nextPageToken"] = token
            page = self._call("POST", "/search/jql", body) or {}
            issues.extend(self._issue(raw) for raw in page.get("issues", []))
            token = page.get("nextPageToken")
            if not token or (limit is not None and len(issues) >= limit):
                return issues[:limit]

    def list_issues(self, label: str) -> list[Issue]:
        return self._search(f'project = "{self.key}" AND labels = "{label}" AND statusCategory != Done ORDER BY created ASC')

    def list_backlog(self, label: str, limit: int | None = 100) -> list[Issue] | None:
        # "labels != x" alone drops issues that have no labels at all, hence the EMPTY clause.
        return self._search(f'project = "{self.key}" AND statusCategory != Done AND (labels is EMPTY OR labels != "{label}") '
                            "ORDER BY created DESC", limit)

    can_close = True

    def close_issue(self, issue_id: str, completed: bool = False) -> None:
        """Move the issue to a done status. Jira has no single "close": each
        workflow names its own transitions, so pick the one that best fits."""
        found = (self._call("GET", f"/issue/{issue_id}/transitions") or {}).get("transitions", [])
        done = [t for t in found if (((t.get("to") or {}).get("statusCategory") or {}).get("key")) == "done"]
        if not done:
            raise RuntimeError(f"{issue_id} can't be closed from its current status: its Jira workflow offers no "
                               "transition to a done status here. Close it in Jira.")
        wanted = ("done", "complete", "resolve", "close") if completed else ("won't", "wont", "cancel", "reject", "declin", "not planned")
        name = lambda t: f"{t.get('name', '')} {(t.get('to') or {}).get('name', '')}".lower()  # noqa: E731
        choice = next((t for word in wanted for t in done if word in name(t)), done[0])
        self._call("POST", f"/issue/{issue_id}/transitions", {"transition": {"id": choice["id"]}})

    def get_issue(self, issue_id: str) -> Issue | None:
        try:
            return self._issue(self._call("GET", f"/issue/{issue_id}?fields={','.join(_FIELDS)}"))
        except http.HttpError as exc:
            if exc.status == 404:
                return None
            raise

    def comment(self, issue_id: str, text: str) -> None:
        self._call("POST", f"/issue/{issue_id}/comment", {"body": text_to_adf(text)})

    def add_label(self, issue_id: str, label: str) -> None:
        self._call("PUT", f"/issue/{issue_id}", {"update": {"labels": [{"add": label}]}})

    def remove_label(self, issue_id: str, label: str) -> None:
        self._call("PUT", f"/issue/{issue_id}", {"update": {"labels": [{"remove": label}]}})

    def create_issue(self, title: str, body: str, labels: list[str], parent_id: str | None = None) -> Issue:
        created = self._call("POST", "/issue", {"fields": {
            "project": {"key": self.key}, "summary": title[:250], "description": text_to_adf(body),
            "issuetype": {"name": self.settings.get("issue_type", "Task")}, "labels": labels,
        }})
        return Issue(id=created["key"], title=title, body=body, url=f"{self.base}/browse/{created['key']}", labels=labels)
