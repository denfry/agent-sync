"""Scheduler 2.0: ranking, capabilities, conflict avoidance, and explanations.

``claim-next`` is what makes a board self-distributing, so two things about it
matter beyond "it returns a task".

**It is deterministic, and totally ordered.** Priority, then oldest, then the
order the tasks were written. The same board hands out the same task every time,
which is what lets an operator reason about what will happen next and what makes
the multi-process tests assertable at all. The final tiebreak matters more than
it looks: ``created_at`` has ~16 ms resolution on Windows, so same-priority
tasks created in one burst routinely share a timestamp.

**It can explain itself.** "Nothing for me to do" is a state an agent will hit
constantly, and it has very different causes: everything is owned, everything is
blocked by a dependency, or everything needs a capability this session does not
have. ``candidate_tasks`` returns the skipped list with a reason for each, so
``agent-sync next --explain`` can always answer *why*.
"""

from __future__ import annotations

import pytest

from agent_sync import db, locks, tasks
from agent_sync.errors import TaskConflict


def _skipped(conn, agent_id, **kw):
    _claimable, skipped = tasks.candidate_tasks(conn, agent_id, **kw)
    return {entry["task"].title: entry["reason"] for entry in skipped}


# --- ranking ---------------------------------------------------------------- #
def test_ranking_is_priority_then_insertion_order(conn, make_agent):
    """Priority first; ties fall back to the order the tasks were written.

    The last tiebreak used to be the task id, which is random. On Windows
    ``created_at`` has ~16 ms resolution, so a burst of tasks created by one
    script shares a timestamp and the board handed them out in an order nobody
    could predict — including this test, which failed roughly half the time.
    """
    make_agent("a")
    tasks.create_task(conn, "low", priority=0)
    tasks.create_task(conn, "high first", priority=5)
    tasks.create_task(conn, "high second", priority=5)

    claimable, _ = tasks.candidate_tasks(conn, "a")
    assert [t.title for t in claimable] == ["high first", "high second", "low"]


def test_a_burst_of_tasks_keeps_its_order(conn, make_agent):
    """Twenty tasks created in one tick still come back in creation order."""
    make_agent("a")
    titles = [f"t{i:02d}" for i in range(20)]
    for title in titles:
        tasks.create_task(conn, title)

    claimable, _ = tasks.candidate_tasks(conn, "a")
    assert [t.title for t in claimable] == titles
    assert [t.title for t in tasks.list_tasks(conn)] == titles


def test_ranking_is_stable_across_reads(conn, make_agent):
    make_agent("a")
    for i in range(8):
        tasks.create_task(conn, f"t{i}", priority=i % 3)
    first, _ = tasks.candidate_tasks(conn, "a")
    second, _ = tasks.candidate_tasks(conn, "a")
    assert [t.id for t in first] == [t.id for t in second]


# --- explanations ----------------------------------------------------------- #
def test_a_task_owned_by_a_live_agent_is_skipped_with_a_reason(conn, make_agent):
    make_agent("busy")
    make_agent("me")
    task = tasks.create_task(conn, "taken")
    tasks.claim_task(conn, "busy", task.id)

    assert _skipped(conn, "me") == {"taken": "owned by a live agent"}


def test_a_dependency_block_names_the_blocker(conn, make_agent):
    make_agent("me")
    first = tasks.create_task(conn, "first")
    tasks.create_task(conn, "second", depends_on=[first.id])

    _claimable, skipped = tasks.candidate_tasks(conn, "me")
    entry = next(e for e in skipped if e["task"].title == "second")
    assert entry["reason"] == "blocked by dependency"
    assert entry["detail"] == [first.id]


def test_your_own_task_is_reported_as_already_yours(conn, make_agent):
    make_agent("me")
    task = tasks.create_task(conn, "mine")
    tasks.claim_task(conn, "me", task.id)
    assert _skipped(conn, "me") == {"mine": "already yours"}


def test_an_abandoned_task_is_claimable_and_says_so_when_not(
    conn, make_agent, age_agent
):
    make_agent("gone")
    make_agent("me")
    task = tasks.create_task(conn, "abandoned")
    tasks.claim_task(conn, "gone", task.id)
    age_agent("gone", minutes=20)

    claimable, _ = tasks.candidate_tasks(conn, "me")
    assert [t.title for t in claimable] == ["abandoned"]
    assert _skipped(conn, "me", include_abandoned=False) == {
        "abandoned": "abandoned (not reclaiming)"
    }


# --- capabilities ----------------------------------------------------------- #
def test_a_task_requiring_a_capability_is_skipped_without_it(conn, make_agent):
    make_agent("me")
    tasks.create_task(conn, "needs frontend", requires="frontend")

    assert _skipped(conn, "me", capabilities=set()) == {
        "needs frontend": "missing capability"
    }
    claimable, _ = tasks.candidate_tasks(conn, "me", capabilities={"frontend"})
    assert [t.title for t in claimable] == ["needs frontend"]


