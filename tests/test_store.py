"""The lock: one winner per item, leases that expire, and fencing."""

import threading
import time

from factory import store


def _item(item_id="1", **fields):
    store.upsert_item("demo", item_id, {"title": "t", "body": "b", **fields})


def test_only_one_of_many_racing_agents_claims_an_item(table, monkeypatch):
    # DynamoDB applies each conditional write atomically; the in-process mock
    # isn't thread-safe, so give it the same guarantee by serializing single
    # writes. The agents still race: which one writes first is up to the scheduler.
    one_write_at_a_time, real_update = threading.Lock(), store._update

    def atomic_update(*args, **kwargs):
        with one_write_at_a_time:
            return real_update(*args, **kwargs)

    monkeypatch.setattr(store, "_update", atomic_update)
    _item()
    winners, barrier = [], threading.Barrier(24)

    def race(n):
        barrier.wait()
        if store.claim_item("demo", "1", f"agent-{n}"):
            winners.append(n)

    threads = [threading.Thread(target=race, args=(n,)) for n in range(24)]
    [t.start() for t in threads]
    [t.join() for t in threads]

    assert len(winners) == 1
    item = store.get_item("demo", "1")
    assert item["status"] == store.CLAIMED and item["lock_owner"] == f"agent-{winners[0]}"
    assert item["fence"] == 1 and item["attempts"] == 1


def test_a_held_item_cannot_be_claimed_or_moved(table):
    _item()
    assert store.claim_item("demo", "1", "a")
    assert store.claim_item("demo", "1", "b") is None
    assert not store.update_unlocked("demo", "1", (store.CLAIMED, store.READY), status=store.DONE)
    assert store.get_item("demo", "1")["lock_owner"] == "a"


def test_a_claim_records_the_slot_only_when_given_one(table):
    _item()
    _item("2")
    with_slot = store.claim_item("demo", "1", "a", slot=1)
    assert with_slot["slot"] == 1 and store.get_item("demo", "1")["slot"] == 1
    assert with_slot["status"] == store.CLAIMED and with_slot["lock_owner"] == "a" and with_slot["fence"] == 1
    without = store.claim_item("demo", "2", "b")
    assert without["status"] == store.CLAIMED and "slot" not in without and "slot" not in store.get_item("demo", "2")
    assert store.claim_item("demo", "1", "c", slot=0) is None     # a lost claim writes nothing
    assert store.get_item("demo", "1")["slot"] == 1


def test_expired_lease_is_reaped_and_the_old_owner_is_fenced_off(table):
    _item()
    first = store.claim_item("demo", "1", "a", ttl=-5)          # a lease that has already run out
    assert store.expire_lock(store.get_item("demo", "1"), store.READY, "sandbox died")
    second = store.claim_item("demo", "1", "b")
    assert second["fence"] == first["fence"] + 1

    # The stalled first agent wakes up: every write it tries must fail.
    assert not store.renew_lock("demo", "1", "a", first["fence"])
    assert not store.update_locked("demo", "1", "a", first["fence"], status=store.IN_REVIEW, release=True)
    assert store.get_item("demo", "1")["lock_owner"] == "b"
    assert store.update_locked("demo", "1", "b", second["fence"], status=store.IN_REVIEW, release=True, pr_number=7)
    done = store.get_item("demo", "1")
    assert done["status"] == store.IN_REVIEW and "lock_owner" not in done


def test_a_renewed_lease_is_not_reaped(table):
    _item()
    claimed = store.claim_item("demo", "1", "a", ttl=-5)
    stale_view = store.get_item("demo", "1")
    assert store.renew_lock("demo", "1", "a", claimed["fence"])
    assert not store.expire_lock(stale_view, store.READY, "x")   # the reaper saw the old lease
    assert store.get_item("demo", "1")["lock_owner"] == "a"


def test_sync_refresh_never_disturbs_a_working_agent(table):
    _item(priority=5)
    claimed = store.claim_item("demo", "1", "a")
    before = store.upsert_item("demo", "1", {"title": "edited", "body": "b2", "priority": 1, "kind": "prd"})
    after = store.get_item("demo", "1")
    assert before["status"] == store.CLAIMED
    assert after["title"] == "edited" and after["status"] == store.CLAIMED and after["fence"] == claimed["fence"]
    assert after["kind"] == "task"                                # kind can't change once work started


