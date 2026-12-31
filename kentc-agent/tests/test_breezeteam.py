"""Tests for kentc_breezeteam: roster/provider config, CLI runners, @mention relay, Jira dispatch, REST & WS."""

from __future__ import annotations

import json
import stat
import sys
import threading
from pathlib import Path

from fastapi.testclient import TestClient

from kentc_agent.config import Settings
from kentc_breezeteam.app import create_app
from kentc_breezeteam.models import TeamMember
from kentc_breezeteam.runners import (
    RunResult,
    build_antigravity_cmd,
    build_codex_cmd,
    run_antigravity_member,
    run_codex_member,
)
from kentc_breezeteam.runtime import TeamRuntime, build_mention_aliases, parse_mentions
from kentc_breezeteam.store import TeamStore


def test_parse_mentions_ignores_code_and_expands_all():
    ids = ["architect", "coder", "analyst"]
    assert parse_mentions("Hi @coder and @architect, please check", ids) == ["coder", "architect"]
    assert parse_mentions("Skip `@coder` and ```\n@analyst\n``` but ping @architect", ids) == ["architect"]
    assert parse_mentions("Hey @all let's sync", ids, allow_all=True) == ["architect", "coder", "analyst"]
    assert parse_mentions("Hey @all", ids, allow_all=False) == []
    assert parse_mentions("email test@coder.io should not trigger", ids) == []

    members = [
        TeamMember(id="architect", name="Architect", provider="antigravity_cli"),
        TeamMember(id="coder", name="Coder", provider="codex_cli"),
        TeamMember(id="analyst", name="Analyst", provider="openai"),
    ]
    aliases = build_mention_aliases(members)
    assert parse_mentions("@AGY and @codex please review, cc @local", ids, aliases=aliases) == [
        "architect",
        "coder",
        "analyst",
    ]
    # Deduplicate when both backend alias and role handle refer to the same member
    assert parse_mentions("@agy and @architect", ids, aliases=aliases) == ["architect"]


def test_cli_command_builders_respect_permission_modes_and_resume(tmp_path):
    agy_ro = TeamMember(id="arch", name="Arch", provider="antigravity_cli", permission="read_only", model="gemini-pro", reasoning_effort="")
    cmd_ro = build_antigravity_cmd(agy_ro, "Review design")
    assert "--output-format" in cmd_ro and "stream-json" in cmd_ro
    assert "--print" not in cmd_ro  # prompt must be attached via --print=<prompt> so flags are never swallowed
    assert cmd_ro[-1] == "--print=Review design"
    assert "--mode" in cmd_ro and "plan" in cmd_ro and "--sandbox" in cmd_ro
    assert "--conversation" not in cmd_ro

    agy_edit = TeamMember(id="arch2", name="Arch2", provider="antigravity_cli", permission="workspace_write", reasoning_effort="high")
    cmd_edit = build_antigravity_cmd(agy_edit, "Apply fix", session_id="conv-123")
    assert cmd_edit[-1] == "--print=Apply fix"
    assert "--conversation" in cmd_edit and "conv-123" in cmd_edit
    assert "--mode" in cmd_edit and "accept-edits" in cmd_edit and "--sandbox" not in cmd_edit
    assert "--effort" in cmd_edit and "high" in cmd_edit

    agy_auto = TeamMember(id="arch3", name="Arch3", provider="antigravity_cli", permission="full_auto")
    cmd_auto = build_antigravity_cmd(agy_auto, "Run tests and fix")
    assert "--mode" in cmd_auto and "auto" in cmd_auto and "--dangerously-skip-permissions" in cmd_auto

    codex_ro = TeamMember(id="coder", name="Coder", provider="codex_cli", permission="read_only", model="gpt-6.2-sol", reasoning_effort="medium")
    cmd_cx = build_codex_cmd(codex_ro, "Inspect", workspace=tmp_path, last_message_file=tmp_path / "out.txt")
    assert cmd_cx[1:3] == ["exec", "--json"]
    assert "-s" in cmd_cx and "read-only" in cmd_cx and "--approve-for-me" not in cmd_cx
    assert "-m" in cmd_cx and "gpt-6.2-sol" in cmd_cx
    assert "-c" in cmd_cx and "model_reasoning_effort=medium" in cmd_cx

    codex_edit = TeamMember(id="coder2", name="Coder2", provider="codex_cli", permission="workspace_write")
    cmd_cx_edit = build_codex_cmd(codex_edit, "Edit", workspace=tmp_path)
    assert "-s" in cmd_cx_edit and "workspace-write" in cmd_cx_edit and "--approve-for-me" in cmd_cx_edit

    cmd_resume = build_codex_cmd(codex_edit, "Continue", workspace=tmp_path, session_id="thread-abc")
    assert cmd_resume[1:3] == ["exec", "resume"]
    assert "thread-abc" in cmd_resume


