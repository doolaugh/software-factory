"""Tracker adapters and the webhook entrypoint."""

import hashlib
import hmac
import importlib.util
import json
import subprocess
import sys
from pathlib import Path

import pytest

from factory import handlers, http, secrets, store
from factory.trackers import DependencyError, base, for_project, github, jira, linear


def test_dependencies_and_priority_are_read_from_issue_text():
    assert base.parse_deps("Intro\nDepends on #12, #14 and ENG-7.\nblocked by: #12\nSee #99") == ["12", "14", "ENG-7"]
    assert base.parse_deps("no deps here") == []
    assert base.priority_from_labels(["bug", "priority:high"]) == 2 and base.priority_from_labels(["P0"]) == 0
    assert base.priority_from_labels(["bug"]) is None


def test_a_tracker_without_dependency_links_reads_what_the_issue_carried_and_refuses_to_set_one():
    class Plain(base.Tracker):
        kind = "plain"

    tracker, first = Plain({}, {}), base.Issue("1", "First", "", "u/1", open=False)
    assert tracker.can_depend is False and DependencyError is base.DependencyError and issubclass(DependencyError, RuntimeError)
    assert base.Issue("2", "Second", "", "u/2").blockers is None                                   # None: ask the tracker
    assert tracker.blocked_by(base.Issue("2", "Second", "", "u/2")) == []
    assert tracker.blocked_by(base.Issue("2", "Second", "", "u/2", blockers=[])) == []
    assert tracker.blocked_by(base.Issue("2", "Second", "", "u/2", blockers=[first])) == [first]   # what the read carried
    with pytest.raises(DependencyError, match="plain doesn't support dependencies"):
        tracker.add_dependency("2", "1")
    with pytest.raises(DependencyError, match="this tracker doesn't support dependencies"):
        base.Tracker({}, {}).add_dependency("2", "1")


def test_the_fake_tracker_keeps_dependency_links(tracker):
    tracker.add(1, "Second")
    tracker.add(2, "First", open=False)
    tracker.add(3, "Also first")
    assert tracker.can_depend is True and tracker.blocked_by(tracker.get_issue("1")) == []

    # A person links and unlinks them in the tracker; every read sees the links as they are now.
    tracker.block(1, by=2)
    tracker.block(1, by=2)
    assert tracker.blocked_by(tracker.get_issue("1")) == [tracker.issues["2"]] and tracker.links == {"1": ["2"]}
    assert [(i.id, i.title, i.url, i.open) for i in tracker.blocked_by(tracker.get_issue("1"))] == [("2", "First", "https://t/2", False)]
    tracker.unblock(1, by=2)
    tracker.unblock(1, by=2)
    assert tracker.blocked_by(tracker.get_issue("1")) == []

    # The factory links them: twice is as good as once.
    tracker.add_dependency("1", "3")
    tracker.add_dependency("1", "3")
    tracker.add_dependency("1", "2")
    assert [i.id for i in tracker.blocked_by(tracker.get_issue("1"))] == ["3", "2"]

    # It says why when it can't.
    tracker.link_errors["3"] = "the token may not link issues"
    with pytest.raises(DependencyError, match="the token may not link issues"):
        tracker.add_dependency("2", "3")
    with pytest.raises(DependencyError, match="there is no issue #99"):
        tracker.add_dependency("1", "99")
    with pytest.raises(DependencyError, match="there is no issue #98"):
        tracker.add_dependency("98", "1")
    assert tracker.links == {"1": ["3", "2"]}


def test_the_fake_tracker_links_to_an_issue_outside_the_project(tracker):
    tracker.add(1)
    elsewhere = tracker.add_outside("OPS-7", "Rotate the keys")
    assert tracker.get_issue("OPS-7") is elsewhere and elsewhere.open and tracker.list_issues("factory") == [tracker.issues["1"]]
    tracker.add_dependency("1", "OPS-7")
    assert tracker.blocked_by(tracker.get_issue("1")) == [elsewhere]
    elsewhere.open = False   # closed over there, whatever happens here
    assert [(i.id, i.open) for i in tracker.blocked_by(tracker.get_issue("1"))] == [("OPS-7", False)]