def test_ready_items_come_back_by_priority_then_age(table):
    _item("low", priority=8)
    time.sleep(1.1)
    _item("urgent", priority=0)
    _item("normal", priority=5)
    assert [i["item_id"] for i in store.query_status(store.READY)] == ["urgent", "normal", "low"]
    store.claim_item("demo", "urgent", "a")
    assert [i["item_id"] for i in store.query_status(store.READY)] == ["normal", "low"]


def test_slots_cap_concurrency_and_free_themselves(table):
    assert store.acquire_slot("demo", 2, "a") == 0
    assert store.acquire_slot("demo", 2, "b") == 1
    assert store.acquire_slot("demo", 2, "c") is None
    assert store.busy_slots("demo") == 2
    store.release_slot("demo", 0, "someone-else")                 # not the owner: no effect
    assert store.acquire_slot("demo", 2, "c") is None
    store.release_slot("demo", 0, "a")
    assert store.acquire_slot("demo", 2, "c") == 0
    assert store.acquire_slot("demo", 1, "d", ttl=-5) is None
    store.release_slot("demo", 0, "c")
    assert store.acquire_slot("demo", 1, "d", ttl=-5) == 0        # expired lease...
    assert store.acquire_slot("demo", 1, "e") == 0                # ...is taken over


def test_an_items_state_reads_the_phase_only_while_an_agent_holds_it():
    state = store.item_state
    assert state({"status": store.CLAIMED, "phase": "starting"}) == "CLAIMED/starting"
    assert state({"status": store.RUNNING, "phase": "coding"}) == "RUNNING/coding"
    assert state({"status": store.RUNNING}) == "RUNNING"                        # nothing to add
    # In review: is there a pull request, or is a person still to open it?
    assert state({"status": store.IN_REVIEW, "phase": "in review", "pr_number": 7}) == "IN_REVIEW/pull request open"
    waiting = "IN_REVIEW/waiting for a person to open the pull request"
    assert state({"status": store.IN_REVIEW, "phase": "awaiting approval", "pending_pr": {"title": "t"}}) == waiting
    assert state({"status": store.IN_REVIEW, "awaiting_approval": True, "pr_number": None}) == waiting    # the desktop's view
    assert state({"status": store.IN_REVIEW, "pr_number": 7, "awaiting_approval": False, "phase": "awaiting approval"}) \
        == "IN_REVIEW/pull request open"
    assert state({"status": store.IN_REVIEW}) == "IN_REVIEW"                    # neither is known: claim neither
    # Done: how it finished. The phase the last agent left ("in review", "planned") is never repeated.
    assert state({"status": store.DONE, "phase": "in review", "merged": True, "pr_number": 7}) == "DONE/merged"
    assert state({"status": store.DONE, "phase": "planned", "kind": "prd"}) == "DONE/sub-tasks finished"
    assert state({"status": store.DONE, "phase": "in review", "kind": "task", "merged": False}) == "DONE/issue closed"
    assert state({"status": store.DONE}) == "DONE/issue closed"
    # Every other status stands alone, whatever phase is still stored.
    assert state({"status": store.READY, "phase": "failed"}) == "READY"
    assert state({"status": store.PLANNED, "phase": "planned", "kind": "prd"}) == "PLANNED"
    assert state({"status": store.FAILED, "phase": "failed", "error": "x"}) == "FAILED"
    assert state({"status": store.CANCELLED, "phase": "coding"}) == "CANCELLED"
    assert {state({"status": s, "phase": "in review"}).partition("/")[0] for s in store.ALL_STATUSES} == set(store.ALL_STATUSES)