def test_streaming_cli_runners_parse_antigravity_and_codex_ndjson(tmp_path):
    # Fake Antigravity CLI script emitting REAL `agy --output-format stream-json` NDJSON envelopes
    fake_agy = tmp_path / "fake_agy.py"
    fake_agy.write_text(
        f"#!{sys.executable}\n"
        "import json\n"
        "print(json.dumps({'event': 'init', 'conversation_id': 'agy-conv-77', 'init': {'cwd': '/tmp'}}), flush=True)\n"
        "print(json.dumps({'event': 'step_update', 'step_update': {'conversation_id': 'agy-conv-77', 'step_index': 1, 'state': 'ACTIVE', 'step_type': 'tool', 'tool_name': 'read_file', 'tool_info': {'name': 'read_file', 'parameters': {'Path': 'README.md'}}}}), flush=True)\n"
        "print(json.dumps({'event': 'step_update', 'step_update': {'conversation_id': 'agy-conv-77', 'step_index': 2, 'state': 'ACTIVE', 'step_type': 'agent_response', 'text_delta': 'Hello '}}), flush=True)\n"
        "print(json.dumps({'event': 'step_update', 'step_update': {'conversation_id': 'agy-conv-77', 'step_index': 2, 'state': 'DONE', 'step_type': 'agent_response', 'text_delta': 'from AGY'}}), flush=True)\n"
        "print(json.dumps({'event': 'result', 'result': {'conversation_id': 'agy-conv-77', 'status': 'SUCCESS', 'response': 'Hello from AGY\\n'}}), flush=True)\n",
        encoding="utf-8",
    )
    fake_agy.chmod(fake_agy.stat().st_mode | stat.S_IEXEC)

    deltas: list[str] = []
    tools: list[dict] = []
    m_agy = TeamMember(id="arch", name="Arch", provider="antigravity_cli", cli_bin=str(fake_agy))
    res_agy = run_antigravity_member(
        m_agy, "ping", workspace=tmp_path, on_delta=deltas.append, on_tool=tools.append, stop_event=threading.Event()
    )
    assert res_agy.text == "Hello from AGY"
    assert res_agy.session_id == "agy-conv-77"
    assert deltas == ["Hello ", "from AGY"]
    assert tools and tools[0]["name"] == "read_file"

    # Fake Codex CLI script emitting JSONL thread_id + item.completed + writing -o file
    fake_codex = tmp_path / "fake_codex.py"
    fake_codex.write_text(
        f"#!{sys.executable}\n"
        "import json, sys\n"
        "args = sys.argv[1:]\n"
        "print(json.dumps({'type': 'thread.started', 'thread_id': 'cx-thread-99'}), flush=True)\n"
        "print(json.dumps({'type': 'item.completed', 'item': {'type': 'command_execution', 'command': 'pytest', 'exit_code': 0}}), flush=True)\n"
        "print(json.dumps({'type': 'item.completed', 'item': {'type': 'agent_message', 'text': 'Done from Codex'}}), flush=True)\n",
        encoding="utf-8",
    )
    fake_codex.chmod(fake_codex.stat().st_mode | stat.S_IEXEC)

    cx_tools: list[dict] = []
    m_cx = TeamMember(id="coder", name="Coder", provider="codex_cli", cli_bin=str(fake_codex))
    res_cx = run_codex_member(
        m_cx, "run tests", workspace=tmp_path, on_tool=cx_tools.append, stop_event=threading.Event()
    )
    assert res_cx.text == "Done from Codex"
    assert res_cx.session_id == "cx-thread-99"
    assert cx_tools and cx_tools[0]["status"] == "ok"