def test_the_fake_tracker_records_creating_linking_and_labelling_in_order(tracker):
    first = tracker.create_issue("First", "", ["proposed"])
    second = tracker.create_issue("Second", "", ["proposed"])
    tracker.add_dependency(second.id, first.id)
    tracker.add_label(first.id, "factory")
    tracker.link_errors[second.id] = "not allowed"
    with pytest.raises(DependencyError):
        tracker.add_dependency(first.id, second.id)   # a link that wasn't made isn't recorded
    tracker.block(first.id, by=second.id)             # nor is what a person did
    tracker.add_label(second.id, "factory")
    assert tracker.log == [("create", "101"), ("create", "102"), ("link", "102", "101"), ("label", "101", "factory"), ("label", "102", "factory")]


def test_a_fake_tracker_can_be_one_without_dependency_links(tracker):
    tracker.add(1)
    tracker.add(2)
    tracker.block(1, by=2)
    tracker.can_depend = False
    assert tracker.blocked_by(tracker.get_issue("1")) == []
    assert tracker.blocked_by(base.Issue("1", "T", "", "u", blockers=[tracker.issues["2"]])) == [tracker.issues["2"]]
    with pytest.raises(DependencyError, match="fake doesn't support dependencies"):
        tracker.add_dependency("1", "2")
    assert type(tracker)(can_depend=False).can_depend is False and type(tracker)().can_depend is True and tracker.log == []


def test_the_demo_tracker_keeps_dependency_links():
    """In its own process: importing the demo server replaces HOME and AWS for the whole process."""
    if not importlib.util.find_spec("webview"):
        pytest.skip("the demo server needs the desktop extras (pywebview)")
    script = """
from desktop.dev_server import DemoTracker, DependencyError
tracker = DemoTracker({}, {})
first, second = tracker.create_issue("First", "", []), tracker.create_issue("Second", "", [])
assert tracker.can_depend is True and tracker.blocked_by(second) == []
tracker.add_dependency(second.id, first.id)
tracker.add_dependency(second.id, first.id)
assert DemoTracker({}, {}).blocked_by(tracker.get_issue(second.id)) == [first]
try:
    tracker.add_dependency(second.id, "999")
except DependencyError as e:
    assert "#999" in str(e), e
else:
    raise AssertionError("linked to an issue that isn't there")
print("linked")
"""
    done = subprocess.run([sys.executable, "-c", script], cwd=Path(__file__).resolve().parent.parent, capture_output=True, text=True, timeout=120)
    assert done.returncode == 0 and done.stdout.strip() == "linked", done.stderr


def _github(monkeypatch, responses):
    calls = []

    def fake(method, url, headers=None, body=None, timeout=20):
        calls.append((method, url.replace("https://api.github.com", ""), body))
        return responses.pop(0)

    monkeypatch.setattr(http, "request", fake)
    monkeypatch.setattr(secrets, "github_token", lambda project=None: "t0ken")
    return for_project({"id": "demo", "repo_url": "https://github.com/acme/demo.git", "tracker": {"type": "github"}}), calls


def test_github_lists_issues_across_pages_and_skips_pull_requests(monkeypatch):
    raw = lambda n, **extra: {"number": n, "title": f"T{n}", "body": None, "html_url": f"u/{n}", "state": "open",  # noqa: E731
                              "labels": [{"name": "factory"}, {"name": "p1"}], **extra}
    tracker, calls = _github(monkeypatch, [
        ([raw(1), raw(2, pull_request={})], {"Link": '<https://api.github.com/next?page=2>; rel="next"'}),
        ([raw(3)], {}),
    ])
    issues = tracker.list_issues("factory")
    assert [(i.id, i.body, i.priority, i.open) for i in issues] == [("1", "", 2, True), ("3", "", 2, True)]
    assert calls[0][1].startswith("/repos/acme/demo/issues?state=open&labels=factory") and calls[1][1] == "/next?page=2"
    assert tracker.ref("5") == "#5" and tracker.closing_note("5", "u") == "Closes #5"


