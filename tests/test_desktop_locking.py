"""What the desktop app's factory API does when calls overlap: each call from the UI runs on its own thread.

An action (anything that changes the factory) runs alone, start to finish. What only reads never waits
for one, even while it is in the middle of its tracker requests."""

import sys
import threading
import time

import boto3
import pytest
from moto.core.botocore_stubber import BotocoreStubber

from desktop import factory_api
from desktop.factory_api import FactoryApi
from desktop.setup_api import apply_aws
from factory import config, store, sync

OUTPUTS = {"WebhookUrl": "https://hooks.example/webhook/", "WebhookSecretId": "cloudagent/factory/webhook-secret",
           "TableName": "factory-test", "DashboardUrl": "https://console.example/dash"}
WAIT = 10       # seconds before a call that should have returned counts as stuck; nothing here takes that long when it works


@pytest.fixture
def api(project, tracker, monkeypatch):
    monkeypatch.setattr(FactoryApi, "_factory", lambda self: OUTPUTS)
    tracker.list_backlog = lambda label, limit=100: [i for i in list(tracker.issues.values()) if i.open and label not in i.labels]
    return FactoryApi()


def start(fn, *args):
    """Call `fn` on a thread of its own, as the UI does. `finish` gives what it returned, or raises what it raised."""
    call = {"done": threading.Event()}

    def run():
        try:
            call["result"] = fn(*args)
        except BaseException as exc:  # noqa: BLE001 - handed to the test
            call["error"] = exc
        finally:
            call["done"].set()

    threading.Thread(target=run, daemon=True).start()
    return call


def finish(call, timeout=WAIT):
    assert call["done"].wait(timeout), "the call did not return"
    if "error" in call:
        raise call["error"]
    return call.get("result")


class Gate:
    """A request that doesn't answer until the test lets it."""

    def __init__(self):
        self.reached, self.opened = threading.Event(), threading.Event()

    def wait(self):
        self.reached.set()
        assert self.opened.wait(WAIT), "the test never let the request answer"


@pytest.fixture
def slow_label(tracker, monkeypatch):
    """The tracker takes its time over the first label it is asked to add: the middle of an action."""
    gate, add_label = Gate(), tracker.add_label

    def slow(issue_id, label):
        if not gate.reached.is_set():
            gate.wait()
        return add_label(issue_id, label)

    monkeypatch.setattr(tracker, "add_label", slow)
    return gate


def test_the_board_the_panel_and_the_overview_load_while_an_action_waits_for_the_tracker(api, tracker, slow_label):
    tracker.add(1, "Accounts", labels=("factory", "prd"))
    sync.sync_project(store.get_project("demo"))
    for n in (10, 11):
        tracker.add(n, f"Sub-task {n}", labels=("factory:proposed",))
    store.update_unlocked("demo", "1", (store.READY,), status=store.PLANNED, plan_issues={"a": "10", "b": "11"})
    tracker.add(2, "Someday", labels=())

    release = start(api.factory_approve, "demo", "1")       # the plan is being released...
    assert slow_label.reached.wait(WAIT)                    # ...and is waiting for the tracker to label the first sub-task

    def reads():                                            # the person closes the panel, opens it again and looks around
        return {"item": api.factory_item("demo", "1"), "board": api.factory_board("demo"), "overview": api.factory_overview(),
                "activity": api.factory_activity("demo"), "done": api.factory_done("demo"), "backlog": api.factory_backlog("demo"),
                "issue": api.factory_issue("demo", "10")}

    seen = finish(start(reads))
    assert not release["done"].is_set()                     # all of it while the release was still out
    assert seen["item"]["status"] == store.PLANNED and [p["item_id"] for p in seen["item"]["plan_detail"]] == ["10", "11"]
    assert [i["item_id"] for i in seen["board"]["items"]] == ["1"]
    assert seen["overview"]["connected"] and seen["overview"]["needs"][0]["kind"] == "plan"
    assert seen["activity"] and seen["done"] == [] and "2" in [i["id"] for i in seen["backlog"]["issues"]]
    assert seen["issue"]["title"] == "Sub-task 10"

    slow_label.opened.set()
    assert finish(release) == {"released": 2, "failed": []}
    assert {i["item_id"] for i in api.factory_board("demo")["items"]} == {"1", "10", "11"}