def test_group_chat_bounded_relay_and_jira_dispatch_api_and_ws(tmp_path):
    calls: list[tuple[str, str]] = []

    def fake_runner(
        member: TeamMember,
        prompt: str,
        *,
        on_delta=None,
        on_tool=None,
        stop_event=None,
        **kwargs,
    ) -> RunResult:
        calls.append((member.id, prompt))
        if on_tool:
            on_tool({"name": "read", "status": "ok", "args": "README.md"})
        if member.id == "architect":
            reply = "Plan ready. Handing off to @coder for implementation."
        elif member.id == "coder":
            # Deliberately mentions @architect back to test bounded relay cap
            reply = "Implemented and verified. Back to @architect for review."
        else:
            reply = f"Ack from {member.id}"
        if on_delta:
            on_delta(reply)
        return RunResult(text=reply, session_id=f"sess-{member.id}")

    rt = TeamRuntime(tmp_path, Settings(), runner=fake_runner)
    rt.update_settings(max_relay_depth=2)

    with TestClient(create_app(rt)) as c:
        # Static UI assets serve cleanly
        assert c.get("/").status_code == 200
        assert c.get("/assets/breezeteam.css").status_code == 200
        assert c.get("/assets/breezeteam.js").status_code == 200

        # Default roster seeded with antigravity_cli, codex_cli, and local openai all in full_auto (edit/write/bash)
        state = c.get("/api/state").json()
        by_id = {m["id"]: m for m in state["members"]}
        assert {"architect", "coder", "analyst"} <= set(by_id)
        assert by_id["architect"]["provider"] == "antigravity_cli"
        assert by_id["architect"]["model"] == "gemini-4-neon-high"
        assert by_id["architect"]["reasoning_effort"] == "high"
        assert by_id["architect"]["permission"] == "full_auto"
        assert by_id["coder"]["provider"] == "codex_cli"
        assert by_id["coder"]["model"] == "gpt-6.2-sol"
        assert by_id["coder"]["reasoning_effort"] == "medium"
        assert by_id["coder"]["permission"] == "full_auto"
        assert by_id["analyst"]["provider"] == "openai"
        assert by_id["analyst"]["permission"] == "full_auto"

        # Add a custom OpenRouter member and verify raw api_key is never leaked
        created = c.post(
            "/api/members",
            json={
                "id": "reviewer",
                "name": "Reviewer",
                "provider": "openrouter",
                "api_key": "sk-secret-must-not-leak",
                "permission": "read_only",
            },
        )
        assert created.status_code == 200
        assert "sk-secret-must-not-leak" not in json.dumps(created.json())
        assert "sk-secret-must-not-leak" not in json.dumps(c.get("/api/state").json())

        # Group chat with bounded relay (max_relay_depth=2):
        # User -> @architect (depth 0) -> @coder (depth 1) -> @architect (depth 2) -> stops with notice!
        with c.websocket_connect("/ws") as ws_conn:
            hello = ws_conn.receive_json()
            assert hello["type"] == "hello"

            r = c.post("/api/chat", json={"text": "@agy please design the new auth flow"})
            assert r.status_code == 200
            assert r.json()["dispatched"] == ["architect"]
            assert rt.wait_idle(timeout=5.0)

        msgs = c.get("/api/chat").json()
        agent_hops = [(m["sender_id"], m["relay_depth"]) for m in msgs if m["sender_type"] == "agent"]
        assert agent_hops == [("architect", 0), ("coder", 1), ("architect", 2)]
        assert any("Relay depth limit (2) reached" in m["text"] for m in msgs if m["sender_type"] == "system")

        # Jira board CRUD + Dispatch ("領票開工"): backlog -> in_progress -> agent comment -> review
        rt.update_settings(max_relay_depth=0)  # disable relay for clean single-assignee ticket check
        t = c.post(
            "/api/tickets",
            json={
                "title": "Add rate limiter",
                "description": "Protect /api/chat from bursts",
                "priority": "P0",
                "assignee": "coder",
                "labels": ["backend", "security"],
            },
        ).json()
        assert t["id"] == "BT-1" and t["status"] == "backlog"

        dres = c.post("/api/tickets/BT-1/dispatch", json={})
        assert dres.status_code == 200
        assert dres.json()["dispatched_to"] == "coder"
        assert rt.wait_idle(timeout=5.0)

        tickets = {x["id"]: x for x in c.get("/api/tickets").json()}
        assert tickets["BT-1"]["status"] == "review"
        assert tickets["BT-1"]["run_status"] == "done"
        assert len(tickets["BT-1"]["comments"]) == 1
        assert "Implemented and verified" in tickets["BT-1"]["comments"][0]["text"]

        # Manual comment & move to done
        cm = c.post("/api/tickets/BT-1/comments", json={"text": "Looks good, merging."}).json()
        assert len(cm["comments"]) == 2
        done_t = c.put("/api/tickets/BT-1", json={"status": "done"}).json()
        assert done_t["status"] == "done"