def test_github_says_when_the_issue_it_read_is_a_pull_request(monkeypatch):
    """Issues and pull requests share one run of numbers, and the issues API answers for both."""
    raw = lambda n, **extra: {"number": n, "title": f"T{n}", "body": "", "html_url": f"u/{n}", "state": "open", "labels": [], **extra}  # noqa: E731
    tracker, calls = _github(monkeypatch, [(raw(1), {}), (raw(7, pull_request={"url": "u/pulls/7"}), {})])
    assert [tracker.get_issue(n).pull_request for n in ("1", "7")] == [False, True]
    assert [c[1] for c in calls] == ["/repos/acme/demo/issues/1", "/repos/acme/demo/issues/7"]


def test_github_writes_comments_labels_and_sub_issues(monkeypatch):
    tracker, calls = _github(monkeypatch, [(None, {}), (None, {}), ({"number": 8, "id": 555, "state": "open"}, {}), (None, {})])
    tracker.comment("4", "hello")
    tracker.add_label("4", "factory:in-progress")
    created = tracker.create_issue("Sub", "body", ["factory:proposed"], parent_id="4")
    assert created.id == "8"
    assert [c[:2] for c in calls] == [
        ("POST", "/repos/acme/demo/issues/4/comments"), ("POST", "/repos/acme/demo/issues/4/labels"),
        ("POST", "/repos/acme/demo/issues"), ("POST", "/repos/acme/demo/issues/4/sub_issues")]
    assert calls[3][2] == {"sub_issue_id": 555}


def test_only_actionable_github_events_from_trusted_people_get_through():
    n = github.normalize_webhook
    assert n("issues", {"action": "labeled", "issue": {"number": 3}}) == {"kind": "issue_changed", "issue_id": "3"}
    comment = {"action": "created", "issue": {"number": 3, "pull_request": {}},
               "comment": {"body": "/factory fix use a dict", "author_association": "MEMBER", "user": {"login": "dana"}}}
    assert n("issue_comment", comment) == {"kind": "command", "command": "fix use a dict", "number": 3, "is_pr": True, "user": "dana"}
    comment["comment"]["author_association"] = "NONE"                 # a drive-by commenter can't steer agents
    assert n("issue_comment", comment) is None
    assert n("pull_request", {"action": "closed", "pull_request": {"number": 9, "merged": True}}) == \
        {"kind": "pr_closed", "pr_number": 9, "merged": True}
    review = {"action": "submitted", "pull_request": {"number": 9}, "review": {"id": 1, "state": "approved", "user": {"login": "d"}}}
    assert n("pull_request_review", review) is None
    review["review"]["state"] = "changes_requested"
    assert n("pull_request_review", review)["kind"] == "review"
    suite = {"action": "completed", "check_suite": {"conclusion": "failure", "head_sha": "abc", "pull_requests": [{"number": 9}]}}
    assert n("check_suite", suite) == {"kind": "ci_failed", "pr_numbers": [9], "sha": "abc"}
    # A pull request that was opened or pushed to, or whose CI passed, may be ready to merge on its own.
    for action in ("opened", "reopened", "synchronize", "ready_for_review"):
        assert n("pull_request", {"action": action, "pull_request": {"number": 9}}) == {"kind": "pr_ready", "pr_numbers": [9]}
    assert n("pull_request", {"action": "labeled", "pull_request": {"number": 9}}) is None
    suite["check_suite"]["conclusion"] = "success"
    assert n("check_suite", suite) == {"kind": "pr_ready", "pr_numbers": [9]}
    suite["check_suite"]["conclusion"] = "cancelled"
    assert n("check_suite", suite) is None
    suite["check_suite"].update(conclusion="success", pull_requests=[])       # CI on a branch with no pull request
    assert n("check_suite", suite) is None and n("push", {}) is None


