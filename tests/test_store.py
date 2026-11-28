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