def test_antigravity_tool_denial_and_empty_reply_become_explicit_errors(tmp_path):
    # 1. CLI runner captures cancelled/denied tool step instead of returning silent empty reply
    fake_denied = tmp_path / "fake_agy_denied.py"
    fake_denied.write_text(
        f"#!{sys.executable}\n"
        "import json\n"
        "print(json.dumps({'event': 'init', 'conversation_id': 'agy-denied-1'}), flush=True)\n"
        "print(json.dumps({'event': 'step_update', 'step_update': {'conversation_id': 'agy-denied-1', 'step_index': 6, 'state': 'CANCELLED', 'step_type': 'tool', 'tool_name': 'run_command'}}), flush=True)\n"
        "print(json.dumps({'event': 'result', 'result': {'conversation_id': 'agy-denied-1', 'status': 'CANCELLED'}}), flush=True)\n",
        encoding="utf-8",
    )
    fake_denied.chmod(fake_denied.stat().st_mode | stat.S_IEXEC)
    m_agy = TeamMember(id="architect", name="Architect", provider="antigravity_cli", cli_bin=str(fake_denied))
    res = run_antigravity_member(m_agy, "check repo", workspace=tmp_path, stop_event=threading.Event())
    assert res.text == ""
    assert res.error and ("run_command" in res.error or "CANCELLED" in res.error)

    # 2. Runtime marks an uncaptured empty reply as status='error' (never falsely 'done')
    def empty_runner(member: TeamMember, prompt: str, **kwargs) -> RunResult:
        return RunResult(text="", session_id="sess-empty")

    rt = TeamRuntime(tmp_path, Settings(), runner=empty_runner)
    with TestClient(create_app(rt)) as c:
        r = c.post("/api/chat", json={"text": "@agy check status"})
        assert r.status_code == 200
        assert rt.wait_idle(timeout=5.0)
        msgs = [m for m in c.get("/api/chat").json() if m["sender_type"] == "agent"]
        assert len(msgs) == 1
        assert msgs[0]["status"] == "error"
        assert "empty reply" in msgs[0]["text"].lower()


def test_breezeteam_token_auth_middleware(tmp_path):
    rt = TeamRuntime(tmp_path, Settings())
    with TestClient(create_app(rt, token="secret-team-token")) as c:
        assert c.get("/api/state").status_code == 401
        assert c.get("/api/state", headers={"x-api-token": "wrong"}).status_code == 401
        assert c.get("/api/state", headers={"x-api-token": "secret-team-token"}).status_code == 200