def test_jira_rich_text_round_trips_and_config_is_validated():
    doc = jira.text_to_adf("First line\nsecond line\n\nDepends on ENG-3")
    assert jira.adf_to_text(doc).strip() == "First line\nsecond line\nDepends on ENG-3"
    nested = {"type": "doc", "content": [{"type": "bulletList", "content": [
        {"type": "listItem", "content": [{"type": "paragraph", "content": [{"type": "text", "text": "one"}]}]}]},
        {"type": "codeBlock", "content": [{"type": "text", "text": "x = 1"}]}]}
    assert jira.adf_to_text(nested) == "- one\n```\nx = 1\n```\n"
    with pytest.raises(ValueError):
        jira.JiraTracker({"tracker": {"type": "jira", "base_url": "http://insecure", "project_key": "ENG"}}, {})
    with pytest.raises(ValueError):
        linear.LinearTracker({"tracker": {"type": "linear"}}, {})
    with pytest.raises(ValueError):
        for_project({"tracker": {"type": "trello"}})


def test_jira_search_maps_fields(monkeypatch):
    seen = []

    def fake(method, url, headers=None, body=None, timeout=20):
        seen.append((method, url, body))
        return {"issues": [{"key": "ENG-5", "fields": {
            "summary": "Fix it", "description": jira.text_to_adf("Blocked by ENG-4"), "labels": ["factory"],
            "status": {"statusCategory": {"key": "indeterminate"}}, "priority": {"name": "Highest"}}}]}, {}

    monkeypatch.setattr(http, "request", fake)
    tracker = jira.JiraTracker({"tracker": {"base_url": "https://acme.atlassian.net/", "project_key": "ENG"}},
                               {"email": "bot@acme.com", "token": "x"})
    issue = tracker.list_issues("factory")[0]
    assert (issue.id, issue.priority, issue.open, issue.url) == ("ENG-5", 0, True, "https://acme.atlassian.net/browse/ENG-5")
    assert base.parse_deps(issue.body) == ["ENG-4"]
    assert seen[0][1] == "https://acme.atlassian.net/rest/api/3/search/jql" and 'labels = "factory"' in seen[0][2]["jql"]


class _Queue:
    def __init__(self):
        self.sent = []

    def send_message(self, QueueUrl, MessageBody, DelaySeconds=0):
        self.sent.append({**json.loads(MessageBody), "delay": DelaySeconds} if DelaySeconds else json.loads(MessageBody))


def _signed(body: dict, secret="s3cret", project="demo", event="issues", header="x-hub-signature-256"):
    raw = json.dumps(body)
    signature = "sha256=" + hmac.new(secret.encode(), raw.encode(), hashlib.sha256).hexdigest()
    headers = {header: signature, **({"X-GitHub-Event": event} if event else {})}
    return {"headers": headers, "body": raw, "pathParameters": {"project": project}}


def test_webhook_rejects_unsigned_requests_and_queues_signed_ones(project, monkeypatch):
    queue = _Queue()
    monkeypatch.setattr(handlers, "_sqs", queue)
    monkeypatch.setattr(secrets, "get", lambda secret_id: "s3cret")
    monkeypatch.setenv("WEBHOOK_SECRET_ID", "x")
    monkeypatch.setenv("EVENTS_QUEUE_URL", "q")
    body = {"action": "labeled", "issue": {"number": 3}}

    assert handlers.webhook(_signed(body, secret="wrong"), None)["statusCode"] == 401
    assert handlers.webhook({**_signed(body), "headers": {"X-GitHub-Event": "issues"}}, None)["statusCode"] == 401
    tampered = {**_signed(body), "body": json.dumps({**body, "issue": {"number": 4}})}
    assert handlers.webhook(tampered, None)["statusCode"] == 401
    assert handlers.webhook(_signed(body, project="nope"), None)["statusCode"] == 404
    assert queue.sent == []

    assert handlers.webhook(_signed(body), None)["statusCode"] == 202
    assert handlers.webhook(_signed({"zen": "hi"}, event="ping"), None)["statusCode"] == 200
    assert json.loads(handlers.webhook(_signed({}, event="push"), None)["body"])["message"] == "ignored"
    # Linear / Jira: a signed delivery just means "re-sync this project".
    assert handlers.webhook(_signed({"any": 1}, event=None, header="linear-signature"), None)["statusCode"] == 202
    assert queue.sent == [{"project_id": "demo", "event": {"kind": "issue_changed", "issue_id": "3"}},
                          {"project_id": "demo", "event": {"kind": "issue_changed"}}]