def test_requirements_are_normalized_and_multi_valued(conn, make_agent):
    make_agent("me")
    task = tasks.create_task(conn, "t", requires=" Frontend , Testing ,")
    assert task.requires == "frontend,testing"

    _c, skipped = tasks.candidate_tasks(conn, "me", capabilities={"frontend"})
    assert skipped[0]["detail"] == ["testing"], "only the missing half is reported"


def test_role_counts_as_a_capability(conn, make_agent):
    agent = make_agent("me", role="Backend")
    assert "backend" in db.agent_capabilities(agent)


# --- conflict avoidance ----------------------------------------------------- #
def test_avoid_conflicts_skips_tasks_whose_files_are_locked(conn, make_agent):
    make_agent("holder")
    make_agent("me")
    locks.acquire_lock(conn, "holder", "src/hot.py")
    tasks.create_task(conn, "touches hot", files=["src/hot.py"])
    tasks.create_task(conn, "touches cold", files=["src/cold.py"])

    claimable, _ = tasks.candidate_tasks(conn, "me", avoid_conflicts=True)
    assert [t.title for t in claimable] == ["touches cold"]
    assert _skipped(conn, "me", avoid_conflicts=True) == {
        "touches hot": "files locked elsewhere"
    }


def test_avoid_conflicts_is_off_by_default(conn, make_agent):
    """Opt-in in the CLI: turning it on globally silently changes a pipeline."""
    make_agent("holder")
    make_agent("me")
    locks.acquire_lock(conn, "holder", "src/hot.py")
    tasks.create_task(conn, "touches hot", files=["src/hot.py"])

    claimable, _ = tasks.candidate_tasks(conn, "me")
    assert [t.title for t in claimable] == ["touches hot"]


def test_your_own_lock_is_not_a_conflict(conn, make_agent):
    make_agent("me")
    locks.acquire_lock(conn, "me", "src/hot.py")
    tasks.create_task(conn, "touches hot", files=["src/hot.py"])

    claimable, _ = tasks.candidate_tasks(conn, "me", avoid_conflicts=True)
    assert [t.title for t in claimable] == ["touches hot"]


def test_claim_next_honours_every_filter_at_once(conn, make_agent):
    make_agent("holder")
    make_agent("me")
    locks.acquire_lock(conn, "holder", "src/hot.py")
    tasks.create_task(conn, "locked files", files=["src/hot.py"], priority=9)
    tasks.create_task(conn, "needs a skill", requires="ml", priority=8)
    tasks.create_task(conn, "the one", priority=1)

    claimed = tasks.claim_next_task(
        conn, "me", capabilities=set(), avoid_conflicts=True
    )
    assert claimed.title == "the one"


# --- dependency cycles ------------------------------------------------------ #
def test_a_self_dependency_is_refused(conn):
    task = tasks.create_task(conn, "loop")
    with pytest.raises(TaskConflict):
        tasks.add_dependency(conn, task.id, task.id)


def test_a_two_step_cycle_is_refused_at_creation(conn):
    first = tasks.create_task(conn, "a")
    second = tasks.create_task(conn, "b", depends_on=[first.id])
    with pytest.raises(TaskConflict) as exc:
        tasks.add_dependency(conn, first.id, second.id)
    assert "cycle" in exc.value.message.lower()


def test_a_longer_cycle_is_refused(conn):
    a = tasks.create_task(conn, "a")
    b = tasks.create_task(conn, "b", depends_on=[a.id])
    c = tasks.create_task(conn, "c", depends_on=[b.id])
    with pytest.raises(TaskConflict):
        tasks.add_dependency(conn, a.id, c.id)


def test_a_diamond_is_not_a_cycle(conn):
    root = tasks.create_task(conn, "root")
    left = tasks.create_task(conn, "left", depends_on=[root.id])
    right = tasks.create_task(conn, "right", depends_on=[root.id])
    tasks.create_task(conn, "join", depends_on=[left.id, right.id])
    assert tasks.dependency_cycles(conn) == []


def test_dependency_cycles_reports_a_cycle_that_predates_the_check(conn):
    """A database written by an older client can still contain one."""
    a = tasks.create_task(conn, "a")
    b = tasks.create_task(conn, "b", depends_on=[a.id])
    with db.transaction(conn):  # bypass the guard, as an old client would
        conn.execute(
            "INSERT INTO task_deps (task_id, depends_on_id) VALUES (?, ?)", (a.id, b.id)
        )

    found = tasks.dependency_cycles(conn)
    assert found, "a pre-existing cycle must still be detectable"
    assert {a.id, b.id} <= set(found[0])