def test_pointer_first_deep_context_sharing_between_codex_and_agy(tmp_path):
    """Long Codex output is saved verbatim to messages/<id>.md and passed via explicit pointer to AGY."""
    seen_prompts: list[tuple[str, str, str]] = []
    long_codex_reply = (
        "## Codex Full Patch Analysis\n"
        + ("detail line with concrete code review evidence and edge-case notes.\n" * 80)
        + "\nFINAL_VERBATIM_MARKER_9999\n"
    )
    assert len(long_codex_reply) > 4000

    def fake_runner(member: TeamMember, prompt: str, *, system_instructions: str = "", **kwargs) -> RunResult:
        seen_prompts.append((member.id, prompt, system_instructions))
        if member.id == "coder":
            return RunResult(text=long_codex_reply, session_id="cx-1")
        return RunResult(text="Reviewed Codex full output via pointer file.", session_id="agy-1")

    rt = TeamRuntime(tmp_path, Settings(), runner=fake_runner)
    with TestClient(create_app(rt)) as c:
        # Create a ticket and verify its Markdown artifact exists
        t = c.post(
            "/api/tickets",
            json={"title": "Audit auth flow", "description": "Check token rotation", "assignee": "coder"},
        ).json()
        ticket_md = tmp_path / ".breezeteam" / "tickets" / f"{t['id']}.md"
        assert ticket_md.is_file()
        assert "Check token rotation" in ticket_md.read_text(encoding="utf-8")

        # 1. Ask Codex -> produces >4,000-char output
        assert c.post("/api/chat", json={"text": "@codex audit auth", "ticket_id": t["id"]}).status_code == 200
        assert rt.wait_idle(timeout=5.0)

        codex_msgs = [m for m in c.get("/api/chat").json() if m["sender_id"] == "coder"]
        assert len(codex_msgs) == 1
        codex_id = codex_msgs[0]["id"]

        msg_md = tmp_path / ".breezeteam" / "rooms" / "main" / "messages" / f"{codex_id}.md"
        index_md = tmp_path / ".breezeteam" / "rooms" / "main" / "chat_index.md"
        assert msg_md.is_file() and index_md.is_file()
        assert "FINAL_VERBATIM_MARKER_9999" in msg_md.read_text(encoding="utf-8")
        assert codex_id in index_md.read_text(encoding="utf-8")

        # 2. Ask AGY to review Codex's output -> prompt includes inline preview + explicit file pointer
        assert c.post("/api/chat", json={"text": "@agy check codex output", "ticket_id": t["id"]}).status_code == 200
        assert rt.wait_idle(timeout=5.0)

    agy_calls = [(p, sys_i) for mid, p, sys_i in seen_prompts if mid == "architect"]
    assert len(agy_calls) == 1
    agy_prompt, agy_sys = agy_calls[0]
    expected_rel = f".breezeteam/rooms/main/messages/{codex_id}.md"
    assert expected_rel in agy_prompt
    assert "truncated" in agy_prompt
    assert "chat_index.md" in agy_prompt
    assert f".breezeteam/tickets/{t['id']}.md" in agy_prompt
    assert "pointer-first" in agy_sys.lower()

    # 3. Restarting TeamStore preserves and materializes pointer files cleanly
    rt2 = TeamRuntime(tmp_path, Settings())
    assert rt2.store.message_rel_path(codex_id) == expected_rel
    rt2.delete_ticket(t["id"])
    assert not ticket_md.is_file()


def test_cross_check_mode_alternating_agy_codex_convergence_and_ticket_sync(tmp_path):
    from kentc_breezeteam.runtime import parse_verdict

    assert parse_verdict("Looks solid.\nVERDICT: APPROVE") == "APPROVE"
    assert parse_verdict("Needs fix.\n**VERDICT: REVISE**") == "REVISE"
    assert parse_verdict("```\nVERDICT: APPROVE\n```\nStill fixing.\nVERDICT: REVISE") == "REVISE"
    assert parse_verdict("No verdict line") == ""

    trace: list[tuple[str, str]] = []

    def fake_runner(member: TeamMember, prompt: str, **kwargs) -> RunResult:
        step = len(trace) + 1
        trace.append((member.id, prompt))
        if step == 1:
            return RunResult(text="Initial design & patch draft by AGY.", session_id="agy-cc-1")
        if step == 2:
            return RunResult(
                text="Reviewed AGY output; fixed edge case X, please verify Y.\nVERDICT: REVISE",
                session_id="cx-cc-1",
            )
        return RunResult(
            text="Verified Codex fix and edge case Y; all tests green.\nVERDICT: APPROVE",
            session_id="agy-cc-1",
        )

    rt = TeamRuntime(tmp_path, Settings(), runner=fake_runner)
    with TestClient(create_app(rt)) as c:
        # Reject identical members
        bad = c.post(
            "/api/crosscheck",
            json={"prompt": "check", "member_a": "architect", "member_b": "architect", "max_turns": 4},
        )
        assert bad.status_code == 400

        # Launch ticket-linked Cross-Check: AGY (architect) ⇄ Codex (coder), max 4 turns
        t = c.post("/api/tickets", json={"title": "Harden retry logic", "assignee": "architect"}).json()
        res = c.post(
            f"/api/tickets/{t['id']}/crosscheck",
            json={"member_a": "architect", "member_b": "coder", "max_turns": 4},
        )
        assert res.status_code == 200
        assert rt.wait_idle(timeout=5.0)

        # Should alternate architect -> coder -> architect and stop early on Turn 3 APPROVE (not 4)
        assert [who for who, _ in trace] == ["architect", "coder", "architect"]
        # Turn 2 (coder) and Turn 3 (architect) both receive explicit pointer file to the prior turn's output
        assert ".breezeteam/rooms/main/messages/" in trace[1][1]
        assert ".breezeteam/rooms/main/messages/" in trace[2][1]

        msgs = c.get("/api/chat").json()
        assert any("VERDICT: APPROVE" in m["text"] and m["sender_type"] == "system" for m in msgs)

        tickets = {x["id"]: x for x in c.get("/api/tickets").json()}
        assert tickets[t["id"]]["status"] == "review"
        assert tickets[t["id"]]["run_status"] == "done"
        assert len(tickets[t["id"]]["comments"]) == 1
        assert "Turn 3" in tickets[t["id"]]["comments"][0]["text"]