def test_queued_events_are_processed_and_failures_are_reported_for_retry(project, tracker, monkeypatch):
    from factory import dispatch
    monkeypatch.setattr(dispatch, "start_agent", lambda session_id, payload: None)
    tracker.add(3, "Ship it")
    good = {"messageId": "a", "body": json.dumps({"project_id": "demo", "event": {"kind": "issue_changed"}})}
    bad = {"messageId": "b", "body": "not json"}
    result = handlers.events({"Records": [good, bad]}, None)
    assert result == {"batchItemFailures": [{"itemIdentifier": "b"}]}
    assert store.get_item("demo", "3")["status"] == store.CLAIMED     # synced, then dispatched in the same invocation


def test_an_event_that_came_too_early_goes_back_on_the_queue_with_a_delay(project, monkeypatch):
    from factory import dispatch, sync
    queue = _Queue()
    monkeypatch.setattr(handlers, "_sqs", queue)
    monkeypatch.setenv("EVENTS_QUEUE_URL", "q")
    monkeypatch.setattr(dispatch, "start_agent", lambda session_id, payload: None)
    event = {"kind": "pr_ready", "pr_numbers": [5]}
    answers = [{**event, "attempt": 1}, None]
    monkeypatch.setattr(sync, "process_event", lambda project, event: answers.pop(0))
    record = {"messageId": "a", "body": json.dumps({"project_id": "demo", "event": event})}

    assert handlers.events({"Records": [record]}, None) == {"batchItemFailures": []}
    assert queue.sent == [{"project_id": "demo", "event": {**event, "attempt": 1}, "delay": sync.PR_READY_DELAY}]
    assert handlers.events({"Records": [record]}, None) == {"batchItemFailures": []} and len(queue.sent) == 1


def test_jira_lists_a_backlog_and_closes_through_the_workflow(monkeypatch):
    seen = []
    transitions = [{"id": "11", "name": "Start", "to": {"name": "In Progress", "statusCategory": {"key": "indeterminate"}}},
                   {"id": "31", "name": "Done", "to": {"name": "Done", "statusCategory": {"key": "done"}}},
                   {"id": "41", "name": "Won't do", "to": {"name": "Won't Do", "statusCategory": {"key": "done"}}}]

    def fake(method, url, headers=None, body=None, timeout=20):
        seen.append((method, url.rsplit("/rest/api/3", 1)[-1], body))
        if url.endswith("/transitions") and method == "GET":
            return {"transitions": transitions}, {}
        return {"issues": [{"key": "ENG-9", "fields": {"summary": "Later", "labels": [], "status": {"statusCategory": {"key": "new"}}}}]}, {}

    monkeypatch.setattr(http, "request", fake)
    tracker = jira.JiraTracker({"tracker": {"base_url": "https://acme.atlassian.net", "project_key": "ENG"}}, {"email": "b", "token": "x"})
    assert [i.id for i in tracker.list_backlog("factory")] == ["ENG-9"]
    assert 'labels is EMPTY OR labels != "factory"' in seen[0][2]["jql"] and "statusCategory != Done" in seen[0][2]["jql"]
    tracker.close_issue("ENG-9")
    assert seen[-1] == ("POST", "/issue/ENG-9/transitions", {"transition": {"id": "41"}})       # dropped: "Won't do"
    tracker.close_issue("ENG-9", completed=True)
    assert seen[-1][2] == {"transition": {"id": "31"}}                                           # merged: "Done"
    transitions[:] = transitions[:1]
    with pytest.raises(RuntimeError, match="no transition to a done status"):
        tracker.close_issue("ENG-9")