def test_two_actions_started_together_run_one_after_the_other(api, tracker, slow_label):
    tracker.add(2, "Someday", labels=())
    first = start(api.factory_hand_off, "demo", "2")
    assert slow_label.reached.wait(WAIT)                    # the hand-off is waiting for the tracker
    second = start(api.factory_create_issue, "demo", "Add login")
    again = start(api.factory_hand_off, "demo", "2")        # and the button was pressed twice
    time.sleep(0.2)
    # Neither has started: nothing was asked of the tracker, nothing written, and neither has returned.
    assert tracker.log == [] and store.list_items("demo") == []
    assert not (first["done"].is_set() or second["done"].is_set() or again["done"].is_set())

    slow_label.opened.set()
    made = finish(second)["item_id"]
    assert finish(first) is None and finish(again) is None
    # Each ran whole: the first one's label was on before anything of the others' reached the tracker.
    assert tracker.log[0] == ("label", "2", "factory") and ("create", made) in tracker.log[1:]
    assert {i["item_id"] for i in store.list_items("demo")} == {"2", made}
    # The second press found the issue already handed over: still one item, queued once.
    assert [e["kind"] for e in store.list_events("demo", "2")].count("queued") == 1


def test_a_backlog_read_while_an_action_changed_it_is_not_what_the_next_look_gets(api, tracker):
    """The tracker's list is kept for some seconds. One that was asked for before an issue was handed over,
    and answered after, still has that issue in it: it is shown this once, and not kept."""
    tracker.add(2, "Someday", labels=())
    tracker.add(3, "Later", labels=())
    slow, listed, list_backlog = Gate(), [], tracker.list_backlog

    def slow_list(label, limit=100):
        found = list_backlog(label, limit)
        listed.append([i.id for i in found])
        if len(listed) == 1:
            slow.wait()                                     # the tracker has read its list, and takes its time sending it
        return found

    tracker.list_backlog = slow_list
    looking = start(api.factory_backlog, "demo")
    assert slow.reached.wait(WAIT)
    api.factory_hand_off("demo", "2")                       # not held up by the backlog being read
    slow.opened.set()
    assert [i["id"] for i in finish(looking)["issues"]] == ["3"] and listed == [["2", "3"]]    # issue 2 is on the board by now
    assert [i["id"] for i in api.factory_backlog("demo")["issues"]] == ["3"] and listed[1:] == [["3"]]      # asked again
    assert [i["id"] for i in api.factory_backlog("demo")["issues"]] == ["3"] and len(listed) == 2           # and that one is kept


def test_two_views_loading_at_once_ask_github_about_a_conflict_once_and_neither_waits_for_the_other(api, monkeypatch):
    slow, asked = Gate(), []

    def call(self, method, path, body=None):
        asked.append(path)
        slow.wait()
        return {"mergeable": True, "state": "open"}, {}

    monkeypatch.setattr(sync, "code_host", lambda project: type("Host", (), {"call": call})())
    task = api.factory_create_issue("demo", "Attach screenshots")["item_id"]
    store.update_unlocked("demo", task, (store.READY,), status=store.IN_REVIEW, pr_number=23, conflicted=True, conflict_key="h1:b1")

    board = start(api.factory_board, "demo")
    assert slow.reached.wait(WAIT)                          # the board is asking GitHub whether it still conflicts
    assert finish(start(api.factory_item, "demo", task))["conflicted"] is True      # the panel shows what is stored meanwhile
    assert asked == ["/pulls/23"] and not board["done"].is_set()
    slow.opened.set()
    assert [i["conflicted"] for i in finish(board)["items"]] == [False]


# ---- the account and region ---------------------------------------------------

REGIONS = {"us-west-2": "factory-test", "us-east-2": "factory-east"}      # region -> the table of the factory deployed there


