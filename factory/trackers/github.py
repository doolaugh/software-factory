"""GitHub: both an issue tracker (GitHub Issues) and the code host.

`GitHub` is the API client for one repository. The factory uses it for pull
requests and CI results whatever tracker a project uses, because the code
always lives on GitHub. `GitHubTracker` adds the Tracker interface on top.
"""

import hashlib
import hmac
import re
from urllib.parse import quote, urlparse

from .. import http
from .base import Issue, Tracker, priority_from_labels

API = "https://api.github.com"


def repo_from_url(repo_url: str) -> str:
    """https://github.com/org/repo(.git) -> org/repo"""
    path = urlparse(repo_url).path.strip("/")
    return path[:-4] if path.endswith(".git") else path


class GitHub:
    def __init__(self, repo: str, token: str):
        self.repo, self.token = repo, token

    def call(self, method: str, path: str, body=None, absolute: bool = False):
        url = path if absolute else f"{API}/repos/{self.repo}{path}"
        return http.request(method, url, body=body, headers={
            "Authorization": f"Bearer {self.token}", "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
        })

    def pages(self, path: str, limit: int | None = 1000, absolute: bool = False) -> list:
        """Follow `Link: rel="next"` until the listing ends, or `limit` results are in (None: no limit)."""
        results, url = [], path
        while url and (limit is None or len(results) < limit):
            page, headers = self.call("GET", url, absolute=absolute)
            results.extend(page or [])
            match = re.search(r'<([^>]+)>;\s*rel="next"', headers.get("Link", "") or headers.get("link", ""))
            url, absolute = (match.group(1) if match else None), True
        return results

    # ---- pull requests and CI (used for every project) ---------------------

    def open_pull_request(self, title: str, body: str, head: str, base: str, draft: bool = False) -> dict:
        try:
            pr, _ = self.call("POST", "/pulls", {"title": title, "body": body, "head": head, "base": base, "draft": draft})
            return pr
        except http.HttpError as exc:
            if exc.status != 422:
                raise
            # A PR for this branch already exists (a rework run): reuse it.
            owner = self.repo.split("/")[0]
            existing, _ = self.call("GET", f"/pulls?head={quote(owner + ':' + head)}&state=open")
            if not existing:
                raise
            return existing[0]

    def review_feedback(self, pr_number: int, review_id: int | None = None) -> str:
        """A review's summary plus its inline comments, as text for the agent."""
        parts = []
        if review_id:
            review, _ = self.call("GET", f"/pulls/{pr_number}/reviews/{review_id}")
            if review and review.get("body"):
                parts.append(review["body"])
            comments = self.pages(f"/pulls/{pr_number}/reviews/{review_id}/comments", limit=100)
        else:
            comments = self.pages(f"/pulls/{pr_number}/comments?per_page=100", limit=100)
        for c in comments:
            where = f"{c.get('path')}:{c.get('line') or c.get('original_line') or '?'}"
            parts.append(f"- {where}: {c.get('body', '').strip()}")
        return "\n".join(parts)

    def failed_checks(self, sha: str) -> str:
        """The failing CI checks for a commit, with whatever output they
        published, as text for the agent."""
        data, _ = self.call("GET", f"/commits/{sha}/check-runs?per_page=100")
        lines = []
        for run in (data or {}).get("check_runs", []):
            if run.get("conclusion") not in ("failure", "timed_out", "cancelled", "action_required"):
                continue
            output = run.get("output") or {}
            detail = " - ".join(x for x in (output.get("title"), output.get("summary")) if x)
            lines.append(f"- {run.get('name')}: {run.get('conclusion')}" + (f"\n  {detail[:1500]}" if detail else "")
                         + (f"\n  {run.get('html_url')}" if run.get("html_url") else ""))
            if output.get("text"):
                lines.append("  " + output["text"][:3000].replace("\n", "\n  "))
        return "\n".join(lines)


