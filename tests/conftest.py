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
