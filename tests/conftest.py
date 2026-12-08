import os
import tempfile

# Before anything imports factory.config / agent.workspace.
os.environ.update({
    # FACTORY_REGION too: the sandbox runtime sets it, and factory.config prefers it over AWS_REGION.
    "FACTORY_REGION": "us-west-2",
    "AWS_REGION": "us-west-2", "AWS_DEFAULT_REGION": "us-west-2", "AWS_ACCESS_KEY_ID": "test",
    "AWS_SECRET_ACCESS_KEY": "test", "FACTORY_TABLE": "factory-test", "FACTORY_BUCKET": "",
    "WORKSPACE_ROOT": tempfile.mkdtemp(prefix="cloudagent-test-"),
})
# The sandbox code sets a global git identity; keep that away from the developer's own ~/.gitconfig.
os.environ["GIT_CONFIG_GLOBAL"] = os.path.join(os.environ["WORKSPACE_ROOT"], "gitconfig")
os.environ.pop("AWS_PROFILE", None)
os.environ.pop("GITHUB_TOKEN", None)
os.environ.pop("GITHUB_TOKEN_SECRET_ID", None)
# The sandbox runtime sets it, and with it baseline results are shared between runs (agent/baseline.py).
# Tests that want that set it themselves.
os.environ.pop("FACTORY_IMAGE_ID", None)

import boto3  # noqa: E402
import pytest  # noqa: E402
from moto import mock_aws  # noqa: E402

from factory import metrics, store, trackers  # noqa: E402
from factory.trackers.base import DependencyError, Issue, Tracker  # noqa: E402


@pytest.fixture(autouse=True)
def quiet_metrics(monkeypatch):
    monkeypatch.setattr(metrics, "emit", lambda *a, **k: None)


@pytest.fixture
def table():
    """An empty factory table with the same keys and index as deploy/factory.yaml."""
    with mock_aws():
        boto3.client("dynamodb", region_name="us-west-2").create_table(
            TableName="factory-test", BillingMode="PAY_PER_REQUEST",
            AttributeDefinitions=[{"AttributeName": n, "AttributeType": "S"} for n in ("pk", "sk", "gsi1pk", "gsi1sk")],
            KeySchema=[{"AttributeName": "pk", "KeyType": "HASH"}, {"AttributeName": "sk", "KeyType": "RANGE"}],
            GlobalSecondaryIndexes=[{
                "IndexName": "status-index", "Projection": {"ProjectionType": "ALL"},
                "KeySchema": [{"AttributeName": "gsi1pk", "KeyType": "HASH"}, {"AttributeName": "gsi1sk", "KeyType": "RANGE"}],
            }],
        )
        store.reset()
        yield store
        store.reset()