def test_linear_lists_a_backlog_and_closes_by_moving_state(monkeypatch):
    sent = []

    def node(n, labels):
        return {"id": f"uuid-{n}", "identifier": f"ENG-{n}", "title": f"T{n}", "state": {"type": "unstarted"},
                "labels": {"nodes": [{"name": x} for x in labels]}}

    def fake(method, url, headers=None, body=None, timeout=20):
        query, variables = body["query"], body["variables"]
        sent.append((query, variables))
        if "workflowStates" in query:
            kind = variables["type"]
            return {"data": {"workflowStates": {"nodes": [{"id": f"{kind}-b", "position": 5}, {"id": f"{kind}-a", "position": 1}]}}}, {}
        if "issueUpdate" in query:
            return {"data": {"issueUpdate": {"success": True}}}, {}
        if "issue(id" in query:
            return {"data": {"issue": node(2, [])}}, {}
        return {"data": {"issues": {"nodes": [node(1, ["factory"]), node(2, []), node(3, ["bug"])], "pageInfo": {"hasNextPage": False}}}}, {}

    monkeypatch.setattr(http, "request", fake)
    tracker = linear.LinearTracker({"tracker": {"type": "linear", "team_key": "ENG"}}, {"token": "t"})
    assert [i.id for i in tracker.list_backlog("factory")] == ["ENG-2", "ENG-3"]
    tracker.close_issue("ENG-2")
    assert sent[-1][1] == {"id": "uuid-2", "i": {"stateId": "canceled-a"}}
    tracker.close_issue("ENG-2", completed=True)
    assert sent[-1][1]["i"] == {"stateId": "completed-a"}


def _linear_node(n, team="ENG", state="unstarted", relations=None, more=None):
    """An issue as Linear's GraphQL returns it. `relations` are (type, source issue) pairs pointing at it."""
    raw = {"id": f"uuid-{team}-{n}", "identifier": f"{team}-{n}", "title": f"T{n}", "url": f"https://linear.app/acme/issue/{team}-{n}",
           "state": {"type": state}, "labels": {"nodes": [{"name": "factory"}]}}
    if relations is not None:
        raw["inverseRelations"] = {"nodes": [{"type": kind, "issue": source} for kind, source in relations],
                                   "pageInfo": {"hasNextPage": bool(more), "endCursor": more}}
    return raw


