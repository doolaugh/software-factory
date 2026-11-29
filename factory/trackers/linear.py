"""Linear (GraphQL API).

Project config:  {"type": "linear", "team_key": "ENG", "secret_id": "..."}
Secret:          {"token": "lin_api_..."}   (a personal or OAuth API key)

Issues are addressed by their identifier ("ENG-42"). Linear's mutations want
internal ids for issues, teams and labels, so those are looked up and cached.

Dependencies are Linear's issue relations of type `blocks`: the relation's
source issue blocks its target, so an issue waits for the sources of the
`blocks` relations that point at it (`inverseRelations`). Every read of an
issue carries them, from any team, and `add_dependency` creates one.
"""

import json

from .. import http
from .base import DependencyError, Issue, Tracker

API = "https://api.linear.app/graphql"
_PRIORITY = {1: 0, 2: 2, 3: 5, 4: 8}  # Linear: 1 urgent .. 4 low, 0 = none
_CLOSED = ("completed", "canceled")
_RELATIONS = "nodes { type issue { id identifier title url state { type } } } pageInfo { hasNextPage endCursor }"
# Linear refuses a query above 10,000 complexity points, and a connection multiplies what is inside it by its page
# size (50 unless given). A page of 100 issues with their labels is about 5,800 points; five relations each bring it
# to about 7,700, where the default 50 would be about 24,000. The few issues with more are read on in `_blockers`.
_ISSUE = ("id identifier title description url priority state { type } labels { nodes { name } } "
          f"inverseRelations(first: 5) {{ {_RELATIONS} }}")
_MORE_RELATIONS = ("query($id: String!, $after: String) { issue(id: $id) { "
                   f"inverseRelations(first: 100, after: $after) {{ {_RELATIONS} }} }} }}")
_RELATE = "mutation($i: IssueRelationCreateInput!) { issueRelationCreate(input: $i) { success } }"


def _reason(exc: Exception) -> str:
    """Why Linear refused, in its own words where it gave any."""
    if isinstance(exc, http.HttpError):   # an HTTP error status carries GraphQL errors too
        try:
            return json.loads(exc.body)["errors"][0]["message"]
        except (ValueError, LookupError, TypeError):
            pass
    return str(exc).removeprefix("Linear API error: ")