class FakeTracker(Tracker):
    """An in-memory tracker that records what the factory did to it.

    It has dependency links, as a tracker with `can_depend` does. `block` and `unblock` are a person
    using the tracker's own controls; `add_dependency` is the factory. Set `can_depend` to False (here
    or on the instance) for a tracker without them: it then answers as the base class does."""
    kind = "fake"
    can_depend = True

    def __init__(self, project=None, can_depend=True):
        super().__init__(project or {}, {})
        self.can_depend = can_depend
        self.issues: dict[str, Issue] = {}
        self.outside: dict[str, Issue] = {}         # issues a link can point at that aren't this project's: see add_outside
        self.links: dict[str, list[str]] = {}       # issue id -> the ids of the issues it waits for
        self.link_errors: dict[str, str] = {}       # blocking id -> why add_dependency refuses to link to it
        self.comments: list[tuple[str, str]] = []
        self.closed: list[tuple[str, str]] = []
        self.log: list[tuple] = []                  # ("create", id), ("link", id, blocking id), ("label", id, label), in the order they happened
        self.next_id = 100

    def add(self, issue_id, title="Do a thing", body="", labels=("factory",), open=True, priority=None):
        self.issues[str(issue_id)] = Issue(str(issue_id), title, body, f"https://t/{issue_id}", list(labels), open, priority)
        return self.issues[str(issue_id)]

    def list_issues(self, label):
        return [i for i in self.issues.values() if i.open and label in i.labels]

    def add_outside(self, issue_id, title="Somewhere else", open=True):
        """An issue outside the project (another repository, another team): never listed, but it can
        be read, linked to, and is open or closed on its own."""
        self.outside[str(issue_id)] = Issue(str(issue_id), title, "", f"https://elsewhere/{issue_id}", [], open, None)
        return self.outside[str(issue_id)]

    def get_issue(self, issue_id):
        return self.issues.get(str(issue_id)) or self.outside.get(str(issue_id))

    def comment(self, issue_id, text):
        self.comments.append((str(issue_id), text))

    def add_label(self, issue_id, label):
        if label not in self.issues[str(issue_id)].labels:
            self.issues[str(issue_id)].labels.append(label)
        self.log.append(("label", str(issue_id), label))

    def block(self, issue_id, by):
        """A person links the two in the tracker: `issue_id` now waits for `by`."""
        assert self.get_issue(issue_id) and self.get_issue(by), f"the fake tracker has no issue {issue_id} or no issue {by}"
        waits_for = self.links.setdefault(str(issue_id), [])
        if str(by) not in waits_for:
            waits_for.append(str(by))

    def unblock(self, issue_id, by):
        """A person removes that link."""
        if str(by) in self.links.get(str(issue_id), []):
            self.links[str(issue_id)].remove(str(by))

    def blocked_by(self, issue):
        if not self.can_depend:
            return super().blocked_by(issue)
        return [self.get_issue(blocking_id) for blocking_id in self.links.get(issue.id, [])]

    def add_dependency(self, issue_id, blocking_id):
        if not self.can_depend:
            return super().add_dependency(issue_id, blocking_id)
        if str(blocking_id) in self.link_errors:
            raise DependencyError(self.link_errors[str(blocking_id)])
        for ident in (issue_id, blocking_id):
            if not self.get_issue(ident):
                raise DependencyError(f"there is no issue {self.ref(ident)}")
        self.block(issue_id, blocking_id)
        self.log.append(("link", str(issue_id), str(blocking_id)))

    can_close = True

    def close_issue(self, issue_id, completed=False):
        self.issues[str(issue_id)].open = False
        self.closed.append((str(issue_id), "completed" if completed else "not_planned"))

    def remove_label(self, issue_id, label):
        if label in self.issues[str(issue_id)].labels:
            self.issues[str(issue_id)].labels.remove(label)

    def create_issue(self, title, body, labels, parent_id=None):
        self.next_id += 1
        self.log.append(("create", str(self.next_id)))
        return self.add(self.next_id, title, body, labels)

    def ref(self, issue_id):
        return f"#{issue_id}"


@pytest.fixture
def tracker(monkeypatch):
    fake = FakeTracker()
    monkeypatch.setattr(trackers, "for_project", lambda project: fake)
    return fake


@pytest.fixture
def project(table):
    p = {"id": "demo", "repo_url": "https://github.com/acme/demo", "tracker": {"type": "github"}, "max_agents": 2}
    store.put_project(p)
    return store.get_project("demo")


@pytest.fixture(autouse=True)
def fresh_desktop_caches():
    """What the desktop app remembers between calls (the backlog, issues it just closed) is kept on the class."""
    from desktop.factory_api import FactoryApi
    FactoryApi._factory_backlogs, FactoryApi._factory_closed, FactoryApi._factory_conflict_checks = {}, {}, {}


@pytest.fixture(autouse=True)
def cloud_table_handles(monkeypatch):
    """The desktop app gives the table handles of its process limits (store.CLIENT_CONFIG, set by FactoryApi._factory).
    A test that ran it doesn't leave them on for the next: the cloud side's tests get the cloud side's handle."""
    monkeypatch.setattr(store, "CLIENT_CONFIG", None)


@pytest.fixture(autouse=True)
def no_uv(monkeypatch):
    """Check detection prefers uv when the machine has it (agent/checks.py). Tests see a machine
    without it, whatever is installed here, so the commands they expect are the same everywhere."""
    import shutil
    real = shutil.which
    monkeypatch.setattr(shutil, "which", lambda name, *args, **kwargs: None if name == "uv" else real(name, *args, **kwargs))


# Parts of the app rise into place when they first show. A page laid out for a test starts where they end up.
ARRIVED = """document.addEventListener("DOMContentLoaded", () => {
  const style = document.createElement("style");
  style.textContent = "*, *::before, *::after { animation-duration: 0s !important; animation-delay: 0s !important; }";
  document.head.append(style);
});"""


@pytest.fixture(scope="module")
def browser():
    """A headless Chromium for the tests that lay the desktop app's real pages out. Skipped where
    Playwright has no browser to run."""
    sync_api = pytest.importorskip("playwright.sync_api")
    with sync_api.sync_playwright() as p:
        try:
            chromium = p.chromium.launch()
        except sync_api.Error as e:
            pytest.skip(f"no Chromium for Playwright: {str(e).splitlines()[0]}")
        new_page = chromium.new_page

        def arrived_page(**options):
            page = new_page(**options)
            page.add_init_script(ARRIVED)
            return page

        chromium.new_page = arrived_page
        yield chromium
        chromium.close()
