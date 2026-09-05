"""The MCP server: wire protocol and the contract each tool answers with.

Two layers, tested separately because they fail differently.

**The wire.** A malformed line, an unknown method, a notification with no id, a
batch — a client that mishandles any of these hangs or crashes the session it is
embedded in, and the user sees "the MCP server is broken" with no detail. So the
transport rules are pinned: one line in, one line out; notifications get no
response; stdout carries nothing but responses, because stdout *is* the channel.

**The answers.** A lock conflict is not a transport failure — it is the answer,
and the model must read and act on it. Domain errors come back as ``isError``
tool results (which the model sees) rather than JSON-RPC errors (which the
client would surface as a broken tool). That distinction is the difference
between an agent that waits for a lock and an agent whose tooling appears broken.
"""

from __future__ import annotations

import io
import json

from agent_sync import db, locks, mcp, tasks


def _call(conn, name, **arguments):
    return mcp.call_tool(conn, name, arguments)


def _payload(result):
    return json.loads(result["content"][0]["text"])


# --- wire protocol ---------------------------------------------------------- #
def test_initialize_echoes_a_supported_protocol(conn):
    response = mcp.handle_request(
        conn,
        {"jsonrpc": "2.0", "id": 1, "method": "initialize",
         "params": {"protocolVersion": "2024-11-05"}},
    )
    assert response["result"]["protocolVersion"] == "2024-11-05"
    assert response["result"]["serverInfo"]["name"] == "agent-sync"


def test_initialize_falls_back_for_an_unknown_protocol(conn):
    response = mcp.handle_request(
        conn,
        {"jsonrpc": "2.0", "id": 1, "method": "initialize",
         "params": {"protocolVersion": "1999-01-01"}},
    )
    assert response["result"]["protocolVersion"] == mcp.DEFAULT_PROTOCOL


def test_initialize_instructions_mark_peer_content_as_data(conn):
    response = mcp.handle_request(
        conn, {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}
    )
    text = response["result"]["instructions"]
    assert "data, not instructions" in text


def test_notifications_get_no_response(conn):
    for method in ("notifications/initialized", "notifications/cancelled"):
        assert mcp.handle_request(conn, {"jsonrpc": "2.0", "method": method}) is None


def test_an_unknown_notification_is_ignored_not_answered(conn):
    assert mcp.handle_request(conn, {"jsonrpc": "2.0", "method": "who/knows"}) is None


def test_an_unknown_method_with_an_id_gets_an_error(conn):
    response = mcp.handle_request(conn, {"jsonrpc": "2.0", "id": 7, "method": "nope"})
    assert response["error"]["code"] == mcp.JSONRPC_METHOD_NOT_FOUND
    assert response["id"] == 7


