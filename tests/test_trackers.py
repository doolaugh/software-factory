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
        response = responses.pop(0)
        if isinstance(response, Exception):     # an answer GitHub gives as an HTTP error
            raise response
        return response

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


def _raw_issue(n, depends_on=None, repo="acme/demo", **extra):
    """An issue as GitHub returns it. `depends_on` is (still open, open and closed): its dependencies summary."""
    summary = {} if depends_on is None else {"issue_dependencies_summary": {
        "blocked_by": depends_on[0], "total_blocked_by": depends_on[1], "blocking": 0, "total_blocking": 0}}
    return {"number": n, "id": 1000 + n, "title": f"T{n}", "body": "", "html_url": f"https://github.com/{repo}/issues/{n}",
            "repository_url": f"https://api.github.com/repos/{repo}", "state": "open", "labels": [], **summary, **extra}


def _refusal(status, message="Not Found", **more):
    return http.HttpError(status, json.dumps({"message": message, **more}), "https://api.github.com/x")


def test_github_asks_for_no_dependencies_where_the_listing_says_there_are_none(monkeypatch):
    tracker, calls = _github(monkeypatch, [([_raw_issue(1, (0, 0)), _raw_issue(2, (0, 0))], {}), (_raw_issue(3, (0, 0)), {})])
    assert tracker.can_depend is True
    issues = tracker.list_issues("factory") + [tracker.get_issue("3")]
    assert [i.blockers for i in issues] == [[], [], []]
    assert [tracker.blocked_by(i) for i in issues] == [[], [], []]
    assert len(calls) == 2                                              # the listing and the one issue read: nothing more


def test_github_reads_the_dependencies_of_an_issue_that_has_some(monkeypatch):
    listed = [_raw_issue(1, (1, 2)), _raw_issue(2, (0, 1)), _raw_issue(3)]   # 2: only a closed one; 3: no summary
    tracker, calls = _github(monkeypatch, [
        (listed, {}),
        ([_raw_issue(7, (0, 0))], {"Link": '<https://api.github.com/more?page=2>; rel="next"'}),
        ([_raw_issue(8, state="closed"), _raw_issue(9, repo="Acme/Other", state="closed")], {}),
        ([_raw_issue(8, state="closed")], {}),
        ([], {}),
    ])
    one, two, three = tracker.list_issues("factory")
    assert [i.blockers for i in (one, two, three)] == [None, None, None]     # None: ask
    found = tracker.blocked_by(one)
    assert [(i.id, i.title, i.url, i.open) for i in found] == [
        ("7", "T7", "https://github.com/acme/demo/issues/7", True),
        ("8", "T8", "https://github.com/acme/demo/issues/8", False),
        ("Acme/Other#9", "T9", "https://github.com/Acme/Other/issues/9", False)]         # another repository's: kept, under its full name
    assert [c[:2] for c in calls[1:]] == [("GET", "/repos/acme/demo/issues/1/dependencies/blocked_by?per_page=100"), ("GET", "/more?page=2")]
    # A closed issue still counts: the issue it holds back is asked about, not taken to have none.
    assert [(i.id, i.open) for i in tracker.blocked_by(two)] == [("8", False)]
    assert tracker.blocked_by(three) == [] and calls[-1][1] == "/repos/acme/demo/issues/3/dependencies/blocked_by?per_page=100"
    assert len(calls) == 5

    # Without repository_url, the issue's web address says which repository it is in.
    tracker, calls = _github(monkeypatch, [([{"number": 4, "html_url": "https://github.com/acme/other/issues/4", "state": "open"},
                                             {"number": 5, "html_url": "https://github.com/ACME/demo/issues/5", "state": "open"}], {})])
    assert [i.id for i in tracker.blocked_by(base.Issue("1", "T1", "", "u/1"))] == ["acme/other#4", "5"]


