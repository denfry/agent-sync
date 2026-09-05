"""Messaging under concurrency: nothing lost, nothing delivered twice.

Two different failure modes are worth separating.

**Loss** is the obvious one: if a broadcast written by one process is invisible
to another, agents coordinate on stale beliefs. SQLite gives us that for free as
long as every write goes through a transaction — this test is the proof that it
actually does, across processes.

**Duplicate delivery** is the subtle one. "Delivered" means "already injected
into this agent's context by a push hook", and two hooks can fire concurrently
for the same agent (a UserPromptSubmit and a Stop, say). Both read the same
undelivered set, so *seeing* a message twice is expected and harmless; what must
never happen is two rows claiming the message was pushed twice, because the
count is what the hook uses to decide whether to interrupt. The invariant is
therefore on the *insert*, not on the read.
"""

from __future__ import annotations

from . import harness

SENDERS = 10
PER_SENDER = 20


def test_no_broadcast_is_lost(coord_root):
    """10 processes × 20 broadcasts: all 200 land, none duplicated."""
    results = harness.run_swarm(
        coord_root, SENDERS, "send", args=["--repeat", str(PER_SENDER)], prefix="tx"
    )
    assert [r.agent_id for r in results if not r.ok] == []

    conn = harness.open_db(coord_root)
    try:
        rows = conn.execute("SELECT * FROM messages").fetchall()
        assert len(rows) == SENDERS * PER_SENDER
        bodies = {(r["sender_agent_id"], r["body"]) for r in rows}
        assert len(bodies) == SENDERS * PER_SENDER, "message ids or bodies collided"
        assert len({r["id"] for r in rows}) == len(rows), "duplicate message id"
        # Every send is mirrored in the event log, which is what delta sync reads.
        sent = conn.execute(
            "SELECT COUNT(*) AS n FROM events WHERE type = 'message.sent'"
        ).fetchone()["n"]
        assert sent == SENDERS * PER_SENDER
    finally:
        conn.close()


def test_concurrent_delivery_marks_each_message_once(coord_root):
    """Eight push hooks fire at once for one agent; delivery rows stay unique."""
    conn = harness.open_db(coord_root)
    try:
        from agent_sync import db, messages

        db.ensure_agent(conn, "reader", name="reader")
        db.ensure_agent(conn, "writer", name="writer")
        expected = [
            messages.send_message(conn, "writer", "reader", f"note {i}").id
            for i in range(25)
        ]
    finally:
        conn.close()

    results = harness.run_specs(
        [harness.Spec("reader", "deliver", root=coord_root) for _ in range(8)]
    )
    assert [r.agent_id for r in results if not r.ok] == []

    # Several processes may *see* the same pending message — that is a read, and
    # reads do not conflict. Exactly one of them may *record* the delivery.
    assert sum(r.payload["inserted"] for r in results) == len(expected), (
        "the delivery rows agents were credited with must add up to the messages "
        "that actually existed"
    )

    conn = harness.open_db(coord_root)
    try:
        rows = conn.execute(
            "SELECT message_id, COUNT(*) AS n FROM message_deliveries "
            "WHERE agent_id = 'reader' GROUP BY message_id"
        ).fetchall()
        assert len(rows) == len(expected)
        assert all(r["n"] == 1 for r in rows)

        from agent_sync import messages

        assert messages.undelivered(conn, "reader") == [], "inbox should be drained"
    finally:
        conn.close()


def test_message_order_is_total_and_stable(coord_root):
    """Concurrent senders must still produce one agreed reading order.

    Ordering used to break ties on a random id, so two messages written in the
    same clock tick could swap places between two reads — and a reply could
    render above the message it answered.
    """
    harness.run_swarm(
        coord_root, SENDERS, "send", args=["--repeat", "10"], prefix="ord"
    )

    conn = harness.open_db(coord_root)
    try:
        from agent_sync import messages

        first = [m.id for m in messages.recent_messages(conn, limit=200)]
        second = [m.id for m in messages.recent_messages(conn, limit=200)]
        assert first == second, "two reads of the same board disagreed on order"
        assert len(first) == len(set(first))

        # A reply must never sort before its parent.
        parent = messages.recent_messages(conn, limit=1)[0]
        reply = messages.send_message(
            conn, "ord00", "all", "answering", reply_to=parent.id
        )
        ordered = [m.id for m in messages.thread(conn, parent.id)]
        assert ordered.index(parent.id) < ordered.index(reply.id)
    finally:
        conn.close()