class LinearTracker(Tracker):
    kind = "linear"

    def __init__(self, project: dict, credentials: dict):
        super().__init__(project, credentials)
        self.team_key = self.settings.get("team_key", "")
        if not self.team_key:
            raise ValueError("a linear tracker needs a team_key")
        self._ids: dict[str, str] = {}

    def _gql(self, query: str, variables: dict | None = None) -> dict:
        data, _ = http.request("POST", API, headers={"Authorization": self.credentials.get("token", "")},
                               body={"query": query, "variables": variables or {}})
        if data.get("errors"):
            raise RuntimeError(f"Linear API error: {data['errors'][0].get('message')}")
        return data["data"]

    def _issue(self, raw: dict) -> Issue:
        self._ids[raw["identifier"]] = raw["id"]
        return Issue(
            id=raw["identifier"], title=raw.get("title") or "", body=raw.get("description") or "", url=raw.get("url") or "",
            labels=[n["name"] for n in (raw.get("labels") or {}).get("nodes", [])],
            open=(raw.get("state") or {}).get("type") not in _CLOSED,
            priority=_PRIORITY.get(raw.get("priority")), blockers=self._blockers(raw),
        )

    def _blockers(self, raw: dict) -> list[Issue]:
        """The issues that block this one: the source of each `blocks` relation pointing at it."""
        page, found = raw.get("inverseRelations") or {}, {}
        while True:
            for relation in page.get("nodes") or []:
                source = relation.get("issue") or {}
                if relation.get("type") != "blocks" or not source.get("identifier"):
                    continue
                self._ids[source["identifier"]] = source["id"]
                found.setdefault(source["identifier"], Issue(
                    id=source["identifier"], title=source.get("title") or "", body="", url=source.get("url") or "",
                    open=(source.get("state") or {}).get("type") not in _CLOSED))
            more = page.get("pageInfo") or {}
            if not more.get("hasNextPage"):
                return list(found.values())
            page = self._gql(_MORE_RELATIONS, {"id": raw["id"], "after": more.get("endCursor")})["issue"]["inverseRelations"]

    def _issue_uuid(self, issue_id: str) -> str:
        if issue_id not in self._ids:
            self.get_issue(issue_id)
        return self._ids[issue_id]

    def _team_id(self) -> str:
        if "team" not in self._ids:
            nodes = self._gql("query($k: String!) { teams(filter: {key: {eq: $k}}) { nodes { id } } }",
                              {"k": self.team_key})["teams"]["nodes"]
            if not nodes:
                raise ValueError(f"no Linear team with key '{self.team_key}'")
            self._ids["team"] = nodes[0]["id"]
        return self._ids["team"]

    def _label_id(self, name: str) -> str:
        key = f"label:{name}"
        if key not in self._ids:
            nodes = self._gql("query($n: String!) { issueLabels(filter: {name: {eq: $n}}) { nodes { id } } }",
                              {"n": name})["issueLabels"]["nodes"]
            if nodes:
                self._ids[key] = nodes[0]["id"]
            else:
                created = self._gql(
                    "mutation($i: IssueLabelCreateInput!) { issueLabelCreate(input: $i) { issueLabel { id } } }",
                    {"i": {"name": name, "teamId": self._team_id()}})
                self._ids[key] = created["issueLabelCreate"]["issueLabel"]["id"]
        return self._ids[key]

    def list_issues(self, label: str) -> list[Issue]:
        query = ("query($team: String!, $label: String!, $after: String) { issues(first: 100, after: $after, filter: {"
                 "team: {key: {eq: $team}}, labels: {name: {eq: $label}}, "
                 'state: {type: {nin: ["completed", "canceled"]}}}) '
                 f"{{ nodes {{ {_ISSUE} }} pageInfo {{ hasNextPage endCursor }} }} }}")
        issues, after = [], None
        while True:
            page = self._gql(query, {"team": self.team_key, "label": label, "after": after})["issues"]
            issues.extend(self._issue(raw) for raw in page["nodes"])
            if not page["pageInfo"]["hasNextPage"] or len(issues) >= 1000:
                return issues
            after = page["pageInfo"]["endCursor"]

    def list_backlog(self, label: str, limit: int | None = 100) -> list[Issue] | None:
        query = ("query($team: String!, $after: String) { issues(first: 100, after: $after, orderBy: createdAt, filter: {"
                 'team: {key: {eq: $team}}, state: {type: {nin: ["completed", "canceled"]}}}) '
                 f"{{ nodes {{ {_ISSUE} }} pageInfo {{ hasNextPage endCursor }} }} }}")
        issues, after, seen = [], None, 0
        while True:
            page = self._gql(query, {"team": self.team_key, "after": after})["issues"]
            seen += len(page["nodes"])
            issues.extend(i for i in (self._issue(raw) for raw in page["nodes"]) if label not in i.labels)
            if not page["pageInfo"]["hasNextPage"] or (limit is not None and (len(issues) >= limit or seen >= limit * 3)):
                return issues[:limit]
            after = page["pageInfo"]["endCursor"]

    can_close = True

    def close_issue(self, issue_id: str, completed: bool = False) -> None:
        """Move the issue to the team's Done state, or its Canceled state when
        it is being dropped."""
        kind = "completed" if completed else "canceled"
        states = self._gql("query($team: String!, $type: String!) { workflowStates(filter: {team: {key: {eq: $team}}, "
                           "type: {eq: $type}}) { nodes { id position } } }", {"team": self.team_key, "type": kind})["workflowStates"]["nodes"]
        if not states:
            raise RuntimeError(f"The Linear team {self.team_key} has no {kind} state to move {issue_id} to.")
        state = min(states, key=lambda s: s.get("position") or 0)
        self._gql("mutation($id: String!, $i: IssueUpdateInput!) { issueUpdate(id: $id, input: $i) { success } }",
                  {"id": self._issue_uuid(issue_id), "i": {"stateId": state["id"]}})

    def get_issue(self, issue_id: str) -> Issue | None:
        try:
            raw = self._gql(f"query($id: String!) {{ issue(id: $id) {{ {_ISSUE} }} }}", {"id": issue_id})["issue"]
        except RuntimeError:
            return None  # Linear reports a missing issue as a GraphQL error
        return self._issue(raw) if raw else None

    can_depend = True

    def blocked_by(self, issue: Issue) -> list[Issue]:
        """What the read of `issue` carried. Linear is asked only about an issue that wasn't read here."""
        if issue.blockers is None:
            issue = self.get_issue(issue.id) or issue
        return issue.blockers or []

    def add_dependency(self, issue_id: str, blocking_id: str) -> None:
        """Relate the two as `blocking_id` blocks `issue_id`. Linear reuses a relation that is already there."""
        refused = f"Linear didn't make {self.ref(issue_id)} wait for {self.ref(blocking_id)}"
        try:
            uuids = []
            for ident in (blocking_id, issue_id):
                try:
                    uuids.append(self._issue_uuid(ident))
                except KeyError:
                    raise DependencyError(f"there is no issue {self.ref(ident)}") from None
            made = self._gql(_RELATE, {"i": {"issueId": uuids[0], "relatedIssueId": uuids[1], "type": "blocks"}})
        except DependencyError:
            raise
        except (RuntimeError, http.HttpError) as exc:
            raise DependencyError(f"{refused}: {_reason(exc)}") from None
        if not (made.get("issueRelationCreate") or {}).get("success"):
            raise DependencyError(f"{refused}: it reported no success")

    def comment(self, issue_id: str, text: str) -> None:
        self._gql("mutation($i: CommentCreateInput!) { commentCreate(input: $i) { success } }",
                  {"i": {"issueId": self._issue_uuid(issue_id), "body": text}})

    def add_label(self, issue_id: str, label: str) -> None:
        self._gql("mutation($id: String!, $l: String!) { issueAddLabel(id: $id, labelId: $l) { success } }",
                  {"id": self._issue_uuid(issue_id), "l": self._label_id(label)})

    def remove_label(self, issue_id: str, label: str) -> None:
        self._gql("mutation($id: String!, $l: String!) { issueRemoveLabel(id: $id, labelId: $l) { success } }",
                  {"id": self._issue_uuid(issue_id), "l": self._label_id(label)})

    def create_issue(self, title: str, body: str, labels: list[str], parent_id: str | None = None) -> Issue:
        fields = {"teamId": self._team_id(), "title": title, "description": body,
                  "labelIds": [self._label_id(name) for name in labels]}
        if parent_id:
            fields["parentId"] = self._issue_uuid(parent_id)
        created = self._gql(
            f"mutation($i: IssueCreateInput!) {{ issueCreate(input: $i) {{ issue {{ {_ISSUE} }} }} }}", {"i": fields})
        return self._issue(created["issueCreate"]["issue"])