def test_rooms_folder_tree_html_md_preview_and_context_inspector(tmp_path):
    # Create root and room files
    (tmp_path / "README.md").write_text("# Root Readme\nHello root.", encoding="utf-8")

    def fake_runner(member: TeamMember, prompt: str, **kwargs) -> RunResult:
        return RunResult(
            text=f"Saved summary to report.html and notes.md by @{member.id}.",
            session_id=f"sess-{member.id}-42",
        )

    rt = TeamRuntime(tmp_path, Settings(), runner=fake_runner)
    with TestClient(create_app(rt)) as c:
        # 1. Create a group-chat room (auto-creates rooms/demo-room)
        created = c.post("/api/rooms", json={"name": "Demo Room"}).json()
        room = created["room"]
        assert room["folder"] == "rooms/demo-room"
        room_dir = tmp_path / "rooms" / "demo-room"
        assert room_dir.is_dir()

        (room_dir / "report.html").write_text("<html><body><h1>Demo Report</h1></body></html>", encoding="utf-8")
        (room_dir / "notes.md").write_text("# Notes\n- item 1", encoding="utf-8")

        # 2. Dual-scope folder tree (room vs root)
        room_tree = c.get("/api/tree", params={"scope": "room", "room": room["id"]}).json()
        room_names = {e["name"] for e in room_tree["entries"]}
        assert {"report.html", "notes.md"} <= room_names
        assert "README.md" not in room_names

        root_tree = c.get("/api/tree", params={"scope": "root"}).json()
        root_names = {e["name"] for e in root_tree["entries"]}
        assert {"README.md", "rooms"} <= root_names

        # 3. File preview returns kind='html' / 'markdown', supports both room-rel and root-rel, blocks traversal & secrets
        html_pv = c.get("/api/file", params={"path": "report.html", "scope": "room", "room": room["id"]}).json()
        assert html_pv["kind"] == "html" and "<h1>Demo Report</h1>" in html_pv["text"]

        md_pv = c.get("/api/file", params={"path": "rooms/demo-room/notes.md", "scope": "room", "room": room["id"]}).json()
        assert md_pv["kind"] == "markdown" and "# Notes" in md_pv["text"]

        assert c.get("/api/file", params={"path": "../etc/passwd"}).status_code == 400
        assert c.get("/api/file", params={"path": ".breezeteam/team.yaml"}).status_code == 400
        assert c.get("/api/file", params={"path": ".kentc-agent/breezeteam/member_sessions.json"}).status_code == 400

        # 4. Run a turn for @codex and @agy -> inspect /api/context for Group Chat + AGY + Codex + Local
        assert c.post("/api/chat", json={"text": "@codex @agy check report.html"}).status_code == 200
        assert rt.wait_idle(timeout=5.0)

        ctx = c.get("/api/context").json()
        assert ctx["room"]["id"] == room["id"]
        assert ctx["group_context"]["total_messages"] >= 3
        assert ctx["group_context"]["message_files"]
        # Reading a saved message pointer file via /api/file succeeds
        first_ptr = ctx["group_context"]["message_files"][0]["path"]
        ptr_pv = c.get("/api/file", params={"path": first_ptr, "scope": "root"}).json()
        assert ptr_pv["kind"] == "markdown" and "Saved summary to report.html" in ptr_pv["text"]

        members_ctx = {m["id"]: m for m in ctx["members"]}
        assert members_ctx["coder"]["session_id"] == "sess-coder-42"
        assert "check report.html" in members_ctx["coder"]["last_prompt"]
        assert members_ctx["architect"]["session_id"] == "sess-architect-42"
        assert "pointer-first" in members_ctx["analyst"]["system_instructions"].lower()

        # 5. Per-room isolation: switching back to `main` shows clean empty history and separate member sessions
        assert (tmp_path / ".breezeteam" / "rooms" / room["id"] / "chat.jsonl").is_file()
        assert (tmp_path / ".breezeteam" / "rooms" / room["id"] / "member_sessions.json").is_file()
        assert c.get("/api/file", params={"path": f".breezeteam/rooms/{room['id']}/member_sessions.json"}).status_code == 400
        assert ".breezeteam" not in root_names

        sw_main = c.post("/api/rooms/main/select").json()
        assert sw_main["messages"] == []
        main_ctx = c.get("/api/context").json()
        assert main_ctx["room"]["id"] == "main"
        assert main_ctx["group_context"]["total_messages"] == 0
        main_members = {m["id"]: m for m in main_ctx["members"]}
        assert main_members["coder"]["session_id"] == ""

        # Switching back to demo-room restores its full history and sessions
        sw_back = c.post(f"/api/rooms/{room['id']}/select").json()
        assert len(sw_back["messages"]) >= 3
        back_ctx = c.get("/api/context").json()
        assert {m["id"]: m for m in back_ctx["members"]}["coder"]["session_id"] == "sess-coder-42"


