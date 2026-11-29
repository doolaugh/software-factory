"""Jira Cloud (REST API v3).

Project config:  {"type": "jira", "base_url": "https://acme.atlassian.net",
                  "project_key": "ENG", "issue_type": "Task", "link_type": "Blocks",
                  "secret_id": "..."}
Secret:          {"email": "bot@acme.com", "token": "<Atlassian API token>"}

`issue_type` and `link_type` are optional. `link_type` is the name of the
site's issue link type for one issue blocking another: "Blocks" unless the
site renamed or translated it. Dependencies are read from, and written as,
links of that type, so it has to point the way Blocks does: its outward
description is the blocking issue's, its inward one the waiting issue's.

Jira stores rich text as Atlassian Document Format (a JSON tree), so issue
bodies are flattened to plain text on the way in and wrapped in paragraphs on
the way out.
"""

import base64
import json

from .. import http
from .base import DependencyError, Issue, Tracker, priority_from_labels

_PRIORITY = {"highest": 0, "blocker": 0, "critical": 0, "high": 2, "medium": 5, "low": 7, "lowest": 9}
_FIELDS = ["summary", "description", "labels", "status", "priority", "issuelinks"]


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


def _done(fields: dict) -> bool:
    return ((fields.get("status") or {}).get("statusCategory") or {}).get("key") == "done"


def _jira_says(exc: http.HttpError) -> str:
    """Jira's own words for a refusal, when its error body carries any."""
    try:
        said = json.loads(exc.body)
        return " ".join([*said.get("errorMessages", []), *(said.get("errors") or {}).values()]).strip()
    except (ValueError, AttributeError, TypeError):
        return ""


class JiraTracker(Tracker):
    kind = "jira"

    def __init__(self, project: dict, credentials: dict):
        super().__init__(project, credentials)
        self.base = self.settings.get("base_url", "").rstrip("/")
        self.key = self.settings.get("project_key", "")
        if not self.base.startswith("https://") or not self.key:
            raise ValueError("a jira tracker needs an https base_url and a project_key")
        self.link_type = self.settings.get("link_type") or "Blocks"
        basic = base64.b64encode(f"{credentials.get('email', '')}:{credentials.get('token', '')}".encode()).decode()
        self.headers = {"Authorization": f"Basic {basic}"}

    def _call(self, method: str, path: str, body=None):
        return http.request(method, f"{self.base}/rest/api/3{path}", headers=self.headers, body=body)[0]

    def _issue(self, raw: dict) -> Issue:
        fields = raw.get("fields") or {}
        labels = fields.get("labels") or []
        priority = _PRIORITY.get(((fields.get("priority") or {}).get("name") or "").lower())
        return Issue(
            id=raw["key"], title=fields.get("summary") or "", body=adf_to_text(fields.get("description")).strip(),
            url=f"{self.base}/browse/{raw['key']}", labels=labels, open=not _done(fields),
            priority=priority if priority is not None else priority_from_labels(labels),
            blockers=self._blockers(fields.get("issuelinks")),
        )

    def _blockers(self, links) -> list[Issue]:
        """The issues this one waits for, from its `issuelinks` field. Each entry
        names the issue at the other end as `inwardIssue` or `outwardIssue`,
        whichever of the link type's two descriptions reads from this issue to
        that one. For the blocking type the inward description is the waiting
        side's, so an `inwardIssue` blocks this issue and an `outwardIssue` is
        one this issue blocks. The entry carries the other issue's summary and
        status, in whichever project it lives."""
        found = []
        for link in links or []:
            other, kind = link.get("inwardIssue") or {}, (link.get("type") or {}).get("name") or ""
            if not other.get("key") or kind.lower() != self.link_type.lower():
                continue
            fields = other.get("fields") or {}
            found.append(Issue(id=other["key"], title=fields.get("summary") or "", body="",
                               url=f"{self.base}/browse/{other['key']}", open=not _done(fields)))
        return found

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

    can_depend = True

    def add_dependency(self, issue_id: str, blocking_id: str) -> None:
        # The blocking issue goes in as the link's inward issue: that is the end the waiting issue's
        # `issuelinks` then shows (see _blockers). Jira answers a link that already exists as created.
        try:
            self._call("POST", "/issueLink", {"type": {"name": self.link_type},
                                              "inwardIssue": {"key": str(blocking_id)}, "outwardIssue": {"key": str(issue_id)}})
        except http.HttpError as exc:
            raise DependencyError(self._why_not_linked(exc, str(issue_id), str(blocking_id))) from exc

    def _why_not_linked(self, exc: http.HttpError, issue_id: str, blocking_id: str) -> str:
        """Jira answers 404 alike when linking is off, the link type is unknown,
        an issue is missing and when the account may not link: look which."""
        said = _jira_says(exc)
        refused = f"Jira refused to link {issue_id} and {blocking_id}: {said or f'HTTP {exc.status}'}"
        if exc.status in (400, 404):
            try:
                missing = self._what_is_missing(issue_id, blocking_id)
            except http.HttpError:
                return refused
            if missing:
                return missing
        if exc.status == 401:
            return f"Jira didn't accept the tracker's credentials{f' (Jira: {said})' if said else ''}"
        if exc.status in (403, 404):
            return (f"the Jira account isn't allowed to link {issue_id} and {blocking_id}: it needs the Link issues "
                    f"permission in their projects{f' (Jira: {said})' if said else ''}")
        if exc.status == 413:
            return f"{issue_id} or {blocking_id} has as many links as Jira allows on one issue"
        return refused

    def _what_is_missing(self, issue_id: str, blocking_id: str) -> str:
        try:
            types = (self._call("GET", "/issueLinkType") or {}).get("issueLinkTypes") or []
        except http.HttpError as exc:
            if exc.status != 404:
                raise
            return (f'issue linking is switched off on this Jira site, so it offers no "{self.link_type}" link type '
                    "(the tracker's link_type setting). A Jira administrator can switch issue linking on.")
        names = [t.get("name") or "" for t in types]
        if self.link_type not in names:   # as it is spelled in the setting: that is what the link request sends
            return (f'this Jira site offers no issue link type named "{self.link_type}"; it has {", ".join(names) or "none"}. '
                    "Set the tracker's link_type setting to the name of the site's link type for one issue blocking another.")
        for ident in (blocking_id, issue_id):
            if not self.get_issue(ident):
                return f"there is no issue {ident}, or the Jira account can't see it"
        return ""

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
