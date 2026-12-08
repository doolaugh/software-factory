"""What is behind the Factory view's connection check gives up early: CloudFormation's stack lookup and the
factory's table, as the desktop app asks them. The cloud side's table handle is the one it always was."""

import threading
import time

import boto3
import pytest
from botocore.exceptions import ClientError, ConnectTimeoutError, EndpointConnectionError
from moto.core.botocore_stubber import BotocoreStubber

from desktop import factory_api
from desktop.factory_api import AWS_LIMITS, FactoryApi
from desktop.setup_api import apply_aws
from factory import config, store

ATTEMPTS = AWS_LIMITS.retries["total_max_attempts"]
LIMITS = (AWS_LIMITS.connect_timeout, AWS_LIMITS.read_timeout, ATTEMPTS)


def limits(client) -> tuple:
    made = client.meta.config
    return made.connect_timeout, made.read_timeout, made.retries.get("total_max_attempts")


def on_another_thread(fn):
    got = {}
    thread = threading.Thread(target=lambda: got.update(result=fn()))
    thread.start()
    thread.join(10)
    return got["result"]


@pytest.fixture
def deployed(table, monkeypatch):
    """A deployed factory, as the app finds it when it starts: a stack in us-west-2 whose outputs name the table, and
    nothing looked up yet. `deployed.clients` is every client the app's factory side makes, by service: the ones boto
    makes for it. CloudFormation's answers what the stack lookup asks without a request, until `deployed.answers` is
    False: then the lookup goes out as it would."""
    for name in ("REGION", "TABLE_NAME", "BUCKET_NAME"):                 # the app changes these; put them back afterwards
        monkeypatch.setattr(config, name, getattr(config, name))
    for name in ("AWS_REGION", "AWS_DEFAULT_REGION", "GITHUB_TOKEN_SECRET_ID"):
        monkeypatch.setenv(name, "us-west-2" if "REGION" in name else "cloudagent/github-token")
    monkeypatch.delenv("FACTORY_STACK", raising=False)
    monkeypatch.setattr(FactoryApi, "_factory_stack", None)
    store.put_project({"id": "demo", "repo_url": "https://github.com/acme/demo"})

    class Deployed:
        clients: dict = {}
        answers = True

    def stack(region, name):
        if region != "us-west-2":
            raise ClientError({"Error": {"Code": "ValidationError", "Message": f"Stack with id {name} does not exist"}}, "DescribeStacks")
        return {"Stacks": [{"Outputs": [{"OutputKey": "TableName", "OutputValue": "factory-test"}]}]}

    client = boto3.client

    def recorded(service, *args, **kwargs):
        made = Deployed.clients[service] = client(service, *args, **kwargs)
        if service == "cloudformation" and Deployed.answers:
            made.describe_stacks = lambda StackName: stack(made.meta.region_name, StackName)
        return made

    monkeypatch.setattr(factory_api.boto3, "client", recorded)
    yield Deployed
    monkeypatch.undo()                  # the environment first: the default session is made from it
    boto3.setup_default_session()


def test_the_limits_keep_a_failed_check_under_about_ten_seconds():
    connect, read, attempts = LIMITS
    backoff = 1 * (attempts - 1)                                          # under a second before each retry, at the worst
    assert attempts >= 1 and connect * attempts + backoff <= 10           # no endpoint can be connected to
    assert read * attempts + backoff <= 11 and max(connect, read) < 60    # connected, and no answer


def test_the_stack_lookup_and_every_table_handle_of_the_desktop_app_carry_the_limits(deployed):
    api = FactoryApi()
    assert store.CLIENT_CONFIG is None and limits(store.table().meta.client) == (60, 60, None)      # a handle from before the app asked
    overview = api.factory_overview()
    assert overview["connected"] and [p["id"] for p in overview["projects"]] == ["demo"]
    assert limits(deployed.clients["cloudformation"]) == LIMITS == (3, 5, 2)
    mine = store.table()
    assert limits(mine.meta.client) == LIMITS                             # the earlier handle was replaced, not kept
    assert limits(on_another_thread(store.table).meta.client) == LIMITS

    store.reset()
    assert store.table() is not mine
    assert limits(store.table().meta.client) == limits(on_another_thread(store.table).meta.client) == LIMITS

    apply_aws("", "us-east-2")                                            # the setup wizard: another account or region
    assert api.factory_overview()["connected"] is False                   # nothing is deployed there
    assert limits(deployed.clients["cloudformation"]) == LIMITS and deployed.clients["cloudformation"].meta.region_name == "us-east-2"
    for handle in (store.table(), on_another_thread(store.table)):
        assert handle is not mine and handle.meta.client.meta.region_name == "us-east-2" and limits(handle.meta.client) == LIMITS
    apply_aws("", "us-west-2")
    assert api.factory_overview()["connected"] and limits(store.table().meta.client) == LIMITS


def test_a_table_handle_made_without_the_desktops_setting_is_built_as_before_with_botos_own_limits(table, monkeypatch):
    resource, calls = boto3.resource, []

    def recorded(*args, **kwargs):
        calls.append((args, kwargs))
        return resource(*args, **kwargs)

    monkeypatch.setattr(store.boto3, "resource", recorded)
    assert store.CLIENT_CONFIG is None
    store.reset()
    handles = [store.table(), on_another_thread(store.table)]
    assert calls == [(("dynamodb",), {"region_name": "us-west-2"})] * 2   # no `config` at all
    untouched = resource("dynamodb", region_name="us-west-2").meta.client.meta.config
    for handle in handles:
        made = handle.meta.client.meta.config
        assert (made.connect_timeout, made.read_timeout, made.retries) == (untouched.connect_timeout, untouched.read_timeout, untouched.retries)
        assert limits(handle.meta.client) == (60, 60, None)


@pytest.mark.parametrize("service", ["cloudformation", "dynamodb"])
@pytest.mark.parametrize("error", [ConnectTimeoutError, EndpointConnectionError])
def test_the_overview_says_so_when_aws_cannot_be_reached_and_stops_asking(deployed, monkeypatch, service, error):
    """Nothing answers for one of the two services: the stack lookup, or the table once the stack is known.
    The request fails where a real one does, on its way out, so boto's own retries are part of what is counted."""
    api = FactoryApi()
    assert api.factory_overview()["connected"]                            # the stack is known and cached from here on
    if service == "cloudformation":                                       # ...unless it is the lookup that fails
        monkeypatch.setattr(FactoryApi, "_factory_stack", None)
        deployed.answers = False
    answer, asked = BotocoreStubber.process_request, []

    def unreachable(self, request):
        if f"//{service}." not in request.url:
            return answer(self, request)
        asked.append(request.url)
        raise error(endpoint_url=request.url)

    monkeypatch.setattr(BotocoreStubber, "process_request", unreachable)
    started = time.monotonic()
    overview = api.factory_overview()                                     # reports it, and does not raise
    assert overview["connected"] is False and overview["projects"] == [] and overview["error"]
    assert f"{service}.us-west-2" in overview["error"]                    # the real error: which endpoint, and that it was not reached
    assert len(asked) == ATTEMPTS == 2                                    # the first request that failed, tried twice, and nothing after it
    assert time.monotonic() - started < 5                                 # no waiting between the two beyond the backoff