def test_a_status_change_from_outside_the_sandbox_removes_the_phase(table):
    def in_review(item_id):
        _item(item_id)
        claimed = store.claim_item("demo", item_id, "a")
        assert claimed["phase"] == "starting"                                   # claiming still sets it
        assert store.update_locked("demo", item_id, "a", claimed["fence"], status=store.RUNNING, phase="coding")
        assert store.get_item("demo", item_id)["phase"] == "coding"             # the sandbox's own writes are untouched
        assert store.update_locked("demo", item_id, "a", claimed["fence"], status=store.IN_REVIEW, release=True, phase="in review")
        assert store.get_item("demo", item_id)["phase"] == "in review"

    in_review("1")
    assert store.update_unlocked("demo", "1", (store.IN_REVIEW,), status=store.DONE, merged=True, removes=("rework",))
    done = store.get_item("demo", "1")
    assert done["status"] == store.DONE and done["merged"] is True and "phase" not in done

    # A write that leaves the status alone leaves the phase alone too.
    in_review("2")
    assert store.update_unlocked("demo", "2", (store.IN_REVIEW,), conflicted=True)
    assert store.update_unlocked("demo", "2", (store.IN_REVIEW,), removes=("conflicted",))
    assert store.get_item("demo", "2")["phase"] == "in review"
    # A caller that names the phase gets what it asked for, with or without a status.
    assert store.update_unlocked("demo", "2", (store.IN_REVIEW,), phase="awaiting approval")
    assert store.get_item("demo", "2")["phase"] == "awaiting approval"
    assert store.update_unlocked("demo", "2", (store.IN_REVIEW,), status=store.IN_REVIEW, phase="in review", pr_number=9)
    assert store.get_item("demo", "2")["phase"] == "in review"
    assert store.update_unlocked("demo", "2", (store.IN_REVIEW,), status=store.CANCELLED, removes=("phase", "pr_number"))
    assert "phase" not in store.get_item("demo", "2") and "pr_number" not in store.get_item("demo", "2")

    # A write that doesn't apply changes nothing.
    in_review("3")
    assert not store.update_unlocked("demo", "3", (store.READY,), status=store.DONE)
    assert store.get_item("demo", "3")["phase"] == "in review"


def test_taking_an_item_from_its_agent_removes_the_phase(table):
    _item()
    claimed = store.claim_item("demo", "1", "a")
    store.update_locked("demo", "1", "a", claimed["fence"], status=store.RUNNING, phase="coding")
    assert store.revoke_lock(store.get_item("demo", "1"), store.CANCELLED, unlabelling="pending")
    stopped = store.get_item("demo", "1")
    assert stopped["status"] == store.CANCELLED and stopped["unlabelling"] == "pending"
    assert "phase" not in stopped and "lock_owner" not in stopped

    _item("2")
    claimed = store.claim_item("demo", "2", "b", ttl=-5)                        # a lease that has already run out
    assert store.get_item("demo", "2")["phase"] == "starting"
    assert store.expire_lock(store.get_item("demo", "2"), store.READY, "sandbox died")
    reaped = store.get_item("demo", "2")
    assert reaped["status"] == store.READY and reaped["error"] == "sandbox died"
    assert "phase" not in reaped and "lock_owner" not in reaped
    assert store.claim_item("demo", "2", "c")["phase"] == "starting"            # and the next agent starts it afresh

    # A revoke or an expiry that loses its race leaves the item, phase included, as it is.
    _item("3")
    claimed = store.claim_item("demo", "3", "d")
    stale = {**store.get_item("demo", "3"), "fence": 99}
    assert not store.revoke_lock(stale, store.CANCELLED) and not store.expire_lock(store.get_item("demo", "3"), store.READY, "x")
    assert store.get_item("demo", "3")["phase"] == "starting"


def test_a_months_usage_keeps_cached_tokens_apart_and_reads_older_records_without_them(table):
    # A record written before prompt caching was on has no cache counts.
    table.table().put_item(Item={"pk": "USAGE#demo", "sk": "2026-10", "input_tokens": 700, "output_tokens": 350, "runs": 2})
    assert table.get_usage("demo", "2026-10") == {"month": "2026-10", "input_tokens": 700, "output_tokens": 350, "runs": 2,
                                                  "cache_read_tokens": 0, "cache_write_tokens": 0}
    assert table.get_usage("demo", "2026-09") == {"month": "2026-09", "input_tokens": 0, "output_tokens": 0, "runs": 0,
                                                  "cache_read_tokens": 0, "cache_write_tokens": 0}

    # Input tokens are all input, so the cache counts are a part of them and never added to the month's total.
    table.add_usage("demo", 14928, 4, "2026-10", cache_read_tokens=14887, cache_write_tokens=37)
    table.add_usage("demo", 100, 50, "2026-10")                                   # a run that cached nothing
    assert table.get_usage("demo", "2026-10") == {"month": "2026-10", "input_tokens": 15728, "output_tokens": 404, "runs": 4,
                                                  "cache_read_tokens": 14887, "cache_write_tokens": 37}
    table.add_usage("demo", 5, 5, cache_read_tokens=3)
    assert table.get_usage("demo")["cache_read_tokens"] == 3 and table.get_usage("demo")["runs"] == 1     # this month's own record


