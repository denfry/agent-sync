"""Who owns what, and for how long.

Two rules changed this cycle, and they are the ones most likely to be
misremembered later, so they are pinned here together rather than scattered
across the lock and task suites.

**Ownership is not liveness.** Claude Code fires ``SessionEnd`` when the user
runs ``/clear`` and when the context compacts — both of which park a session as
``idle`` while the same window is still very much working. Under the old rule
(``is_active``) that made every lock it held evaporate *instantly* and let
another agent claim its task mid-flight. So ``holds_resources()`` holds through
``idle``, and only *time* — the staleness threshold — releases anything.

**A task belongs to its claimant.** Completing, blocking or releasing someone
else's in-flight work destroys the board's only record of who is doing what, so
it is refused. ``--force`` still exists, because a human steering the board
outranks an agent's claim.
"""

from __future__ import annotations

import pytest

from agent_sync import db, locks, tasks
from agent_sync.errors import LockConflict, TaskConflict


# --- ownership survives idle ------------------------------------------------ #
def test_idle_agent_still_holds_resources(conn, make_agent):
    agent = make_agent("worker", status="idle")
    assert db.is_active(agent) is False, "idle is not active — that part is unchanged"
    assert db.holds_resources(agent) is True, (
        "/clear and compaction park a working session as idle; releasing its "
        "locks there let another agent edit the file it was halfway through"
    )


def test_stale_agent_holds_nothing(conn, make_agent, age_agent):
    make_agent("worker")
    age_agent("worker", minutes=20)  # STALE_AFTER is 15
    agent = db.get_agent(conn, "worker")
    assert db.effective_status(agent) == "stale"
    assert db.holds_resources(agent) is False


def test_offline_agent_holds_nothing(conn, make_agent):
    agent = make_agent("worker", status="offline")
    assert db.holds_resources(agent) is False, "an explicit exit releases everything"


def test_a_missing_agent_holds_nothing(conn):
    assert db.holds_resources(None) is False


def test_locks_survive_the_owner_going_idle(conn, make_agent):
    make_agent("owner")
    make_agent("other")
    locks.acquire_lock(conn, "owner", "src/app.py")
    db.set_agent_status(conn, "owner", "idle")

    with pytest.raises(LockConflict):
        locks.acquire_lock(conn, "other", "src/app.py")
    assert locks.active_lock_for(conn, "src/app.py").owner_agent_id == "owner"


def test_locks_are_reclaimable_once_the_owner_goes_stale(
    conn, make_agent, age_agent
):
    make_agent("owner")
    make_agent("other")
    locks.acquire_lock(conn, "owner", "src/app.py")
    age_agent("owner", minutes=20)

    assert locks.active_lock_for(conn, "src/app.py") is None
    taken = locks.acquire_lock(conn, "other", "src/app.py")
    assert taken.owner_agent_id == "other"


def test_a_task_is_not_stolen_from_an_idle_owner(conn, make_agent):
    make_agent("owner")
    make_agent("other")
    task = tasks.create_task(conn, "in flight")
    tasks.claim_task(conn, "owner", task.id)
    db.set_agent_status(conn, "owner", "idle")

    assert tasks.claim_next_task(conn, "other") is None, (
        "a compaction pause must not hand this agent's task to someone else"
    )
    with pytest.raises(TaskConflict):
        tasks.claim_task(conn, "other", task.id)


# --- ownership refusals ----------------------------------------------------- #
@pytest.fixture
def owned_task(conn, make_agent):
    make_agent("owner")
    make_agent("intruder")
    task = tasks.create_task(conn, "someone else's work")
    tasks.claim_task(conn, "owner", task.id)
    return task


def test_a_non_owner_cannot_complete(conn, owned_task):
    with pytest.raises(TaskConflict) as exc:
        tasks.complete_task(conn, "intruder", owned_task.id)
    assert "--force" in exc.value.message
    assert tasks.get_task(conn, owned_task.id).status == "in_progress"


def test_a_non_owner_cannot_block(conn, owned_task):
    with pytest.raises(TaskConflict):
        tasks.block_task(conn, "intruder", owned_task.id, "I think it's stuck")
    assert tasks.get_task(conn, owned_task.id).status == "in_progress"


def test_a_non_owner_cannot_release(conn, owned_task):
    with pytest.raises(TaskConflict):
        tasks.release_task(conn, "intruder", owned_task.id)
    assert tasks.get_task(conn, owned_task.id).owner_agent_id == "owner"


@pytest.mark.parametrize("action", ["complete", "block", "release"])
def test_force_overrides_every_refusal(conn, owned_task, action):
    """The operator console relies on this: a human outranks an agent's claim."""
    if action == "complete":
        result = tasks.complete_task(conn, "intruder", owned_task.id, force=True)
        assert result.status == "done"
    elif action == "block":
        result = tasks.block_task(conn, "intruder", owned_task.id, "why", force=True)
        assert result.status == "blocked"
    else:
        result = tasks.release_task(conn, "intruder", owned_task.id, force=True)
        assert result.status == "pending" and result.owner_agent_id is None


def test_the_owner_needs_no_force(conn, owned_task):
    assert tasks.complete_task(conn, "owner", owned_task.id).status == "done"


def test_an_unowned_task_can_be_completed_by_anyone(conn, make_agent):
    """Refusal is about *taking work away*, not about paperwork."""
    make_agent("anyone")
    task = tasks.create_task(conn, "nobody claimed this")
    assert tasks.complete_task(conn, "anyone", task.id).status == "done"


def test_an_abandoned_task_can_be_completed_by_the_next_agent(
    conn, make_agent, age_agent
):
    make_agent("gone")
    make_agent("successor")
    task = tasks.create_task(conn, "abandoned")
    tasks.claim_task(conn, "gone", task.id)
    age_agent("gone", minutes=20)

    assert tasks.complete_task(conn, "successor", task.id).status == "done"


# --- release_task ----------------------------------------------------------- #
def test_release_returns_a_task_to_the_pool(conn, make_agent):
    make_agent("quitter")
    task = tasks.create_task(conn, "not for me after all")
    tasks.claim_task(conn, "quitter", task.id)

    released = tasks.release_task(conn, "quitter", task.id)
    assert released.status == "pending"
    assert released.owner_agent_id is None
    assert db.get_agent(conn, "quitter").current_task_id is None
    assert tasks.claim_next_task(conn, "quitter").id == task.id, "claimable again"


def test_release_refuses_a_finished_task(conn, make_agent):
    make_agent("a")
    task = tasks.create_task(conn, "done already")
    tasks.complete_task(conn, "a", task.id)
    with pytest.raises(TaskConflict):
        tasks.release_task(conn, "a", task.id)
