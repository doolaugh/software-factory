"""GitHub: both an issue tracker (GitHub Issues) and the code host.

`GitHub` is the API client for one repository. The factory uses it for pull
requests and CI results whatever tracker a project uses, because the code
always lives on GitHub. `GitHubTracker` adds the Tracker interface on top.
"""

import hashlib
import hmac
import json
import re
from urllib.parse import quote, urlparse

from .. import http
from .base import DependencyError, Issue, Tracker, priority_from_labels

API = "https://api.github.com"
_ELSEWHERE = re.compile(r"^([\w.-]+/[\w.-]+)#(\d+)$")   # an issue in another repository: owner/repo#N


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


def _refused(exc: http.HttpError) -> bool:
    """GitHub said the token may not do this. It answers 403 for a rate limit too; that passes, so it isn't one."""
    return exc.status == 403 and "rate limit" not in exc.body.lower()


def _message(exc: http.HttpError) -> str:
    """What GitHub said was wrong, from its error body: its message, and the errors it lists."""
    try:
        found = json.loads(exc.body)
        parts = [found.get("message")] + [e.get("message") if isinstance(e, dict) else e for e in found.get("errors") or []]
    except (ValueError, AttributeError, TypeError):
        parts = []
    return "; ".join(str(part) for part in parts if part) or f"HTTP {exc.status}"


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
        # Every issue GitHub returns says how many dependencies it has, so one that has none needs
        # no request to find that out. The total, not `blocked_by`: see "dependencies" below.
        summary = raw.get("issue_dependencies_summary")
        return Issue(
            id=str(raw["number"]), title=raw.get("title") or "", body=raw.get("body") or "", url=raw.get("html_url") or "",
            labels=labels, open=raw.get("state") == "open", priority=priority_from_labels(labels),
            pull_request="pull_request" in raw,
            blockers=[] if isinstance(summary, dict) and summary.get("total_blocked_by") == 0 else None,
        )

    def list_issues(self, label: str) -> list[Issue]:
        raw = self.api.pages(f"/issues?state=open&labels={quote(label)}&per_page=100&sort=created&direction=asc")
        # The issues API also returns pull requests; those aren't work items.
        return [self._issue(r) for r in raw if "pull_request" not in r]

    def list_backlog(self, label: str, limit: int | None = 100) -> list[Issue] | None:
        raw = self.api.pages("/issues?state=open&per_page=100&sort=created&direction=desc", limit=limit and limit * 2)
        issues = [self._issue(r) for r in raw if "pull_request" not in r]
        return [i for i in issues if label not in i.labels][:limit]

    def _locate(self, issue_id: str) -> tuple[str | None, str]:
        """(the other repository, number) for an `owner/repo#N` id; (None, id) for one of this tracker's own."""
        match = _ELSEWHERE.match(str(issue_id).strip())
        if not match:
            return None, str(issue_id)
        repo, number = match.groups()
        return (None if repo.lower() == self.api.repo.lower() else repo), number

    def _path(self, issue_id: str) -> tuple[str, bool]:
        """The issue's API path and whether it is absolute, as `GitHub.call` takes them."""
        repo, number = self._locate(issue_id)
        return (f"{API}/repos/{repo}/issues/{number}", True) if repo else (f"/issues/{number}", False)

    def get_issue(self, issue_id: str) -> Issue | None:
        repo, number = self._locate(issue_id)
        path, _ = self._path(issue_id)
        if repo:
            # Another repository's issue, read with the same token. Not found may only mean the
            # token can't see that repository, so this raises instead of answering "no such
            # issue": whoever waits for it keeps waiting rather than taking it for finished.
            raw, _ = self.api.call("GET", path, absolute=True)
            issue = self._issue(raw)
            issue.id = f"{repo}#{number}"
            return issue
        try:
            raw, _ = self.api.call("GET", path)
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

    # ---- dependencies ------------------------------------------------------
    #
    # Confirmed against GitHub's documentation: "REST API endpoints for issue dependencies", the
    # OpenAPI description of the REST API (version 2022-11-28, the one `GitHub.call` asks for),
    # "Webhook events and payloads", and the GraphQL schema for the summary's field descriptions.
    # None of it was tried against the live API from here.
    #
    # - Create: POST /repos/{owner}/{repo}/issues/{issue_number}/dependencies/blocked_by with
    #   {"issue_id": N}, where N is the blocking issue's database id (its `id`, not its number).
    #   It answers 201 with the issue. Its documented failures are 403 (forbidden), 404, 410 and
    #   422 ("validation failed, or the endpoint has been spammed"). The documentation doesn't say
    #   what linking two issues that are already linked answers, so `add_dependency` doesn't go by
    #   the status or the wording of a 422: it looks whether the link is there.
    # - Permission: a fine-grained token (and a GitHub App) needs the "Issues" repository
    #   permission, write to create or remove a link and read to list them. The page names no
    #   scope for a classic token; "Scopes for OAuth apps" gives such a token its access to a
    #   repository's issues with `repo` (`public_repo` when the repository is public).
    # - `issue_dependencies_summary` has four counts: `blocked_by`, `blocking`, `total_blocked_by`
    #   and `total_blocking`. The REST schema lists them without a description. The GraphQL schema
    #   describes the same summary: `totalBlockedBy` is the total count of the issues this one
    #   waits for, "(open and closed)", and `blockedBy` their count without that note, which
    #   leaves the ones still open. So `total_blocked_by` is the one that says "no dependencies at
    #   all", and the one `_issue` reads: a closed issue can still stand for work the factory
    #   hasn't finished.
    # - Webhook: GitHub sends a dedicated `issue_dependencies` event (to repository and
    #   organization webhooks and to GitHub Apps) with the actions `blocked_by_added`,
    #   `blocked_by_removed`, `blocking_added` and `blocking_removed`. Its payload carries
    #   `blocked_issue` and `blocking_issue`. `normalize_webhook` maps it to `issue_changed`, and
    #   it is in WEBHOOK_EVENTS (desktop/factory_api.py, cli/factory.py) for new webhooks.

    can_depend = True

    def _links(self, issue_id: str) -> list[dict]:
        path, absolute = self._path(issue_id)
        return self.api.pages(f"{path}/dependencies/blocked_by?per_page=100", absolute=absolute)

    def _linked(self, raw: dict) -> Issue:
        """An issue as a dependency link names it: one in another repository gets `owner/repo#N` as its id."""
        issue = self._issue(raw)
        repo = (raw.get("repository_url") or "").partition("/repos/")[2].strip("/")
        if not repo:  # every issue carries repository_url; its web address names the repository too
            match = re.match(r"https?://[^/]+/([^/]+/[^/]+)/issues/\d+", issue.url)
            repo = match.group(1) if match else ""
        if repo and repo.lower() != self.api.repo.lower():
            issue.id = f"{repo}#{issue.id}"
        return issue

    def blocked_by(self, issue: Issue) -> list[Issue]:
        if issue.blockers is not None:  # the read that produced it already said
            return issue.blockers
        return [self._linked(raw) for raw in self._links(issue.id)]

    def add_dependency(self, issue_id: str, blocking_id: str) -> None:
        waiting, blocking = self.ref(issue_id), self.ref(blocking_id)
        here, there = (self._locate(i)[0] or self.api.repo for i in (issue_id, blocking_id))
        path, absolute = self._path(blocking_id)
        try:
            found, _ = self.api.call("GET", path, absolute=absolute)
        except http.HttpError as exc:
            if exc.status in (404, 410):
                raise DependencyError(f"{blocking} doesn't exist" + (
                    f", or the factory's GitHub token can't read {there}" if absolute else "")) from None
            if _refused(exc):
                raise DependencyError(f"the factory's GitHub token isn't allowed to read {blocking}: "
                                      f"it needs read access to Issues on {there}") from None
            raise

        path, absolute = self._path(issue_id)
        try:
            self.api.call("POST", f"{path}/dependencies/blocked_by", {"issue_id": found["id"]}, absolute=absolute)
        except http.HttpError as exc:
            if exc.status == 422:
                if any(link.get("id") == found["id"] for link in self._links(issue_id)):
                    return  # already linked
                raise DependencyError(f"GitHub wouldn't make {waiting} wait for {blocking}: {_message(exc)}") from None
            if _refused(exc):
                raise DependencyError(
                    f"the factory's GitHub token isn't allowed to set dependencies on {here}: it needs read and "
                    "write access to Issues there (a fine-grained token's \"Issues\" permission, a classic token's "
                    "'repo' scope)") from None
            if exc.status in (404, 410):
                raise DependencyError(
                    f"GitHub has no dependencies to set for {waiting} (HTTP {exc.status}): the issue doesn't exist, "
                    f"{here} doesn't have issue dependencies, or the factory's GitHub token lacks read and "
                    "write access to Issues there") from None
            raise

    def ref(self, issue_id: str) -> str:
        repo, number = self._locate(issue_id)
        if repo:
            return f"{repo}#{number}"
        return f"#{number}" if self.same_repo else f"{self.api.repo}#{number}"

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

    # A dependency link was added or removed. GitHub has an event of its own for that,
    # `issue_dependencies` (actions blocked_by_added, blocked_by_removed, blocking_added,
    # blocking_removed). What an item waits for may have changed, so the project is read again.
    # The issue named is the one that waits, when it is this repository's: the other end of the
    # link may be in another one. A webhook made before this event was in WEBHOOK_EVENTS doesn't
    # receive it; there the poll sees the change.
    if event_type == "issue_dependencies":
        waiting, here = payload.get("blocked_issue") or {}, (payload.get("repository") or {}).get("full_name")
        if here and (waiting.get("repository_url") or "").lower().endswith(f"/repos/{here}".lower()) and waiting.get("number"):
            return {"kind": "issue_changed", "issue_id": str(waiting["number"])}
        return {"kind": "issue_changed"}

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
