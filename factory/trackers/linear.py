"""Linear (GraphQL API).

Project config:  {"type": "linear", "team_key": "ENG", "secret_id": "..."}
Secret:          {"token": "lin_api_..."}   (a personal or OAuth API key)

Issues are addressed by their identifier ("ENG-42"). Linear's mutations want
internal ids for issues, teams and labels, so those are looked up and cached.
"""

from .. import http
from .base import Issue, Tracker

API = "https://api.linear.app/graphql"
_PRIORITY = {1: 0, 2: 2, 3: 5, 4: 8}  # Linear: 1 urgent .. 4 low, 0 = none
_ISSUE = "id identifier title description url priority state { type } labels { nodes { name } }"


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
            open=(raw.get("state") or {}).get("type") not in ("completed", "canceled"),
            priority=_PRIORITY.get(raw.get("priority")),
        )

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