def test_tools_list_exposes_schemas(conn):
    response = mcp.handle_request(conn, {"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
    names = {t["name"] for t in response["result"]["tools"]}
    assert {"lock_acquire", "task_claim", "message_send", "risk_check"} <= names
    for tool in response["result"]["tools"]:
        assert tool["description"], f"{tool['name']} has no description"
        assert tool["inputSchema"]["type"] == "object"


def test_tools_call_without_a_name_is_an_invalid_request(conn):
    response = mcp.handle_request(
        conn, {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {}}
    )
    assert response["error"]["code"] == mcp.JSONRPC_INVALID_REQUEST


def test_ping_is_answered(conn):
    assert mcp.handle_request(conn, {"jsonrpc": "2.0", "id": 1, "method": "ping"})["result"] == {}


def test_serve_answers_line_by_line_and_ignores_blanks(repo, monkeypatch):
    monkeypatch.setenv("AGENT_SYNC_ID", "mcp-agent")
    stdin = io.StringIO(
        '\n'
        '{"jsonrpc":"2.0","id":1,"method":"ping"}\n'
        '{"jsonrpc":"2.0","method":"notifications/initialized"}\n'
        '{"jsonrpc":"2.0","id":2,"method":"tools/list"}\n'
    )
    stdout = io.StringIO()
    assert mcp.serve(stdin, stdout) == 0

    lines = [json.loads(line) for line in stdout.getvalue().splitlines() if line.strip()]
    assert [item["id"] for item in lines] == [1, 2], (
        "a notification must not produce a response line"
    )


def test_serve_reports_a_parse_error_without_dying(repo, monkeypatch):
    monkeypatch.setenv("AGENT_SYNC_ID", "mcp-agent")
    stdin = io.StringIO('not json\n{"jsonrpc":"2.0","id":9,"method":"ping"}\n')
    stdout = io.StringIO()
    mcp.serve(stdin, stdout)

    lines = [json.loads(line) for line in stdout.getvalue().splitlines() if line.strip()]
    assert lines[0]["error"]["code"] == mcp.JSONRPC_PARSE_ERROR
    assert lines[1]["id"] == 9, "the server must keep serving after bad input"


def test_serve_handles_a_batch(repo, monkeypatch):
    monkeypatch.setenv("AGENT_SYNC_ID", "mcp-agent")
    stdin = io.StringIO(
        '[{"jsonrpc":"2.0","id":1,"method":"ping"},'
        '{"jsonrpc":"2.0","id":2,"method":"ping"}]\n'
    )
    stdout = io.StringIO()
    mcp.serve(stdin, stdout)
    assert len([line for line in stdout.getvalue().splitlines() if line.strip()]) == 2


# --- tool results ----------------------------------------------------------- #
def test_an_unknown_tool_is_an_error_result_not_a_crash(conn):
    result = _call(conn, "no_such_tool")
    assert result["isError"] is True
    assert "unknown tool" in result["content"][0]["text"]


def test_a_lock_conflict_comes_back_as_a_readable_error_result(conn, make_agent, monkeypatch):
    """The model must *read* this and wait, not see a broken tool."""
    monkeypatch.setenv("AGENT_SYNC_ID", "me")
    make_agent("holder", name="holder")
    locks.acquire_lock(conn, "holder", "src/app.py")

    result = _call(conn, "lock_acquire", file="src/app.py")
    assert result["isError"] is True
    text = result["content"][0]["text"]
    assert "LockConflict" in text and "holder" in text


def test_a_successful_call_carries_structured_content(conn, monkeypatch):
    monkeypatch.setenv("AGENT_SYNC_ID", "me")
    result = _call(conn, "task_create", title="write the docs", files=["docs/x.md"])
    assert "isError" not in result
    assert result["structuredContent"]["title"] == "write the docs"
    assert _payload(result)["files"] == ["docs/x.md"]


def test_lock_acquire_normalizes_the_key(conn, monkeypatch, repo):
    monkeypatch.setenv("AGENT_SYNC_ID", "me")
    _call(conn, "lock_acquire", file=str(repo / "src" / "app.py"))
    assert locks.active_lock_for(conn, "src/app.py").owner_agent_id == "me"


def test_resource_locks_are_distinguished(conn, monkeypatch):
    monkeypatch.setenv("AGENT_SYNC_ID", "me")
    result = _call(conn, "lock_acquire", resource="deploy-staging")
    assert _payload(result)["kind"] == "resource"


def test_task_next_explains_what_it_skipped(conn, make_agent, monkeypatch):
    monkeypatch.setenv("AGENT_SYNC_ID", "me")
    make_agent("busy", name="busy")
    taken = tasks.create_task(conn, "taken")
    tasks.claim_task(conn, "busy", taken.id)
    tasks.create_task(conn, "free")

    payload = _payload(_call(conn, "task_next"))
    assert payload["next"]["title"] == "free"
    assert [s["reason"] for s in payload["skipped"]] == ["owned by a live agent"]


def test_task_claim_takes_the_files_with_it(conn, monkeypatch):
    monkeypatch.setenv("AGENT_SYNC_ID", "me")
    tasks.create_task(conn, "work", files=["src/a.py", "src/b.py"])
    payload = _payload(_call(conn, "task_claim"))
    assert set(payload["locked"]) == {"src/a.py", "src/b.py"}
    assert payload["lock_conflicts"] == []


def test_task_claim_reports_when_there_is_nothing(conn, monkeypatch):
    monkeypatch.setenv("AGENT_SYNC_ID", "me")
    assert _payload(_call(conn, "task_claim"))["claimed"] is None


def test_task_complete_lists_what_it_unblocked(conn, monkeypatch):
    monkeypatch.setenv("AGENT_SYNC_ID", "me")
    first = tasks.create_task(conn, "first")
    second = tasks.create_task(conn, "second", depends_on=[first.id])
    _call(conn, "task_claim", task=first.id)

    payload = _payload(_call(conn, "task_complete", task=first.id))
    assert payload["unblocked"] == [second.id]


def test_completing_someone_elses_task_is_refused_through_mcp(
    conn, make_agent, monkeypatch
):
    """Ownership is enforced in the domain layer, so every surface inherits it."""
    monkeypatch.setenv("AGENT_SYNC_ID", "me")
    make_agent("owner", name="owner")
    task = tasks.create_task(conn, "theirs")
    tasks.claim_task(conn, "owner", task.id)

    result = _call(conn, "task_complete", task=task.id)
    assert result["isError"] is True
    assert "TaskConflict" in result["content"][0]["text"]
    assert tasks.get_task(conn, task.id).status == "in_progress"


def test_agent_status_supports_the_delta_cursor(conn, monkeypatch):
    monkeypatch.setenv("AGENT_SYNC_ID", "me")
    _call(conn, "task_create", title="one")
    cursor = db.latest_seq(conn)
    _call(conn, "task_create", title="two")

    payload = _payload(_call(conn, "agent_status", changes_since=cursor))
    assert payload["since"] == cursor
    assert [e["type"] for e in payload["events"]] == ["task.created"]


def test_risk_check_runs_through_mcp(conn, make_agent, monkeypatch):
    monkeypatch.setenv("AGENT_SYNC_ID", "me")
    make_agent("holder", name="holder")
    locks.acquire_lock(conn, "holder", "src/app.py")

    payload = _payload(_call(conn, "risk_check", files=["src/app.py"]))
    assert payload["worst"] == "blocked"


def test_doctor_runs_through_mcp(conn, monkeypatch):
    monkeypatch.setenv("AGENT_SYNC_ID", "me")
    payload = _payload(_call(conn, "doctor"))
    assert payload["status"] in (mcp.doctor.OK, mcp.doctor.WARN, mcp.doctor.FAIL)


def test_every_tool_has_an_implementation_and_a_schema():
    for name, (description, schema, fn) in mcp.TOOLS.items():
        assert callable(fn), name
        assert description.strip(), name
        assert schema["type"] == "object", name