class Api(FactoryApi):
    """FactoryApi with the saved settings the window's Api gives it."""

    def __init__(self):
        self.settings = {"region": "us-west-2"}

    def _config(self):
        return self.settings

    def use(self, region):
        """What the setup wizard does when the person picks another account or region."""
        apply_aws("", region)
        self.settings["region"] = region

    def projects(self):
        return [p["id"] for p in self.factory_overview()["projects"]]


@pytest.fixture
def factories(table, monkeypatch):
    """A factory in each of two regions, with one project each, and the app pointed at the first.
    `factories.lookup` is a Gate when the test wants CloudFormation to take its time over a region's stack."""
    for name in ("REGION", "TABLE_NAME", "BUCKET_NAME"):                 # the app changes these; put them back afterwards
        monkeypatch.setattr(config, name, getattr(config, name))
    for name in ("AWS_REGION", "AWS_DEFAULT_REGION", "GITHUB_TOKEN_SECRET_ID"):
        monkeypatch.setenv(name, "us-west-2" if "REGION" in name else "cloudagent/github-token")
    monkeypatch.setattr(FactoryApi, "_factory_stack", None)
    boto3.client("dynamodb", region_name="us-east-2").create_table(
        TableName="factory-east", BillingMode="PAY_PER_REQUEST",
        AttributeDefinitions=[{"AttributeName": n, "AttributeType": "S"} for n in ("pk", "sk")],
        KeySchema=[{"AttributeName": "pk", "KeyType": "HASH"}, {"AttributeName": "sk", "KeyType": "RANGE"}])
    store.put_project({"id": "west", "repo_url": "https://github.com/acme/west"})
    boto3.resource("dynamodb", region_name="us-east-2").Table("factory-east").put_item(
        Item={"pk": "PROJECT", "sk": "east", "id": "east", "repo_url": "https://github.com/acme/east"})

    class CloudFormation:
        lookup: dict = {}       # region -> Gate
        asked: list = []        # the regions whose stack was looked up, in order

        def __init__(self, region):
            self.region = region

        def describe_stacks(self, StackName):
            self.asked.append(self.region)
            if self.region in self.lookup:
                self.lookup.pop(self.region).wait()
            return {"Stacks": [{"Outputs": [{"OutputKey": "TableName", "OutputValue": REGIONS[self.region]}]}]}

    client = boto3.client
    monkeypatch.setattr(factory_api.boto3, "client", lambda service, *args, **kwargs: (
        CloudFormation(kwargs["region_name"]) if service == "cloudformation" else client(service, *args, **kwargs)))
    yield CloudFormation
    monkeypatch.undo()                  # the environment first: the default session is made from it
    boto3.setup_default_session()


def where():
    """The table this thread's handle is for."""
    handle = store.table()
    return handle.meta.client.meta.region_name, handle.name


def test_after_the_account_or_region_is_switched_no_thread_reads_the_previous_ones_table(factories):
    api, switched = Api(), threading.Event()
    before = [threading.Event(), threading.Event()]

    def view(n):                         # a thread that reads before the switch and again after it
        first = (api.projects(), where())
        before[n].set()
        assert switched.wait(WAIT)
        return first, (api.projects(), where())

    views = [start(view, n) for n in (0, 1)]
    assert all(event.wait(WAIT) for event in before)
    api.use("us-east-2")
    switched.set()
    for call in views:
        first, second = finish(call)
        assert first == (["west"], ("us-west-2", "factory-test"))
        assert second == (["east"], ("us-east-2", "factory-east"))       # not the handle it had: that one is the previous region's
    assert (api.projects(), where()) == (["east"], ("us-east-2", "factory-east"))
    api.use("us-west-2")                                                 # and back: nothing of the other region is left behind
    assert finish(start(lambda: (api.projects(), where()))) == (["west"], ("us-west-2", "factory-test"))