def test_legacy_state_dir_and_root_room_files_migrate_to_breezeteam(tmp_path: Path):
    """Legacy `.kentc-agent/breezeteam/` and root-level chat/session files auto-migrate once to `.breezeteam/rooms/main/`."""
    legacy_state = tmp_path / ".kentc-agent" / "breezeteam"
    (legacy_state / "messages").mkdir(parents=True)
    legacy_msg = {
        "id": "m-legacy01",
        "ts": 1700000000.0,
        "sender_type": "user",
        "sender_id": "user",
        "sender_name": "User",
        "text": "legacy hello",
        "mentions": [],
    }
    (legacy_state / "chat.jsonl").write_text(json.dumps(legacy_msg) + "\n", encoding="utf-8")
    (legacy_state / "member_sessions.json").write_text(json.dumps({"coder": "legacy-thread-99"}), encoding="utf-8")
    (legacy_state / "messages" / "m-legacy01.md").write_text("# legacy hello\n", encoding="utf-8")

    store = TeamStore(tmp_path)
    new_state = tmp_path / ".breezeteam"
    main_dir = new_state / "rooms" / "main"
    assert (main_dir / "chat.jsonl").is_file()
    assert (main_dir / "member_sessions.json").is_file()
    assert (main_dir / "messages" / "m-legacy01.md").is_file()
    assert not legacy_state.exists()
    assert not (new_state / "chat.jsonl").exists()
    assert not (new_state / "member_sessions.json").exists()

    msgs = store.list_messages(room_id="main")
    assert len(msgs) == 1 and msgs[0].text == "legacy hello"
    assert store.get_member_session("coder", room_id="main") == "legacy-thread-99"


