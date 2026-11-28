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
# The sandbox runtime sets it, and with it agent.baseline shares check results between runs. The tests
# that want that (the `counted` fixture) say so themselves.
os.environ.pop("FACTORY_IMAGE_ID", None)

import boto3  # noqa: E402
import pytest  # noqa: E402
from moto import mock_aws  # noqa: E402

from factory import metrics, store, trackers  # noqa: E402
from factory.trackers.base import Issue, Tracker  # noqa: E402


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
    """An in-memory tracker that records what the factory did to it."""
    kind = "fake"

    def __init__(self, project=None):
        super().__init__(project or {}, {})
        self.issues: dict[str, Issue] = {}
        self.comments: list[tuple[str, str]] = []
        self.closed: list[tuple[str, str]] = []
        self.next_id = 100

    def add(self, issue_id, title="Do a thing", body="", labels=("factory",), open=True, priority=None):
        self.issues[str(issue_id)] = Issue(str(issue_id), title, body, f"https://t/{issue_id}", list(labels), open, priority)
        return self.issues[str(issue_id)]

    def list_issues(self, label):
        return [i for i in self.issues.values() if i.open and label in i.labels]

    def get_issue(self, issue_id):
        return self.issues.get(str(issue_id))

    def comment(self, issue_id, text):
        self.comments.append((str(issue_id), text))

    def add_label(self, issue_id, label):
        if label not in self.issues[str(issue_id)].labels:
            self.issues[str(issue_id)].labels.append(label)

    can_close = True

    def close_issue(self, issue_id, completed=False):
        self.issues[str(issue_id)].open = False
        self.closed.append((str(issue_id), "completed" if completed else "not_planned"))

    def remove_label(self, issue_id, label):
        if label in self.issues[str(issue_id)].labels:
            self.issues[str(issue_id)].labels.remove(label)

    def create_issue(self, title, body, labels, parent_id=None):
        self.next_id += 1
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