def test_a_stack_lookup_answered_after_a_switch_is_not_used(factories):
    """The stack's outputs are read without a lock held. One read for the region that was just left
    must not point the app back at it."""
    api = Api()
    slow = factories.lookup["us-west-2"] = Gate()
    view = start(api.projects)                              # asks CloudFormation about us-west-2's stack, which takes a while
    assert slow.reached.wait(WAIT)
    api.use("us-east-2")
    slow.opened.set()
    assert finish(view) == ["east"]                         # it asked again, where the app now points
    assert factories.asked == ["us-west-2", "us-east-2"]
    assert (config.REGION, config.TABLE_NAME) == ("us-east-2", "factory-east") and api.projects() == ["east"]
    assert factories.asked == ["us-west-2", "us-east-2"]    # and what it found is kept for the next call


# ---- reads during actions -----------------------------------------------------

@pytest.fixture
def one_request_at_a_time(monkeypatch):
    """DynamoDB answers each request on its own, whatever else is going on. The in-process mock isn't safe to
    use from two threads at once (see tests/test_store.py), so it gets the same guarantee: it works through
    one request at a time. The app's side of every call still crosses the others."""
    lock, answer = threading.Lock(), BotocoreStubber.process_request

    def one(self, request):
        with lock:
            return answer(self, request)

    monkeypatch.setattr(BotocoreStubber, "process_request", one)


@pytest.fixture
def often_interrupted():
    """Threads take turns far more often than usual, so a few hundred calls cross each other in many places."""
    usual = sys.getswitchinterval()
    sys.setswitchinterval(1e-4)
    yield
    sys.setswitchinterval(usual)


def test_reads_from_several_threads_never_fail_while_actions_run(factories, tracker, monkeypatch, one_request_at_a_time, often_interrupted):
    monkeypatch.setattr(factory_api, "STACK_CACHE_SECONDS", 0)      # every call looks the stack up and points the app at it again
    monkeypatch.setattr(sync, "code_host", lambda project: type("Host", (), {      # GitHub: the pull request still conflicts
        "call": lambda self, method, path, body=None: ({"mergeable": False, "state": "open"}, {})})())
    tracker.list_backlog = lambda label, limit=100: [i for i in list(tracker.issues.values()) if i.open and label not in i.labels]
    api = Api()
    kept = api.factory_create_issue("west", "Attach screenshots")["item_id"]
    store.update_unlocked("west", kept, (store.READY,), status=store.IN_REVIEW, pr_number=23, conflicted=True, conflict_key="h1:b1")
    for n in range(3):
        tracker.add(n, f"Someday {n}", labels=())
    acting, failures, read = threading.Event(), [], [0]
    acting.set()

    def actions():      # each of these changes the table, the tracker and what the app remembers between calls
        try:
            for n in range(2):
                made = api.factory_create_issue("west", f"Task {n}")["item_id"]
                api.factory_cancel("west", made)
                api.factory_hand_off("west", made)
                api.factory_tell_agent("west", made, "use tabs")
                api.factory_close_issue("west", made)
                api.factory_pause("west", n % 2 == 0)
        finally:
            acting.clear()

    def reads(n):
        views = [lambda: api.factory_board("west"), lambda: api.factory_item("west", kept), api.factory_overview,
                 lambda: api.factory_backlog("west", read[0] % 3 == 0), lambda: api.factory_activity("west"),
                 lambda: api.factory_done("west"), lambda: api.factory_checks("west", kept)]
        while acting.is_set():
            try:
                view = views[(read[0] + n) % len(views)]()
                assert not isinstance(view, dict) or view.get("connected", True), view     # the overview reports trouble, it doesn't raise
            except BaseException as exc:  # noqa: BLE001 - every one of them is the test's result
                failures.append(exc)
            read[0] += 1
            FactoryApi._factory_conflict_checks.clear()         # every look at the conflicting item asks GitHub again

    acted = start(actions)
    readers = [start(reads, n) for n in range(4)]
    finish(acted, 60)
    for reader in readers:
        finish(reader)
    assert failures == [] and read[0] > 20
    assert api.factory_item("west", kept)["conflicted"] and api.factory_done("west") == []