def test_per_room_team_config_native_skills_and_personas(tmp_path: Path):
    """Team Config tab only exposes native kentc-agent skills/personas (ignoring workspace skills),
    persists per room, injects into system instructions, and delivers mid-session CLI updates."""
    # Seed a workspace-local skill & persona that MUST NOT appear in BreezeTeam's native catalog
    (tmp_path / "skills").mkdir()
    (tmp_path / "skills" / "workspace-only-skill.md").write_text("# Workspace Only\nDo not list.", encoding="utf-8")
    (tmp_path / "personas").mkdir()
    (tmp_path / "personas" / "workspace-only.md").write_text("# Workspace Only Persona", encoding="utf-8")

    captured: list[tuple[str, str, str, str]] = []

    def fake_runner(member: TeamMember, prompt: str, *, system_instructions: str = "", session_id: str = "", **kwargs) -> RunResult:
        captured.append((member.id, session_id, system_instructions, prompt))
        return RunResult(text=f"ok from @{member.id}", session_id=session_id or f"cli-{member.id}-1")

    rt = TeamRuntime(tmp_path, Settings(), runner=fake_runner)
    with TestClient(create_app(rt)) as c:
        # 1. Native catalog reads strictly from kentc-agent repo, never workspace skills/personas
        tc_main = c.get("/api/team-config").json()
        skill_names = {s["name"] for s in tc_main["catalog"]["skills"]}
        persona_ids = {p["id"] for p in tc_main["catalog"]["personas"]}
        assert "blog-interactive-2d-html" in skill_names
        assert "decision-tradeoff-analysis" in skill_names
        assert "workspace-only-skill" not in skill_names
        assert "catty/main" in persona_ids
        assert "workspace-only" not in persona_ids

        # Reject unknown native skill / persona
        assert c.put("/api/team-config/coder", json={"skills": ["workspace-only-skill"]}).status_code == 400
        assert c.put("/api/team-config/coder", json={"persona": "workspace-only"}).status_code == 400

        # 2. Create a room and assign persona + multi-select skills to @coder only in this room
        room = c.post("/api/rooms", json={"name": "Design Lab"}).json()["room"]
        upd = c.put(
            "/api/team-config/coder",
            json={
                "room_id": room["id"],
                "persona": "catty/main",
                "skills": ["blog-interactive-2d-html", "decision-tradeoff-analysis"],
            },
        )
        assert upd.status_code == 200
        upd_members = {m["id"]: m for m in upd.json()["members"]}
        assert upd_members["coder"]["persona"] == "catty/main"
        assert upd_members["coder"]["skills"] == ["blog-interactive-2d-html", "decision-tradeoff-analysis"]

        # Persisted per room and blocked from /api/file preview
        cfg_file = tmp_path / ".breezeteam" / "rooms" / room["id"] / "team_config.json"
        assert cfg_file.is_file()
        assert c.get("/api/file", params={"path": f".breezeteam/rooms/{room['id']}/team_config.json"}).status_code == 400

        # Main room stays clean and unaffected
        main_members = {m["id"]: m for m in c.get("/api/team-config", params={"room": "main"}).json()["members"]}
        assert main_members["coder"]["persona"] == ""
        assert main_members["coder"]["skills"] == []

        # 3. Context inspector & first turn in Design Lab include assigned persona + both native skills
        ctx = c.get("/api/context", params={"room": room["id"]}).json()
        coder_ctx = {m["id"]: m for m in ctx["members"]}["coder"]
        assert coder_ctx["persona"] == "catty/main"
        assert coder_ctx["skills"] == ["blog-interactive-2d-html", "decision-tradeoff-analysis"]
        assert "Assigned Persona (`catty/main`)" in coder_ctx["system_instructions"]
        assert "Native Skill: `blog-interactive-2d-html`" in coder_ctx["system_instructions"]
        assert "Native Skill: `decision-tradeoff-analysis`" in coder_ctx["system_instructions"]

        assert c.post("/api/chat", json={"text": "@codex draft explainer", "room_id": room["id"]}).status_code == 200
        assert rt.wait_idle(timeout=5.0)
        assert len(captured) == 1
        assert "Assigned Persona (`catty/main`)" in captured[0][2]
        assert "Native Skill: `blog-interactive-2d-html`" in captured[0][2]

        # 4. Mid-session config change on resumed CLI session delivers a one-time Room Team Config Updated block
        assert c.put(
            "/api/team-config/coder",
            json={"room_id": room["id"], "persona": "catty/ui", "skills": ["stepped-diagram-html"]},
        ).status_code == 200
        assert c.post("/api/chat", json={"text": "@codex refine diagram", "room_id": room["id"]}).status_code == 200
        assert rt.wait_idle(timeout=5.0)
        assert len(captured) == 2
        assert captured[1][1] == "cli-coder-1"  # resumed CLI session
        assert "Room Team Config Updated" in captured[1][3]
        assert "Assigned Persona (`catty/ui`)" in captured[1][3]
        assert "Native Skill: `stepped-diagram-html`" in captured[1][3]

        # 5. Next turn with unchanged config does NOT re-send the delta block
        assert c.post("/api/chat", json={"text": "@codex polish spacing", "room_id": room["id"]}).status_code == 200
        assert rt.wait_idle(timeout=5.0)
        assert len(captured) == 3
        assert "Room Team Config Updated" not in captured[2][3]