def test_each_thread_has_its_own_table_handle_and_a_reset_on_any_thread_replaces_them_all(table, monkeypatch):
    """A boto3 resource can't be shared between threads, so `store.table()` gives each its own. `reset()` after a
    change of config reaches every thread: none goes on using a handle made for the table it was pointed at before."""
    asked, reset = threading.Event(), threading.Event()
    seen = {}

    def other_thread():
        seen["first"] = (store.table(), store.table())
        asked.set()
        assert reset.wait(10)
        seen["after"] = store.table()

    thread = threading.Thread(target=other_thread)
    thread.start()
    assert asked.wait(10)
    mine = store.table()
    theirs, again = seen["first"]
    assert mine is store.table() and theirs is again and theirs is not mine      # kept from call to call, one per thread
    assert (theirs.name, mine.name) == ("factory-test", "factory-test")

    monkeypatch.setattr(store.config, "TABLE_NAME", "factory-other")              # the config first, then the reset
    store.reset()
    reset.set()
    thread.join(10)
    assert store.table() is not mine and seen["after"] is not theirs
    assert (store.table().name, seen["after"].name) == ("factory-other", "factory-other")


def test_a_dependency_is_unfinished_until_its_work_is_on_the_branch_the_item_targets():
    def waits(item, by_id, *base):
        return store.unfinished_deps(item, by_id, *base), store.landed_elsewhere(item, by_id, *base)

    # No item has a target branch: what it always was, with or without the project's base branch.
    plain = {
        "1": {"status": store.DONE, "merged": True}, "2": {"status": store.DONE}, "3": {"status": store.IN_REVIEW},
        "4": {"status": store.DONE, "kind": "prd"},
    }
    item = {"deps": ["1", "2", "3", "4", "5", "6", "7"], "deps_info": {"5": {"open": False}, "6": {"open": True}}}
    assert waits(item, plain) == (["3", "6", "7"], {})
    assert waits(item, plain, "main") == (["3", "6", "7"], {})
    assert waits({}, plain) == ([], {}) and waits({"deps": []}, plain, "main") == ([], {})

    by_id = {
        "1": {"status": store.DONE, "merged": True, "target_branch": "try-x"},      # merged into try-x
        "2": {"status": store.DONE, "merged": True},                                # merged into the base branch
        "3": {"status": store.DONE, "target_branch": "try-x"},                      # its issue was closed by hand
        "4": {"status": store.DONE, "kind": "prd", "target_branch": "try-x"},       # a PRD whose sub-tasks are finished
        "5": {"status": store.IN_REVIEW, "target_branch": "try-x"},                 # not finished, on any branch
        "6": {"status": store.DONE, "merged": True, "target_branch": "try-y"},
    }
    deps = {"deps": ["1", "2", "3", "4", "5", "6", "9"], "deps_info": {"9": {"open": False}}}
    on_main, on_try_x = deps, {**deps, "target_branch": "try-x"}
    assert waits(on_main, by_id, "main") == (["1", "5", "6"], {"1": "try-x", "6": "try-y"})
    assert waits(on_try_x, by_id, "main") == (["2", "5", "6"], {"2": "main", "6": "try-y"})
    # The project's base branch is whatever the project says it is.
    assert waits({**deps, "target_branch": "main"}, by_id, "develop") == (["1", "2", "5", "6"], {"1": "try-x", "2": "develop", "6": "try-y"})
    # Without it, an item that has no target branch still does not match one that has.
    assert waits(on_main, by_id) == (["1", "5", "6"], {"1": "try-x", "6": "try-y"})
    assert waits(on_try_x, by_id) == (["2", "5", "6"], {"2": "", "6": "try-y"})

    # Work known to have reached the item's branch since is there, for that branch only.
    by_id["1"]["landed_on"] = ["main"]
    by_id["6"]["landed_on"] = ["release", "try-x"]
    assert waits(on_main, by_id, "main") == (["5", "6"], {"6": "try-y"})
    assert waits(on_try_x, by_id, "main") == (["2", "5"], {"2": "main"})
    assert waits({**deps, "target_branch": "release"}, by_id, "main") == (["1", "2", "5"], {"1": "try-x", "2": "main"})