def test_github_reads_an_issue_in_another_repository_and_raises_when_it_cannot(monkeypatch):
    tracker, calls = _github(monkeypatch, [
        (_raw_issue(9, (0, 0), repo="acme/other", state="closed"), {}), _refusal(404), _refusal(410, "Gone"),
        (_raw_issue(5), {}), _refusal(404)])
    issue = tracker.get_issue("acme/other#9")
    assert (issue.id, issue.title, issue.url, issue.open, issue.blockers) == ("acme/other#9", "T9", "https://github.com/acme/other/issues/9", False, [])
    # Not found may only mean the token can't see that repository: that is not "no such issue".
    for missing in ("acme/secret#3", "acme/other#4"):
        with pytest.raises(http.HttpError):
            tracker.get_issue(missing)
    assert tracker.get_issue("Acme/Demo#5").id == "5" and tracker.get_issue("6") is None     # its own repository: as before
    assert [c[:2] for c in calls] == [
        ("GET", "/repos/acme/other/issues/9"), ("GET", "/repos/acme/secret/issues/3"), ("GET", "/repos/acme/other/issues/4"),
        ("GET", "/repos/acme/demo/issues/5"), ("GET", "/repos/acme/demo/issues/6")]
    assert (tracker.ref("acme/other#9"), tracker.ref("acme/demo#5"), tracker.ref("5")) == ("acme/other#9", "#5", "#5")
    assert tracker.closing_note("acme/other#9", "u") == "Closes acme/other#9"

    # Its dependencies are read from that repository too.
    tracker, calls = _github(monkeypatch, [([_raw_issue(2, repo="acme/other")], {})])
    assert [i.id for i in tracker.blocked_by(base.Issue("acme/other#9", "T9", "", "u/9"))] == ["acme/other#2"]
    assert calls[0][1] == "/repos/acme/other/issues/9/dependencies/blocked_by?per_page=100"


def test_an_item_keeps_waiting_for_an_issue_in_another_repository_that_cannot_be_read(project, monkeypatch, capsys):
    from factory import dispatch
    waiting = {"deps": ["acme/other#9"]}
    _github(monkeypatch, [_refusal(404)])
    assert dispatch._deps_done(project, waiting, {}) is False and "could not check dependency acme/other#9" in capsys.readouterr().out
    _github(monkeypatch, [(_raw_issue(9, repo="acme/other"), {})])
    assert dispatch._deps_done(project, waiting, {}) is False            # read, and still open
    _github(monkeypatch, [(_raw_issue(9, repo="acme/other", state="closed"), {})])
    assert dispatch._deps_done(project, waiting, {}) is True


def test_github_links_an_issue_to_the_one_it_waits_for(monkeypatch):
    tracker, calls = _github(monkeypatch, [(_raw_issue(2), {}), (_raw_issue(1, (1, 1)), {"Location": "x"})])
    tracker.add_dependency("1", "2")
    assert calls == [("GET", "/repos/acme/demo/issues/2", None),
                     ("POST", "/repos/acme/demo/issues/1/dependencies/blocked_by", {"issue_id": 1002})]   # its database id, not its number

    # The blocking issue is in another repository.
    tracker, calls = _github(monkeypatch, [(_raw_issue(9, repo="acme/other"), {}), (_raw_issue(1, (1, 1)), {})])
    tracker.add_dependency("1", "acme/other#9")
    assert calls == [("GET", "/repos/acme/other/issues/9", None),
                     ("POST", "/repos/acme/demo/issues/1/dependencies/blocked_by", {"issue_id": 1009})]

    # Already linked: GitHub refuses the second link, and the link it has is the one asked for.
    tracker, calls = _github(monkeypatch, [(_raw_issue(2), {}), _refusal(422, "Validation Failed"), ([_raw_issue(7), _raw_issue(2)], {})])
    tracker.add_dependency("1", "2")
    assert [c[:2] for c in calls] == [("GET", "/repos/acme/demo/issues/2"), ("POST", "/repos/acme/demo/issues/1/dependencies/blocked_by"),
                                      ("GET", "/repos/acme/demo/issues/1/dependencies/blocked_by?per_page=100")]