def test_linear_reads_the_issues_an_issue_waits_for_from_its_blocks_relations(monkeypatch):
    sent = []
    other_team, related, started = _linear_node(7, team="OPS", state="completed"), _linear_node(5), _linear_node(3, state="started")
    waiting = _linear_node(1, relations=[("blocks", other_team), ("related", related), ("duplicate", _linear_node(6)), ("blocks", started)])
    busy = _linear_node(2, relations=[("related", related), ("blocks", started)], more="cursor-1")   # more relations than a listing carries

    def fake(method, url, headers=None, body=None, timeout=20):
        query, variables = body["query"], body["variables"]
        sent.append((query, variables))
        if "issueCreate" in query:
            return {"data": {"issueCreate": {"issue": _linear_node(9, relations=[])}}}, {}
        if "teams" in query:
            return {"data": {"teams": {"nodes": [{"id": "team-uuid"}]}}}, {}
        if "issue(id" in query and "after" in variables:                                            # the rest of one issue's relations
            last = variables["after"] == "cursor-2"
            relation = {"type": "blocks", "issue": other_team if last else started}                 # one it already had, then a new one
            return {"data": {"issue": {"inverseRelations": {"nodes": [relation], "pageInfo": {"hasNextPage": not last, "endCursor": "cursor-2"}}}}}, {}
        if "issue(id" in query:
            return {"data": {"issue": waiting}}, {}
        return {"data": {"issues": {"nodes": [waiting, busy, _linear_node(4, relations=[])], "pageInfo": {"hasNextPage": False}}}}, {}

    monkeypatch.setattr(http, "request", fake)
    tracker = linear.LinearTracker({"tracker": {"type": "linear", "team_key": "ENG"}}, {"token": "t"})
    assert tracker.can_depend is True
    first, second, third = tracker.list_issues("factory")
    wanted = "inverseRelations(first: 5) { nodes { type issue { id identifier title url state { type } } }"
    assert wanted in sent[0][0]

    # Only `blocks` relations count, the issue of another team is kept, and each carries its id, title, url and open.
    assert [(i.id, i.title, i.url, i.open) for i in first.blockers] == [
        ("OPS-7", "T7", "https://linear.app/acme/issue/OPS-7", False), ("ENG-3", "T3", "https://linear.app/acme/issue/ENG-3", True)]
    assert third.blockers == [] and tracker._ids["OPS-7"] == "uuid-OPS-7" and tracker._ids["ENG-3"] == "uuid-ENG-3"
    assert "ENG-5" not in tracker._ids

    # An issue with more relations than the listing carried had the rest read for it then, each issue once.
    assert [i.id for i in second.blockers] == ["ENG-3", "OPS-7"]
    assert [v for _, v in sent[1:]] == [{"id": "uuid-ENG-2", "after": "cursor-1"}, {"id": "uuid-ENG-2", "after": "cursor-2"}]

    # Asking what an issue waits for is answered from what was read: no request.
    requests = len(sent)
    assert tracker.blocked_by(first) == first.blockers and tracker.blocked_by(third) == [] and len(sent) == requests
    # An issue that wasn't read from Linear says nothing about it, so it is read.
    assert [i.id for i in tracker.blocked_by(base.Issue("ENG-1", "T1", "", ""))] == ["OPS-7", "ENG-3"] and len(sent) == requests + 1

    # The backlog, a single read and a created issue carry them too.
    assert [i.id for i in tracker.get_issue("ENG-1").blockers] == ["OPS-7", "ENG-3"] and wanted in sent[-1][0]
    assert tracker.create_issue("New", "", []).blockers == [] and wanted in sent[-1][0]
    assert tracker.list_backlog("other")[0].blockers == first.blockers
    assert any("orderBy: createdAt" in query and wanted in query for query, _ in sent)


def test_linear_makes_an_issue_wait_for_another_with_a_blocks_relation(monkeypatch):
    sent, answers = [], []

    def fake(method, url, headers=None, body=None, timeout=20):
        query, variables = body["query"], body["variables"]
        sent.append((query, variables))
        if "issueRelationCreate" in query:
            answer = answers.pop(0) if answers else {"data": {"issueRelationCreate": {"success": True}}}
            if isinstance(answer, Exception):
                raise answer
            return answer, {}
        team, _, n = variables["id"].partition("-")
        if n == "404":
            return {"errors": [{"message": "Entity not found: Issue"}]}, {}                         # how Linear says there is no such issue
        return {"data": {"issue": _linear_node(n, team=team, relations=[])}}, {}

    monkeypatch.setattr(http, "request", fake)
    tracker = linear.LinearTracker({"tracker": {"type": "linear", "team_key": "ENG"}}, {"token": "t"})

    # ENG-2 waits for OPS-1: the relation runs from the blocking issue to the waiting one, by their uuids.
    tracker.add_dependency("ENG-2", "OPS-1")
    assert "mutation($i: IssueRelationCreateInput!) { issueRelationCreate(input: $i)" in sent[-1][0]
    assert sent[-1][1] == {"i": {"issueId": "uuid-OPS-1", "relatedIssueId": "uuid-ENG-2", "type": "blocks"}}
    # Linear reuses a relation that is already there, so linking twice is success, and the uuids are looked up once.
    tracker.add_dependency("ENG-2", "OPS-1")
    assert sent[-1][1] == sent[-2][1] and len(sent) == 4

    with pytest.raises(DependencyError, match="there is no issue ENG-404"):
        tracker.add_dependency("ENG-2", "ENG-404")
    with pytest.raises(DependencyError, match="there is no issue ENG-404"):
        tracker.add_dependency("ENG-404", "OPS-1")
    assert all("issueRelationCreate" not in query for query, _ in sent[4:])

    # Linear refusing, however it says so, is a reason a person can read.
    answers[:] = [{"errors": [{"message": "You don't have access to OPS-1"}]},
                  http.HttpError(401, json.dumps({"errors": [{"message": "Authentication required, not authenticated"}]}), linear.API),
                  http.HttpError(502, "Bad Gateway", linear.API),
                  {"data": {"issueRelationCreate": {"success": False}}}]
    for reason in ("You don't have access to OPS-1", "Authentication required, not authenticated", "HTTP 502 from .*: Bad Gateway",
                   "it reported no success"):
        with pytest.raises(DependencyError, match=f"^Linear didn't make ENG-2 wait for OPS-1: {reason}$"):
            tracker.add_dependency("ENG-2", "OPS-1")
    assert answers == []