class GitHubTracker(Tracker):
    kind = "github"

    def __init__(self, project: dict, credentials: dict):
        super().__init__(project, credentials)
        repo = self.settings.get("repo") or repo_from_url(project.get("repo_url", ""))
        self.api = GitHub(repo, credentials.get("token", ""))
        self.same_repo = repo.lower() == repo_from_url(project.get("repo_url", "")).lower()

    @staticmethod
    def _issue(raw: dict) -> Issue:
        labels = [label["name"] if isinstance(label, dict) else str(label) for label in raw.get("labels", [])]
        return Issue(
            id=str(raw["number"]), title=raw.get("title") or "", body=raw.get("body") or "", url=raw.get("html_url") or "",
            labels=labels, open=raw.get("state") == "open", priority=priority_from_labels(labels),
            pull_request="pull_request" in raw,
        )

    def list_issues(self, label: str) -> list[Issue]:
        raw = self.api.pages(f"/issues?state=open&labels={quote(label)}&per_page=100&sort=created&direction=asc")
        # The issues API also returns pull requests; those aren't work items.
        return [self._issue(r) for r in raw if "pull_request" not in r]

    def list_backlog(self, label: str, limit: int | None = 100) -> list[Issue] | None:
        raw = self.api.pages("/issues?state=open&per_page=100&sort=created&direction=desc", limit=limit and limit * 2)
        issues = [self._issue(r) for r in raw if "pull_request" not in r]
        return [i for i in issues if label not in i.labels][:limit]

    def get_issue(self, issue_id: str) -> Issue | None:
        try:
            raw, _ = self.api.call("GET", f"/issues/{issue_id}")
        except http.HttpError as exc:
            if exc.status in (404, 410):
                return None
            raise
        return self._issue(raw)

    def comment(self, issue_id: str, text: str) -> None:
        self.api.call("POST", f"/issues/{issue_id}/comments", {"body": text})

    def add_label(self, issue_id: str, label: str) -> None:
        self.api.call("POST", f"/issues/{issue_id}/labels", {"labels": [label]})

    def remove_label(self, issue_id: str, label: str) -> None:
        try:
            self.api.call("DELETE", f"/issues/{issue_id}/labels/{quote(label, safe='')}")
        except http.HttpError as exc:
            if exc.status != 404:  # the label wasn't on the issue
                raise

    can_close = True

    def close_issue(self, issue_id: str, completed: bool = False) -> None:
        self.api.call("PATCH", f"/issues/{issue_id}", {"state": "closed", "state_reason": "completed" if completed else "not_planned"})

    def create_issue(self, title: str, body: str, labels: list[str], parent_id: str | None = None) -> Issue:
        raw, _ = self.api.call("POST", "/issues", {"title": title, "body": body, "labels": labels})
        if parent_id:
            try:  # show it under the PRD as a sub-issue where the repo supports that
                self.api.call("POST", f"/issues/{parent_id}/sub_issues", {"sub_issue_id": raw["id"]})
            except http.HttpError:
                pass
        return self._issue(raw)

    def ref(self, issue_id: str) -> str:
        return f"#{issue_id}" if self.same_repo else f"{self.api.repo}#{issue_id}"

    def closing_note(self, issue_id: str, url: str) -> str:
        return f"Closes {self.ref(issue_id)}"  # GitHub closes the issue when the PR merges


# ---- webhooks --------------------------------------------------------------

def verify_signature(secret: str, body: bytes, signature: str) -> bool:
    """Check an HMAC-SHA256 webhook signature ("sha256=<hex>" or bare hex)."""
    if not secret or not signature:
        return False
    expected = hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, signature.split("=", 1)[-1].strip())


_TRUSTED = ("OWNER", "MEMBER", "COLLABORATOR")


def normalize_webhook(event_type: str, payload: dict) -> dict | None:
    """Reduce a GitHub webhook to the few fields the factory acts on, or None
    for events it ignores. Kept small so it fits comfortably in a queue message."""
    action = payload.get("action")
    if event_type == "issues" and "issue" in payload:
        return {"kind": "issue_changed", "issue_id": str(payload["issue"]["number"])}

    if event_type == "issue_comment" and action == "created":
        text = (payload.get("comment", {}).get("body") or "").strip()
        if not text.lower().startswith("/factory"):
            return None
        # Anyone can comment on a public repo; only people with access may steer agents.
        if payload["comment"].get("author_association") not in _TRUSTED:
            return None
        return {
            "kind": "command", "command": text[len("/factory"):].strip()[:4000],
            "number": payload["issue"]["number"], "is_pr": "pull_request" in payload["issue"],
            "user": payload["comment"].get("user", {}).get("login", ""),
        }

    if event_type == "pull_request" and action == "closed":
        pr = payload["pull_request"]
        return {"kind": "pr_closed", "pr_number": pr["number"], "merged": bool(pr.get("merged"))}

    # Opened, or pushed to: it may be ready to merge on its own (a project's auto_merge, "Merge all").
    if event_type == "pull_request" and action in ("opened", "reopened", "synchronize", "ready_for_review"):
        return {"kind": "pr_ready", "pr_numbers": [payload["pull_request"]["number"]]}

    if event_type == "pull_request_review" and action == "submitted":
        review = payload["review"]
        if (review.get("state") or "").lower() != "changes_requested":
            return None
        return {"kind": "review", "pr_number": payload["pull_request"]["number"], "review_id": review.get("id"),
                "user": review.get("user", {}).get("login", "")}

    if event_type == "check_suite" and action == "completed":
        suite = payload["check_suite"]
        numbers = [pr["number"] for pr in suite.get("pull_requests", [])]
        if not numbers:
            return None
        if suite.get("conclusion") in ("failure", "timed_out"):
            return {"kind": "ci_failed", "pr_numbers": numbers, "sha": suite.get("head_sha")}
        if suite.get("conclusion") in ("success", "neutral", "skipped"):      # CI no longer holds its merge back
            return {"kind": "pr_ready", "pr_numbers": numbers}
        return None

    return None