def test_github_says_why_it_could_not_link_two_issues(monkeypatch):
    def refused(responses, blocking="2"):
        tracker, calls = _github(monkeypatch, responses)
        with pytest.raises(DependencyError) as raised:
            tracker.add_dependency("1", blocking)
        assert not responses
        return str(raised.value), calls

    reason, calls = refused([_refusal(404)])
    assert reason == "#2 doesn't exist" and len(calls) == 1                           # nothing is sent for an issue that isn't there
    reason, _ = refused([_refusal(404)], blocking="acme/other#9")
    assert reason == "acme/other#9 doesn't exist, or the factory's GitHub token can't read acme/other"
    reason, _ = refused([_refusal(403, "Resource not accessible by personal access token")], blocking="acme/other#9")
    assert reason == "the factory's GitHub token isn't allowed to read acme/other#9: it needs read access to Issues on acme/other"

    # The token may read issues but not write them.
    reason, calls = refused([(_raw_issue(2), {}), _refusal(403, "Resource not accessible by personal access token")])
    assert reason == ("the factory's GitHub token isn't allowed to set dependencies on acme/demo: it needs read and write access "
                      "to Issues there (a fine-grained token's \"Issues\" permission, a classic token's 'repo' scope)")
    assert calls[-1] == ("POST", "/repos/acme/demo/issues/1/dependencies/blocked_by", {"issue_id": 1002})
    # No such endpoint for this issue.
    for status in (404, 410):
        reason, _ = refused([(_raw_issue(2), {}), _refusal(status)])
        assert reason.startswith(f"GitHub has no dependencies to set for #1 (HTTP {status}): the issue doesn't exist, acme/demo doesn't have "
                                 "issue dependencies, or the factory's GitHub token lacks read and write access to Issues")
    # GitHub refuses the link itself, and it isn't there: its own words are the reason.
    reason, calls = refused([(_raw_issue(2), {}), _refusal(422, "Validation Failed", errors=[{"message": "That would be a cycle"}, "and more"]),
                             ([_raw_issue(7)], {})])
    assert reason == "GitHub wouldn't make #1 wait for #2: Validation Failed; That would be a cycle; and more" and len(calls) == 3
    reason, _ = refused([(_raw_issue(2), {}), http.HttpError(422, "<html>no</html>", "u"), ([], {})])
    assert reason == "GitHub wouldn't make #1 wait for #2: HTTP 422"

    # Anything else is not a reason a link can't be made: a rate limit passes, a server error is retried.
    for failure in (_refusal(403, "You have exceeded a secondary rate limit"), _refusal(502, "Bad Gateway")):
        for responses in ([failure], [(_raw_issue(2), {}), failure]):
            tracker, _ = _github(monkeypatch, list(responses))
            with pytest.raises(http.HttpError):
                tracker.add_dependency("1", "2")


def test_a_changed_github_dependency_is_an_event_of_its_own_and_webhooks_ask_for_it():
    from cli import factory as factory_cli
    from desktop import factory_api
    n = github.normalize_webhook
    repository = {"full_name": "acme/demo", "url": "https://api.github.com/repos/acme/demo"}
    waiting, blocking = _raw_issue(3, (1, 1)), _raw_issue(9, repo="acme/other")
    for action in ("blocked_by_added", "blocked_by_removed", "blocking_added", "blocking_removed"):
        payload = {"action": action, "blocked_issue_id": 1003, "blocked_issue": waiting, "blocking_issue_id": 1009,
                   "blocking_issue": blocking, "repository": repository}
        assert n("issue_dependencies", payload) == {"kind": "issue_changed", "issue_id": "3"}
    # Sent to the blocking issue's repository: the issue that waits is somewhere else, so no issue of this one is named.
    elsewhere = {"action": "blocking_added", "blocked_issue": _raw_issue(3, repo="acme/other"), "blocking_issue": _raw_issue(9),
                 "repository": repository}
    assert n("issue_dependencies", elsewhere) == {"kind": "issue_changed"}
    assert n("issue_dependencies", {"action": "blocked_by_added", "repository": repository}) == {"kind": "issue_changed"}
    for events in (factory_api.WEBHOOK_EVENTS, factory_cli.WEBHOOK_EVENTS):
        assert events == ["issues", "issue_dependencies", "issue_comment", "pull_request", "pull_request_review", "check_suite"]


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