def test_a_backlog_is_capped_unless_all_of_it_is_asked_for(monkeypatch):
    """`limit=None` is what the board's "See all" asks for: every page the tracker has."""
    # GitHub: two issues a page, the second page behind a Link header.
    raw = lambda n: {"number": n, "title": f"T{n}", "html_url": f"u/{n}", "state": "open", "labels": []}  # noqa: E731
    pages = lambda: [([raw(4), raw(3)], {"Link": '<https://api.github.com/next?page=2>; rel="next"'}), ([raw(2), raw(1)], {})]  # noqa: E731
    tracker, calls = _github(monkeypatch, pages())
    assert [i.id for i in tracker.list_backlog("factory", limit=1)] == ["4"] and len(calls) == 1
    tracker, calls = _github(monkeypatch, pages())
    assert [i.id for i in tracker.list_backlog("factory", limit=None)] == ["4", "3", "2", "1"] and len(calls) == 2

    # Jira: one issue a page, three pages.
    def jira_page(method, url, headers=None, body=None, timeout=20):
        n = int(body.get("nextPageToken") or 1)
        issue = {"key": f"ENG-{n}", "fields": {"summary": "Later", "labels": [], "status": {"statusCategory": {"key": "new"}}}}
        return {"issues": [issue], **({"nextPageToken": str(n + 1)} if n < 3 else {})}, {}

    monkeypatch.setattr(http, "request", jira_page)
    tracker = jira.JiraTracker({"tracker": {"base_url": "https://acme.atlassian.net", "project_key": "ENG"}}, {"email": "b", "token": "x"})
    assert [i.id for i in tracker.list_backlog("factory", limit=2)] == ["ENG-1", "ENG-2"]
    assert [i.id for i in tracker.list_backlog("factory", limit=None)] == ["ENG-1", "ENG-2", "ENG-3"]

    # Linear: one issue a page, three pages.
    def linear_page(method, url, headers=None, body=None, timeout=20):
        n = int(body["variables"]["after"] or 1)
        node = {"id": f"uuid-{n}", "identifier": f"ENG-{n}", "title": f"T{n}", "state": {"type": "unstarted"}, "labels": {"nodes": []}}
        return {"data": {"issues": {"nodes": [node], "pageInfo": {"hasNextPage": n < 3, "endCursor": str(n + 1)}}}}, {}

    monkeypatch.setattr(http, "request", linear_page)
    tracker = linear.LinearTracker({"tracker": {"type": "linear", "team_key": "ENG"}}, {"token": "t"})
    assert [i.id for i in tracker.list_backlog("factory", limit=2)] == ["ENG-1", "ENG-2"]
    assert [i.id for i in tracker.list_backlog("factory", limit=None)] == ["ENG-1", "ENG-2", "ENG-3"]
