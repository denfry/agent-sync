"""The event log and delta sync.

An agent that re-reads the whole board every turn pays context for state it
already knows. The event log exists so it can ask "what happened while I was
working?" instead — which only works if two properties hold.

**The cursor is monotonic and total.** Every state change appends exactly one
event, and it commits in the *same transaction* as the change it describes. An
event visible while its change is not (or the reverse) would make
``--changes-since`` lie, and a reader acting on that lie has no way to notice.

**Falling behind is detectable.** A reader that missed more than a page of
events is told ``truncated`` so it can take a full snapshot, rather than being
handed a partial list that looks complete.

The log is also *bounded*. It is a coordination buffer, not an audit archive:
agents only ever ask for the delta after their cursor, so unbounded growth buys
a fatter database and slower opens and nothing else.
"""

from __future__ import annotations

import pytest

from agent_sync import db, locks, messages, render, tasks


def _types(conn, since=0):
    return [e["type"] for e in db.events_since(conn, since, limit=500)]


# --- the cursor ------------------------------------------------------------- #
def test_latest_seq_is_zero_on_an_empty_log(conn):
    assert db.latest_seq(conn) == 0
    assert db.events_since(conn, 0) == []


def test_every_state_change_appends_exactly_one_event(conn, make_agent):
    make_agent("a")
    start = db.latest_seq(conn)

    task = tasks.create_task(conn, "work", files=["src/a.py"])
    tasks.claim_task(conn, "a", task.id)
    locks.acquire_lock(conn, "a", "src/a.py")
    locks.release_lock(conn, "a", "src/a.py")
    messages.send_message(conn, "a", "all", "hello")
    tasks.complete_task(conn, "a", task.id)

    assert _types(conn, start) == [
        "task.created",
        "task.claimed",
        "lock.acquired",
        "lock.released",
        "message.sent",
        "task.completed",
    ]


def test_the_cursor_only_moves_forward(conn, make_agent):
    make_agent("a")
    seqs = []
    for i in range(5):
        messages.send_message(conn, "a", "all", f"m{i}")
        seqs.append(db.latest_seq(conn))
    assert seqs == sorted(seqs) and len(set(seqs)) == 5


def test_events_since_returns_only_what_is_new(conn, make_agent):
    make_agent("a")
    messages.send_message(conn, "a", "all", "before")
    cursor = db.latest_seq(conn)
    messages.send_message(conn, "a", "all", "after")

    new = db.events_since(conn, cursor)
    assert [e["type"] for e in new] == ["message.sent"]
    assert new[0]["seq"] > cursor


def test_events_can_be_filtered_by_type(conn, make_agent):
    make_agent("a")
    tasks.create_task(conn, "t")
    locks.acquire_lock(conn, "a", "src/a.py")
    only = db.events_since(conn, 0, types=["lock.acquired"])
    assert [e["type"] for e in only] == ["lock.acquired"]


def test_event_data_round_trips_as_json(conn, make_agent):
    make_agent("a")
    locks.acquire_lock(conn, "a", "src/a.py", reason="refactor")
    [event] = db.events_since(conn, 0, types=["lock.acquired"])
    assert event["data"]["reason"] == "refactor"
    assert event["data"]["takeover"] is False
    assert event["subject"] == "src/a.py"
    assert event["agent_id"] == "a"


def test_an_event_and_its_state_change_commit_together(conn, make_agent):
    """A failed operation must leave neither a row nor an event behind."""
    make_agent("a")
    make_agent("b")
    locks.acquire_lock(conn, "a", "src/a.py")
    before = db.latest_seq(conn)

    from agent_sync.errors import LockConflict

    with pytest.raises(LockConflict):
        locks.acquire_lock(conn, "b", "src/a.py")

    assert db.latest_seq(conn) == before, "a refused acquisition logged an event"
    assert locks.active_lock_for(conn, "src/a.py").owner_agent_id == "a"


# --- delta payload ---------------------------------------------------------- #
def test_delta_payload_reports_the_next_cursor(conn, make_agent):
    make_agent("a")
    messages.send_message(conn, "a", "all", "one")
    payload = render.delta_payload(conn, "a", 0)
    assert payload["cursor"] == db.latest_seq(conn)
    assert payload["count"] == len(payload["events"])
    assert payload["truncated"] is False
    assert payload["protocol_version"] == db.PROTOCOL_VERSION


def test_an_empty_delta_keeps_the_caller_cursor(conn, make_agent):
    make_agent("a")
    messages.send_message(conn, "a", "all", "one")
    cursor = db.latest_seq(conn)
    payload = render.delta_payload(conn, "a", cursor)
    assert payload["events"] == []
    assert payload["cursor"] == cursor, "an idle poll must not rewind the cursor"


def test_a_reader_that_fell_behind_is_told_to_resync(conn, make_agent):
    make_agent("a")
    for i in range(20):
        messages.send_message(conn, "a", "all", f"m{i}")
    payload = render.delta_payload(conn, "a", 0, limit=5)
    assert payload["truncated"] is True
    assert payload["count"] == 5
    assert "full snapshot" in render.render_delta(conn, "a", 0, limit=5)


def test_delta_counts_unread_messages(conn, make_agent):
    make_agent("a")
    make_agent("b")
    messages.send_message(conn, "b", "a", "for you")
    assert render.delta_payload(conn, "a", 0)["unread"] == 1


def test_round_tripping_the_cursor_never_repeats_or_skips(conn, make_agent):
    """The loop an agent actually runs: poll, act, poll again."""
    make_agent("a")
    seen: list[int] = []
    cursor = 0
    for i in range(6):
        messages.send_message(conn, "a", "all", f"m{i}")
        payload = render.delta_payload(conn, "a", cursor)
        seen.extend(e["seq"] for e in payload["events"])
        cursor = payload["cursor"]

    assert seen == sorted(seen), "events arrived out of order"
    assert len(seen) == len(set(seen)), "an event was delivered twice"
    assert seen == [e["seq"] for e in db.events_since(conn, 0, limit=500)]


# --- bounded growth --------------------------------------------------------- #
def test_gc_events_trims_to_the_newest_n(conn, make_agent):
    make_agent("a")
    for i in range(40):
        messages.send_message(conn, "a", "all", f"m{i}")
    total = conn.execute("SELECT COUNT(*) AS n FROM events").fetchone()["n"]

    removed = db.gc_events(conn, keep=10)
    remaining = conn.execute("SELECT COUNT(*) AS n FROM events").fetchone()["n"]
    assert remaining == 10
    assert removed == total - 10
    # The newest survive, so a recent cursor still resolves.
    assert db.latest_seq(conn) == max(e["seq"] for e in db.events_since(conn, 0))


def test_gc_events_is_a_noop_below_the_limit(conn, make_agent):
    make_agent("a")
    messages.send_message(conn, "a", "all", "one")
    assert db.gc_events(conn, keep=5000) == 0


def test_gc_activity_trims_the_activity_feed(conn, make_agent):
    make_agent("a")
    for i in range(30):
        messages.log_activity(conn, "a", "edit", f"e{i}")
    removed = messages.gc_activity(conn, keep=10)
    assert removed == 20
    assert conn.execute("SELECT COUNT(*) AS n FROM activity").fetchone()["n"] == 10
