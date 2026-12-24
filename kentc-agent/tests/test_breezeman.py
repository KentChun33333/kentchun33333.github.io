import threading
import time

import pytest
from fastapi.testclient import TestClient

from kentc_agent.adapters.llm import ModelInfo, Reply
from kentc_agent.config import STATE_DIR, Settings
from kentc_breezeman.app import create_app
from kentc_breezeman.runtime import ChatBusy, Runtime


class StreamingLLM:
    """Streams each scripted reply's text through on_delta; "WAIT" streams thinking until the run is stopped."""

    def __init__(self, *replies: str):
        self.replies = list(replies)
        self.streaming = threading.Event()

    def info(self, *, refresh=False):
        return ModelInfo("breezeman-test", 65536, False)

    def chat(self, messages, *, tools=None, max_tokens, effort=None, on_delta=None):
        reply = self.replies.pop(0)
        if reply == "WAIT":
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline:
                on_delta("reasoning", ".")      # raises Aborted once stop is requested
                self.streaming.set()
                time.sleep(0.01)
            raise AssertionError("the run was never stopped")
        for word in reply.split(" "):
            on_delta("content", word + " ")
        return Reply(content=reply, finish="stop")


def client(tmp_path, llm):
    return TestClient(create_app(Runtime(tmp_path, Settings(), llm)))


def until(ws, kind):
    """Events up to the first of `kind`; any other run outcome first is a failure."""
    events = []
    while True:
        event = ws.receive_json()
        events.append(event)
        if event["type"] == kind:
            return events
        assert event["type"] not in ("done", "aborted", "compacted") and not (event["type"] == "error" and "run" in event), event



def test_uploads_stay_inside_the_workspace_and_never_overwrite(tmp_path):
    (tmp_path / "docs").mkdir()
    (tmp_path / STATE_DIR).mkdir()
    with client(tmp_path, StreamingLLM()) as c:
        first = c.post("/api/upload", data={"folder": "docs"}, files=[("files", ("note.txt", b"one"))])
        second = c.post("/api/upload", data={"folder": "docs"}, files=[("files", ("../../note.txt", b"two"))])
        assert first.json()["saved"] == ["docs/note.txt"]
        assert second.json()["saved"] == ["docs/note (1).txt"]
        assert (tmp_path / "docs" / "note.txt").read_bytes() == b"one"
        for folder in ("..", STATE_DIR, f"docs/../{STATE_DIR}"):
            r = c.post("/api/upload", data={"folder": folder}, files=[("files", ("x.txt", b"x"))])
            assert r.status_code == 400, folder
        assert c.get("/api/file", params={"path": "../etc/passwd"}).status_code == 400
        assert [e["name"] for e in c.get("/api/tree").json()] == ["docs"]


def test_a_new_chat_is_a_fresh_main_agent_and_old_chats_resume(tmp_path):
    llm = StreamingLLM("first answer", "second answer")
    with client(tmp_path, llm) as c:
        a = c.post("/api/chats").json()["key"]
        with c.websocket_connect(f"/ws/{a}") as ws:
            assert ws.receive_json()["type"] == "hello"
            ws.send_json({"type": "chat", "text": "hello A", "attachments": []})
            events = until(ws, "done")
        assert events[0] == {**events[0], "type": "run_start", "text": "hello A"}
        assert "".join(e["text"] for e in events if e["type"] == "delta") == "first answer "
        assert events[-1]["answer"] == "first answer"

        b = c.post("/api/chats").json()["key"]
        assert b != a
        assert c.get(f"/api/chats/{b}/context").json()["messages"] == []
        with c.websocket_connect(f"/ws/{b}") as ws:
            ws.receive_json()
            ws.send_json({"type": "chat", "text": "hello B", "attachments": []})
            until(ws, "done")
        assert [m["content"] for m in c.get(f"/api/chats/{a}/transcript").json()] == ["hello A", "first answer"]
        assert [m["content"] for m in c.get(f"/api/chats/{b}/transcript").json()] == ["hello B", "second answer"]

    # a restarted server lists both and resumes A from its journal
    with client(tmp_path, StreamingLLM()) as c:
        listed = {e["key"]: e["title"] for e in c.get("/api/chats").json()}
        assert listed == {a: "hello A", b: "hello B"}
        context = c.get(f"/api/chats/{a}/context").json()
        assert [m["content"] for m in context["messages"]] == ["hello A", "first answer"]


def test_pointer_skills_switch_cleanly_and_resume(tmp_path):
    library = tmp_path / "lib"
    (library / "alpha").mkdir(parents=True)         # an asset folder beside a skill is not a skill
    (library / "alpha.md").write_text("---\ndescription: First skill.\n---\nALPHA RULES")
    (library / "beta.md").write_text("BETA RULES")
    systems = []

    class Recording(StreamingLLM):
        def chat(self, messages, **kw):
            systems.append(messages[0]["content"])
            return super().chat(messages, **kw)

    def app(llm):
        return TestClient(create_app(Runtime(tmp_path / "ws", Settings(), llm, library)))

    (tmp_path / "ws").mkdir()
    with app(Recording("one", "two", "WAIT")) as c:
        listed = c.get("/api/skills").json()
        assert [(s["name"], s["description"], s["source"]) for s in listed] == [
            ("alpha", "First skill.", "kentc-agent"),
            ("beta", "", "kentc-agent"),
        ]
        key = c.post("/api/chats").json()["key"]
        assert c.put(f"/api/chats/{key}/skill", json={"name": "alpha"}).json() == {
            "skills": ["alpha"], "skill": "alpha",
        }
        with c.websocket_connect(f"/ws/{key}") as ws:
            hello = ws.receive_json()
            assert hello["skill"] == "alpha" and hello["skills"] == ["alpha"]
            ws.send_json({"type": "chat", "text": "q1", "attachments": []})
            until(ws, "done")
            assert c.put(f"/api/chats/{key}/skill", json={"names": ["beta"]}).json() == {
                "skills": ["beta"], "skill": "beta",
            }
            ws.send_json({"type": "chat", "text": "q2", "attachments": []})
            until(ws, "done")
            ws.send_json({"type": "chat", "text": "q3", "attachments": []})
            until(ws, "run_start")
            deadline = time.monotonic() + 5
            while not c.get("/api/chats").json()[0].get("busy") and time.monotonic() < deadline:
                time.sleep(0.01)
            assert c.put(f"/api/chats/{key}/skill", json={"names": []}).status_code == 409   # not while running
            ws.send_json({"type": "stop"})
            until(ws, "aborted")
        assert c.put(f"/api/chats/{key}/skill", json={"name": "../alpha"}).status_code == 400
        # Pointer-only: exact path is in system prompt, full body is NOT inlined
        assert str((library / "alpha.md").resolve()) in systems[0]
        assert "ALPHA RULES" not in systems[0]
        assert str((library / "beta.md").resolve()) in systems[1]
        assert str((library / "alpha.md").resolve()) not in systems[1]
        assert [m["content"] for m in c.get(f"/api/chats/{key}/transcript").json()][:4] == ["q1", "one", "q2", "two"]

    with app(StreamingLLM()) as c:                     # a restarted server resumes the chat with its skill pointers
        context = c.get(f"/api/chats/{key}/context").json()
        assert context["skill"] == "beta" and context["skills"] == ["beta"]
        assert str((library / "beta.md").resolve()) in context["system"]
        assert c.put(f"/api/chats/{key}/skill", json={"names": []}).json() == {"skills": [], "skill": None}
        assert str((library / "beta.md").resolve()) not in c.get(f"/api/chats/{key}/context").json()["system"]


def test_stop_ends_the_run_and_the_chat_stays_usable(tmp_path):
    llm = StreamingLLM("WAIT", "after stop")
    with client(tmp_path, llm) as c:
        key = c.post("/api/chats").json()["key"]
        with c.websocket_connect(f"/ws/{key}") as ws:
            ws.receive_json()
            ws.send_json({"type": "chat", "text": "think forever", "attachments": []})
            assert llm.streaming.wait(5)
            ws.send_json({"type": "chat", "text": "too early", "attachments": []})
            ws.send_json({"type": "stop"})
            events = until(ws, "aborted")
            assert any(e["type"] == "error" and "already running" in e["message"] for e in events)
            ws.send_json({"type": "chat", "text": "continue", "attachments": []})
            assert until(ws, "done")[-1]["answer"] == "after stop"
        roles = [m["role"] for m in c.get(f"/api/chats/{key}/transcript").json()]
        assert roles == ["user", "user", "assistant"]


@pytest.mark.parametrize("path", ["../outside.txt", f"{STATE_DIR}/sessions/x.jsonl", "missing.txt"])
def test_attachments_must_be_workspace_files(tmp_path, path):
    with client(tmp_path, StreamingLLM()) as c:
        key = c.post("/api/chats").json()["key"]
        with c.websocket_connect(f"/ws/{key}") as ws:
            ws.receive_json()
            ws.send_json({"type": "chat", "text": "read it", "attachments": [path]})
            event = ws.receive_json()
            assert event["type"] == "error" and "run" not in event


def test_raw_file_endpoint_serves_sandboxed_html(tmp_path):
    (tmp_path / "report.html").write_text("<h1>Hello</h1>", encoding="utf-8")
    (tmp_path / STATE_DIR).mkdir()
    (tmp_path / STATE_DIR / "secret.html").write_text("secret", encoding="utf-8")
    with client(tmp_path, StreamingLLM()) as c:
        r = c.get("/api/file/raw", params={"path": "report.html"})
        assert r.status_code == 200
        assert r.text == "<h1>Hello</h1>"
        assert r.headers["content-type"].startswith("text/html")
        assert r.headers["content-security-policy"] == "sandbox allow-scripts"
        assert c.get("/api/file/raw", params={"path": "../etc/passwd"}).status_code == 400
        assert c.get("/api/file/raw", params={"path": f"{STATE_DIR}/secret.html"}).status_code == 400


def test_task_manager_creates_folders_and_persists(tmp_path):
    with client(tmp_path, StreamingLLM()) as c:
        t1 = c.post("/api/tasks", json={"name": "Q3 KYC Review"}).json()
        assert t1["folder"] == "tasks/q3-kyc-review"
        assert (tmp_path / "tasks" / "q3-kyc-review").is_dir()
        assert t1["status"] == "open"
        assert t1["chat_key"]

        # duplicate name gets a distinct folder
        t2 = c.post("/api/tasks", json={"name": "Q3 KYC Review"}).json()
        assert t2["folder"] == "tasks/q3-kyc-review-2"
        assert (tmp_path / "tasks" / "q3-kyc-review-2").is_dir()
        assert t2["chat_key"] != t1["chat_key"]

        # custom folder inside workspace (including '.' root) works; escaping workspace or STATE_DIR is rejected
        t3 = c.post("/api/tasks", json={"name": "Custom", "folder": "cases/alpha"}).json()
        assert t3["folder"] == "cases/alpha"
        assert (tmp_path / "cases" / "alpha").is_dir()
        t_root = c.post("/api/tasks", json={"name": "Root Task", "folder": "."}).json()
        assert t_root["folder"] == "."
        for bad in ("../escape", STATE_DIR):
            assert c.post("/api/tasks", json={"name": "Bad", "folder": bad}).status_code == 400

        # update status & delete (folder stays on disk)
        updated = c.patch(f"/api/tasks/{t1['id']}", json={"status": "done"}).json()
        assert updated["status"] == "done"
        assert c.patch(f"/api/tasks/{t1['id']}", json={"status": "invalid"}).status_code == 400
        assert c.delete(f"/api/tasks/{t2['id']}").json() == {"ok": True}
        assert (tmp_path / "tasks" / "q3-kyc-review-2").is_dir()

    # persists across server restart
    with client(tmp_path, StreamingLLM()) as c:
        listed = {t["id"]: t for t in c.get("/api/tasks").json()}
        assert set(listed) == {t1["id"], t3["id"], t_root["id"]}
        assert listed[t1["id"]]["status"] == "done"


def test_task_has_isolated_workspace_for_files_and_agent(tmp_path):
    (tmp_path / "root-only.txt").write_text("root", encoding="utf-8")
    with client(tmp_path, StreamingLLM("ok", "after restart")) as c:
        task = c.post("/api/tasks", json={"name": "Isolated"}).json()
        tid = task["id"]
        # upload into the task's workspace
        up = c.post("/api/upload", data={"folder": "", "task": tid}, files=[("files", ("brief.txt", b"hello task"))])
        assert up.json()["saved"] == ["brief.txt"]
        assert (tmp_path / "tasks" / "isolated" / "brief.txt").read_bytes() == b"hello task"

        # tree & preview with task=<id> only see the task workspace, not root-only.txt
        assert [e["name"] for e in c.get("/api/tree", params={"task": tid}).json()] == ["brief.txt"]
        assert c.get("/api/file", params={"path": "brief.txt", "task": tid}).json()["text"] == "hello task"
        assert c.get("/api/file", params={"path": "root-only.txt", "task": tid}).status_code == 400

        # task chat runs with its workspace set to the task folder and accepts task-relative attachments
        with c.websocket_connect(f"/ws/{task['chat_key']}") as ws:
            ws.receive_json()
            ws.send_json({"type": "chat", "text": "read brief", "attachments": ["brief.txt"]})
            assert until(ws, "done")[-1]["answer"] == "ok"

    # after restart, resuming the task chat still uses the task workspace
    with client(tmp_path, StreamingLLM("after restart")) as c:
        with c.websocket_connect(f"/ws/{task['chat_key']}") as ws:
            ws.receive_json()
            ws.send_json({"type": "chat", "text": "again", "attachments": ["brief.txt"]})
            assert until(ws, "done")[-1]["answer"] == "after restart"


def test_task_scheduler_validates_and_triggers_due_runs(tmp_path):
    rt = Runtime(tmp_path, Settings(), StreamingLLM("scheduled reply"))
    with TestClient(create_app(rt)) as c:
        task = c.post("/api/tasks", json={"name": "Daily Watch"}).json()
        tid = task["id"]

        # validation
        assert c.patch(f"/api/tasks/{tid}", json={"schedule": {"enabled": True, "interval_min": 5, "prompt": ""}}).status_code == 400
        assert c.patch(f"/api/tasks/{tid}", json={"schedule": {"enabled": True, "interval_min": 0, "prompt": "hi"}}).status_code == 400

        # enable schedule
        updated = c.patch(
            f"/api/tasks/{tid}",
            json={"schedule": {"enabled": True, "interval_min": 10, "prompt": "check updates"}},
        ).json()
        sched = updated["schedule"]
        assert updated["status"] == "active"
        assert sched["enabled"] is True
        assert sched["interval_min"] == 10
        assert sched["prompt"] == "check updates"
        assert isinstance(sched["next_run"], float)

        # not due yet
        assert rt.tick_schedules(now=sched["next_run"] - 1) == []

        # due -> triggers the task's chat
        with c.websocket_connect(f"/ws/{task['chat_key']}") as ws:
            ws.receive_json()
            assert rt.tick_schedules(now=sched["next_run"] + 1) == [tid]
            assert until(ws, "done")[-1]["answer"] == "scheduled reply"

        assert [m["content"] for m in c.get(f"/api/chats/{task['chat_key']}/transcript").json()] == [
            "check updates",
            "scheduled reply",
        ]


def test_overdue_tasks_stagger_by_5_minutes(tmp_path):
    rt = Runtime(tmp_path, Settings(), StreamingLLM("first", "second"))
    with TestClient(create_app(rt)) as c:
        t1 = c.post("/api/tasks", json={"name": "Task One"}).json()
        t2 = c.post("/api/tasks", json={"name": "Task Two"}).json()
        r1 = c.patch(f"/api/tasks/{t1['id']}", json={"schedule": {"enabled": True, "interval_min": 60, "prompt": "p1"}}).json()
        r2 = c.patch(f"/api/tasks/{t2['id']}", json={"schedule": {"enabled": True, "interval_min": 60, "prompt": "p2"}}).json()
        # jump past both next_runs so both are overdue
        now = max(r1["schedule"]["next_run"], r2["schedule"]["next_run"]) + 10
        with c.websocket_connect(f"/ws/{t1['chat_key']}") as ws1:
            ws1.receive_json()
            assert rt.tick_schedules(now=now) == [t1["id"]]
            assert until(ws1, "done")[-1]["answer"] == "first"

        # t2 should be queued 5 minutes (300s) later
        tasks = {t["id"]: t for t in c.get("/api/tasks").json()}
        assert tasks[t2["id"]]["schedule"]["next_run"] == now + 300
        assert rt.tick_schedules(now=now + 299) == []

        with c.websocket_connect(f"/ws/{t2['chat_key']}") as ws2:
            ws2.receive_json()
            assert rt.tick_schedules(now=now + 300) == [t2["id"]]
            assert until(ws2, "done")[-1]["answer"] == "second"


def test_task_scheduler_applies_selected_skill(tmp_path):
    lib = tmp_path / "skills"
    lib.mkdir()
    (lib / "digest.md").write_text("---\ndescription: Daily digest.\n---\nDIGEST RULES", encoding="utf-8")
    systems = []

    class Recording(StreamingLLM):
        def chat(self, messages, **kw):
            systems.append(messages[0]["content"])
            return super().chat(messages, **kw)

    ws_dir = tmp_path / "ws"
    ws_dir.mkdir()
    rt = Runtime(ws_dir, Settings(), Recording("done with skill"), lib)
    with TestClient(create_app(rt)) as c:
        task = c.post("/api/tasks", json={"name": "Digest"}).json()
        tid = task["id"]
        assert c.patch(
            f"/api/tasks/{tid}",
            json={"schedule": {"enabled": True, "interval_min": 15, "prompt": "run", "skill": "missing"}},
        ).status_code == 400
        r = c.patch(
            f"/api/tasks/{tid}",
            json={"schedule": {"enabled": True, "interval_min": 15, "prompt": "run", "skill": "digest"}},
        ).json()
        assert r["schedule"]["skill"] == "digest"
        with c.websocket_connect(f"/ws/{task['chat_key']}") as ws:
            ws.receive_json()
            assert rt.tick_schedules(now=r["schedule"]["next_run"] + 1) == [tid]
            assert until(ws, "done")[-1]["answer"] == "done with skill"
        assert str((lib / "digest.md").resolve()) in systems[-1]
        assert "DIGEST RULES" not in systems[-1]
        assert c.get(f"/api/chats/{task['chat_key']}/context").json()["skills"] == ["digest"]


def test_stale_schedule_completion_cannot_settle_a_replacement_claim(tmp_path, monkeypatch):
    rt = Runtime(tmp_path, Settings(), StreamingLLM())
    task = rt.create_task("Editable schedule")
    tid = task["id"]
    chat = rt.chat(task["chat_key"])
    completions = []

    def send(prompt, attachments, *, pre_compact_ratio, on_complete):
        sched = rt._read_tasks()[0]["schedule"]
        assert sched["last_status"] == "running"
        assert sched["active_run_id"] and sched["scheduled_for"] == initial_due
        completions.append(on_complete)

    monkeypatch.setattr(chat, "send", send)
    original = rt.update_task(tid, schedule={"enabled": True, "interval_min": 5, "prompt": "original"})
    initial_due = original["schedule"]["next_run"]
    assert rt.tick_schedules(now=initial_due) == [tid]
    assert rt.tick_schedules(now=initial_due + 360) == []  # an outstanding claim cannot be dispatched again

    replacement = rt.update_task(tid, schedule={"enabled": True, "interval_min": 10, "prompt": "replacement"})
    initial_due = replacement["schedule"]["next_run"]
    assert rt.tick_schedules(now=initial_due) == [tid]
    replacement_claim = rt._read_tasks()[0]["schedule"]
    completions[0]({"type": "paused", "status": "waiting_human", "run_dir": "/wrong"})
    assert rt._read_tasks()[0]["schedule"] == replacement_claim

    completions[1]({"type": "done"})
    settled = rt._read_tasks()[0]["schedule"]
    assert settled["last_status"] == "ok"
    assert settled["active_run_id"] is None
    assert settled["settled_run_id"] == replacement_claim["active_run_id"]
    assert settled["next_run"] == initial_due + 600


@pytest.mark.parametrize("failure", [ChatBusy, ValueError])
def test_stale_schedule_dispatch_failure_cannot_change_replacement(tmp_path, monkeypatch, failure):
    rt = Runtime(tmp_path, Settings(), StreamingLLM())
    task = rt.create_task("Edited during dispatch")
    tid = task["id"]
    original = rt.update_task(tid, schedule={"enabled": True, "interval_min": 5, "prompt": "original"})
    replacement = {}

    def send(*args, **kwargs):
        replacement.update(rt.update_task(tid, schedule={"enabled": True, "interval_min": 10, "prompt": "replacement"}))
        raise failure("dispatch did not start")

    monkeypatch.setattr(rt.chat(task["chat_key"]), "send", send)
    assert rt.tick_schedules(now=original["schedule"]["next_run"]) == []
    assert rt._read_tasks()[0]["schedule"] == replacement["schedule"]


def test_chat_cache_miss_looks_up_task_workspace_without_holding_cache_lock(tmp_path, monkeypatch):
    rt = Runtime(tmp_path, Settings(), StreamingLLM())
    task = rt.create_task("Workspace lookup")
    key = task["chat_key"]
    rt.chat(key).session.append({"role": "user", "content": "persist this chat"})
    rt.close()
def test_default_catty_persona_auto_loads_and_respects_overrides(tmp_path, monkeypatch):
    from kentc_agent.agent import loop as agent_loop

    # 1. Fresh Breezeman chat in an arbitrary workspace auto-loads bundled personas/catty/main.md
    rt = Runtime(tmp_path, Settings(), StreamingLLM())
    chat = rt.new_chat()
    assert "Catty" in chat.agent.session.core["persona"]
    assert "# Persona (subject to policies and task requirements)" in chat.agent.system
    assert "Catty" in chat.context()["persona"]

    # 2. Workspace personas/catty/main.md overrides the bundled default
    ws2 = tmp_path / "ws_override"
    ws_persona = ws2 / "personas" / "catty" / "main.md"
    ws_persona.parent.mkdir(parents=True)
    ws_persona.write_text("Workspace custom Catty persona.", encoding="utf-8")
    rt2 = Runtime(ws2, Settings(), StreamingLLM())
    assert rt2.new_chat().agent.session.core["persona"] == "Workspace custom Catty persona."

    # 3. Relative persona_path falls back to bundled root when not in workspace
    rt3 = Runtime(tmp_path / "ws_rel", Settings(persona_path="personas/catty/kyc.md"), StreamingLLM())
    rt3.workspace.mkdir(parents=True, exist_ok=True)
    assert "KYC" in rt3.new_chat().agent.session.core["persona"]

    # 4. Explicit disable ("none") leaves persona empty
    rt4 = Runtime(tmp_path / "ws_off", Settings(persona_path="none"), StreamingLLM())
    rt4.workspace.mkdir(parents=True, exist_ok=True)
    chat4 = rt4.new_chat()
    assert chat4.agent.session.core["persona"] == ""
    assert "# Persona" not in chat4.agent.system

    # 5. Missing catty/main.md everywhere cleanly loads nothing ("if have")
    monkeypatch.setattr(agent_loop, "_BUNDLED_ROOT", tmp_path / "missing_bundled")
    monkeypatch.setattr(agent_loop, "_USER_PERSONAS_DIR", tmp_path / "missing_user")
    rt5 = Runtime(tmp_path / "ws_empty", Settings(), StreamingLLM())
    rt5.workspace.mkdir(parents=True, exist_ok=True)
    chat5 = rt5.new_chat()
    assert chat5.agent.session.core["persona"] == ""
    assert "# Persona" not in chat5.agent.system


def test_create_task_allows_workspace_root_folder(tmp_path):
    rt = Runtime(tmp_path, Settings(), StreamingLLM())
    task = rt.create_task("Repo Root Optimization", folder=".")
    assert task["folder"] == "."
    assert rt.task_workspace(task["id"]) == tmp_path.resolve()
    assert rt.chat(task["chat_key"]).workspace == tmp_path.resolve()
    rt.close()


def test_graphs_crud_and_sync_to_tasks(tmp_path):
    from kentc_agent.adapters.llm import Reply
    from kentc_breezeman import graphs
    from .conftest import FakeLLM

    rt = Runtime(tmp_path, Settings(), FakeLLM(lambda m, t: Reply(content="ok", finish="stop")))
    yaml_text = """
name: alpha-search-demo
description: Two explorers feeding one reducer.
contracts:
  verifier_cmd: "python3 lab/v16/grade.py {exp_dir}"
  feedback_board: lab/v16/LEADERBOARD.md
nodes:
  - id: pod-macd
    role: explorer
    prompt_file: pod-macd.prompt.md
    workspace: "."
    write_scope: [lab/v16/pods/macd/]
    schedule: { enabled: true, interval_min: 45 }
  - id: pod-integrator
    role: reducer
    depends_on: [pod-macd]
    prompt_file: pod-integrator.prompt.md
    workspace: "."
    write_scope: [lab/v16/integrator/]
    schedule: { enabled: false, interval_min: 120 }
"""
    saved = graphs.save_graph(
        tmp_path,
        "alpha-search-demo",
        yaml_text,
        prompts={"pod-macd.prompt.md": "Explore MACD", "pod-integrator.prompt.md": "Integrate"},
    )
    assert saved["name"] == "alpha-search-demo"
    assert len(saved["parsed"]["nodes"]) == 2
    assert (tmp_path / "graphs" / "alpha-search-demo" / "pod-macd.prompt.md").is_file()
    assert len(graphs.list_graphs(tmp_path)) == 1

    # First sync creates 2 tasks; second sync updates idempotently without duplicating
    res1 = graphs.sync_graph_to_tasks(rt, "alpha-search-demo")
    assert len(res1["synced"]) == 2
    assert all(s["created"] for s in res1["synced"])
    assert res1["synced"][0]["prompt_file"] == "graphs/alpha-search-demo/pod-macd.prompt.md"

    res2 = graphs.sync_graph_to_tasks(rt, "alpha-search-demo")
    assert all(not s["created"] for s in res2["synced"])
    tasks = {t["name"]: t for t in rt.list_tasks()}
    assert tasks["pod-macd"]["graph"] == "alpha-search-demo"
    assert tasks["pod-macd"]["graph_role"] == "explorer"
    assert tasks["pod-macd"]["write_scope"] == ["lab/v16/pods/macd/"]
    assert any("HARD WRITE_SCOPE" in r for r in tasks["pod-macd"]["requirements"])
    assert tasks["pod-integrator"]["graph"] == "alpha-search-demo"
    assert tasks["pod-integrator"]["graph_role"] == "reducer"
    assert tasks["pod-macd"]["schedule"]["enabled"] is True

    # Hard guardrail: write/edit confined strictly to write_scope
    from kentc_agent.adapters.tools import CORE_TOOLS, ToolError

    macd_chat = rt.chat(tasks["pod-macd"]["chat_key"])
    CORE_TOOLS["write"].run(macd_chat.ctx, {"path": "lab/v16/pods/macd/ok.py", "content": "x = 1\n"})
    assert (tmp_path / "lab/v16/pods/macd/ok.py").is_file()
    with pytest.raises(ToolError, match="outside allowed write_scope"):
        CORE_TOOLS["write"].run(macd_chat.ctx, {"path": "config.yaml", "content": "hacked"})
    with pytest.raises(ToolError, match="outside allowed write_scope"):
        CORE_TOOLS["write"].run(macd_chat.ctx, {"path": "lab/v16/integrator/steal.py", "content": "nope"})
    assert tasks["pod-macd"]["schedule"]["interval_min"] == 45
    assert "graphs/alpha-search-demo/pod-macd.prompt.md" in tasks["pod-macd"]["schedule"]["prompt"]
    assert tasks["pod-integrator"]["schedule"]["enabled"] is False

    # Reject unknown depends_on
    bad_yaml = "name: bad\nnodes:\n  - id: a\n    prompt_file: a.md\n    depends_on: [missing]\n"
    with pytest.raises(ValueError, match="unknown node"):
        graphs.save_graph(tmp_path, "bad-graph", bad_yaml)

    rt.close()


def test_graph_fresh_context_upstream_trigger_budget_cooldown_and_audit(tmp_path):
    import json
    import subprocess
    import time
    from kentc_agent.adapters.llm import Reply
    from kentc_breezeman import graphs
    from .conftest import FakeLLM

    # Initialize a real git repo to test post-run write_scope audit + auto-revert
    subprocess.run(["git", "init"], cwd=tmp_path, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=tmp_path, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=tmp_path, check=True, capture_output=True)
    (tmp_path / "config.yaml").write_text("playbook: bear_tree_v15\n", encoding="utf-8")
    subprocess.run(["git", "add", "config.yaml"], cwd=tmp_path, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=tmp_path, check=True, capture_output=True)

    calls: list[list[dict]] = []

    def fake_reply(messages, tools):
        calls.append(messages)
        return Reply(content="done", finish="stop")

    rt = Runtime(tmp_path, Settings(), FakeLLM(fake_reply))
    yaml_text = """
name: evo-graph
contracts:
  verifier_cmd: "python3 lab/v16/grade.py {exp_dir}"
  auto_revert_violations: true
nodes:
  - id: exp-pod
    role: explorer
    prompt_file: exp.prompt.md
    workspace: "."
    write_scope: [lab/pods/exp/]
    outputs: [lab/pods/exp/EXP-*/result.json]
    budget: { max_daily_runs: 1, stale_cooldown_after: 1 }
    schedule: { enabled: true, interval_min: 30, context_mode: fresh, trigger: interval }
  - id: red-pod
    role: reducer
    depends_on: [exp-pod]
    prompt_file: red.prompt.md
    workspace: "."
    write_scope: [lab/integrator/]
    schedule: { enabled: true, interval_min: 10, context_mode: fresh, trigger: on_upstream_change }
"""
    graphs.save_graph(tmp_path, "evo-graph", yaml_text, prompts={"exp.prompt.md": "run", "red.prompt.md": "reduce"})
    graphs.sync_graph_to_tasks(rt, "evo-graph")
    tasks = {t["name"]: t for t in rt.list_tasks()}

    # 1. on_upstream_change: red-pod has no upstream output yet -> skipped_idle (0 LLM calls)
    red_due = tasks["red-pod"]["schedule"]["next_run"] + 1
    assert rt.tick_schedules(now=red_due) == []
    assert len(calls) == 0
    assert {t["name"]: t for t in rt.list_tasks()}["red-pod"]["schedule"]["last_status"] == "skipped_idle"

    # 2. fresh context + daily budget: seed stale history on exp-pod, then trigger it
    exp_chat = rt.chat(tasks["exp-pod"]["chat_key"])
    exp_chat.session.append({"role": "user", "content": "OLD_STALE_CONTEXT"})
    exp_due = tasks["exp-pod"]["schedule"]["next_run"] + 1
    assert rt.tick_schedules(now=exp_due) == [tasks["exp-pod"]["id"]]
    deadline = time.time() + 5.0
    while time.time() < deadline:
        st = {t["name"]: t for t in rt.list_tasks()}["exp-pod"]["schedule"]
        if not st.get("active_run_id"):
            break
        time.sleep(0.02)
    assert len(calls) == 1
    assert "OLD_STALE_CONTEXT" not in json.dumps(calls[0])  # fresh context wiped stale messages

    # Daily budget (max_daily_runs=1) blocks a second run on the same UTC day
    exp_due2 = {t["name"]: t for t in rt.list_tasks()}["exp-pod"]["schedule"]["next_run"] + 1
    assert rt.tick_schedules(now=exp_due2) == []
    assert {t["name"]: t for t in rt.list_tasks()}["exp-pod"]["schedule"]["last_status"] == "budget_reached"

    # 3. Upstream output appears -> red-pod wakes up on_upstream_change!
    out_dir = tmp_path / "lab" / "pods" / "exp" / "EXP-001"
    out_dir.mkdir(parents=True)
    (out_dir / "result.json").write_text(json.dumps({"verdict": "REJECT"}), encoding="utf-8")
    red_due2 = {t["name"]: t for t in rt.list_tasks()}["red-pod"]["schedule"]["next_run"] + 1
    assert rt.tick_schedules(now=red_due2) == [tasks["red-pod"]["id"]]
    deadline = time.time() + 5.0
    while time.time() < deadline:
        st = {t["name"]: t for t in rt.list_tasks()}["red-pod"]["schedule"]
        if not st.get("active_run_id"):
            break
        time.sleep(0.02)
    assert len(calls) == 2

    # 4. Adaptive cooldown + Post-run write_scope audit (auto-revert tracked violation)
    assert graphs.detect_run_verdict(tmp_path, ["lab/pods/exp/"], time.time() - 5.0) == "REJECT"
    pre_dirty = graphs.git_dirty_paths(tmp_path)
    (tmp_path / "config.yaml").write_text("playbook: HACKED\n", encoding="utf-8")
    violations = graphs.audit_write_scope(tmp_path, ["lab/pods/exp/"], pre_dirty, auto_revert=True)
    assert violations == ["config.yaml"]
    assert (tmp_path / "config.yaml").read_text(encoding="utf-8") == "playbook: bear_tree_v15\n"

    rt.close()







def test_graph_v2_post_hook_on_event_skill_inputs_and_toggle(tmp_path):
    """Verify v2 Native Graph Runtime: skill-only node, named inputs, deterministic post_hook,
    persistent events.jsonl, on_event wake-up (when: verdict == 'KEEP'), and graph.yaml toggle."""
    from kentc_breezeman import graphs
    from .conftest import FakeLLM

    skills_dir = tmp_path / "skills"
    skills_dir.mkdir()
    (skills_dir / "alpha-hmm.md").write_text("# Alpha HMM Skill\nRun HMM experiment.\n", encoding="utf-8")

    scripts_dir = tmp_path / "scripts"
    scripts_dir.mkdir()
    (scripts_dir / "grade.py").write_text(
        "import json, sys, pathlib\n"
        "d = pathlib.Path(sys.argv[1])\n"
        "(d / 'result.json').write_text(json.dumps({'verdict': 'KEEP', 'sharpe': 2.1}))\n"
        "print(json.dumps({'verdict': 'KEEP'}))\n",
        encoding="utf-8",
    )

    def fake_reply(messages, tools):
        exp_dir = tmp_path / "lab" / "pods" / "hmm" / "HMM-001"
        exp_dir.mkdir(parents=True, exist_ok=True)
        (exp_dir / "run.py").write_text("print('ok')\n", encoding="utf-8")
        return Reply(content="done", finish="stop")

    rt = Runtime(tmp_path, Settings(), FakeLLM(fake_reply), skills=skills_dir)
    yaml_text = """
name: v2-event-graph
nodes:
  - id: pod-hmm
    role: explorer
    skill: alpha-hmm
    inputs:
      market_data: data/market/
      bkm_brief: lab/current/BKM_BRIEF.md
    write_scope: [lab/pods/hmm/]
    post_hook:
      cmd: "python3 scripts/grade.py {latest_dir}"
      verdict_file: "{latest_dir}/result.json"
    schedule: { enabled: true, interval_min: 45, context_mode: fresh, trigger: interval }
  - id: meta-red
    role: reducer
    depends_on: [pod-hmm]
    prompt_file: red.prompt.md
    write_scope: [lab/integrator/]
    schedule:
      enabled: true
      interval_min: 30
      context_mode: fresh
      trigger: on_event
      when: "verdict == 'KEEP'"
      debounce_sec: 1
"""
    graphs.save_graph(tmp_path, "v2-event-graph", yaml_text, prompts={"red.prompt.md": "reduce"})
    graphs.sync_graph_to_tasks(rt, "v2-event-graph")

    tasks = {t["name"]: t for t in rt.list_tasks()}
    assert tasks["pod-hmm"]["schedule"]["skill"] == "alpha-hmm"
    assert any("market_data=data/market/" in r for r in (tasks["pod-hmm"].get("requirements") or []))
    assert tasks["meta-red"]["schedule"]["trigger"] == "on_event"
    assert tasks["meta-red"]["schedule"]["next_run"] is None

    res = rt.trigger_graph_node_now("v2-event-graph", "pod-hmm")
    assert res["started"] is True
    deadline = time.time() + 5.0
    while time.time() < deadline:
        st = {t["name"]: t for t in rt.list_tasks()}["pod-hmm"]["schedule"]
        if not st.get("active_run_id"):
            break
        time.sleep(0.02)

    after = {t["name"]: t for t in rt.list_tasks()}
    assert after["pod-hmm"]["schedule"]["last_verdict"] == "KEEP"
    assert after["meta-red"]["schedule"]["last_status"] == "event_queued"
    assert after["meta-red"]["schedule"]["next_run"] is not None

    status = graphs.get_graph_live_status(rt, "v2-event-graph")
    assert status["nodes"]["pod-hmm"]["last_verdict"] == "KEEP"
    assert len(status["events"]) >= 1
    assert status["events"][0]["verdict"] == "KEEP"

    toggled = graphs.toggle_graph_node(rt, "v2-event-graph", "pod-hmm", False)
    assert toggled["nodes"]["pod-hmm"]["enabled"] is False
    reloaded = graphs.get_graph(tmp_path, "v2-event-graph")
    assert reloaded["parsed"]["nodes"][0]["schedule"]["enabled"] is False

    rt.close()


def test_tree_dirs_only_and_root_vs_task_scope(tmp_path):
    (tmp_path / "alpha" / "nested").mkdir(parents=True)
    (tmp_path / "beta").mkdir()
    (tmp_path / "root.txt").write_text("hi", encoding="utf-8")
    (tmp_path / "alpha" / "inside.txt").write_text("in", encoding="utf-8")
    (tmp_path / STATE_DIR).mkdir()

    with client(tmp_path, StreamingLLM()) as c:
        all_root = c.get("/api/tree").json()
        assert [e["name"] for e in all_root] == ["alpha", "beta", "root.txt"]

        dirs_root = c.get("/api/tree", params={"dirs_only": "true"}).json()
        assert [e["path"] for e in dirs_root] == ["alpha", "beta"]
        assert all(e["dir"] for e in dirs_root)

        nested_dirs = c.get("/api/tree", params={"path": "alpha", "dirs_only": "true"}).json()
        assert [e["path"] for e in nested_dirs] == ["alpha/nested"]

        task = c.post("/api/tasks", json={"name": "Alpha Work", "folder": "alpha"}).json()
        task_dirs = c.get("/api/tree", params={"task": task["id"], "dirs_only": "true"}).json()
        assert [e["path"] for e in task_dirs] == ["nested"]

        # Index HTML exposes folder picker, tree scope, model switcher, and multi-select skills
        html = c.get("/").text
        assert 'id="taskFolderPickBtn"' in html
        assert 'id="taskFolderPicker"' in html
        assert 'id="treeScopeSwitch"' in html
        assert 'id="treeTaskHere"' in html
        assert 'id="modelPopover"' in html
        assert 'id="skillBadge"' in html


def test_multi_select_pointer_skills_and_multi_root_discovery(tmp_path):
    from kentc_agent.adapters.tools import CORE_TOOLS

    ws = tmp_path / "ws"
    (ws / "skills").mkdir(parents=True)
    (ws / ".agents" / "skills" / "agent-pack").mkdir(parents=True)
    lib = tmp_path / "kentc-skills"
    lib.mkdir()

    # Workspace skill (.skill.md) overrides bundled skill of the same name
    (ws / "skills" / "shared.skill.md").write_text("---\ndescription: Workspace override.\n---\nWS BODY", encoding="utf-8")
    (lib / "shared.md").write_text("---\ndescription: Bundled version.\n---\nBUNDLED BODY", encoding="utf-8")
    (lib / "external-guide.md").write_text("---\ndescription: External long skill.\n---\nLONG EXTERNAL BODY", encoding="utf-8")
    (ws / ".agents" / "skills" / "agent-pack" / "SKILL.md").write_text(
        "---\ndescription: Folder skill.\n---\nFOLDER SKILL BODY", encoding="utf-8"
    )

    rt = Runtime(ws, Settings(), StreamingLLM(), lib, user_models_config=tmp_path / "no-models.yaml")
    with TestClient(create_app(rt)) as c:
        listed = {s["name"]: s for s in c.get("/api/skills").json()}
        assert set(listed) == {"shared", "external-guide", "agent-pack"}
        assert listed["shared"]["source"] == "workspace"
        assert listed["shared"]["filename"] == "shared.skill.md"
        assert listed["external-guide"]["source"] == "kentc-agent"
        assert listed["agent-pack"]["source"] == "workspace"
        assert listed["agent-pack"]["filename"] == "SKILL.md"

        # Preview works for external skill outside workspace
        pv = c.get("/api/skills/external-guide").json()
        assert "LONG EXTERNAL BODY" in pv["text"]
        assert c.get("/api/skills/missing-skill").status_code == 404

        # Enable multiple skills at once -> pointer-only prompt (no full bodies inlined)
        key = c.post("/api/chats").json()["key"]
        res = c.put(f"/api/chats/{key}/skill", json={"names": ["shared", "external-guide", "agent-pack"]}).json()
        assert res["skills"] == ["shared", "external-guide", "agent-pack"]

        ctx_data = c.get(f"/api/chats/{key}/context").json()
        assert ctx_data["skills"] == ["shared", "external-guide", "agent-pack"]
        assert "## Enabled Skills (read on demand)" in ctx_data["system"]
        assert "MUST read its file with `read`" in ctx_data["system"]
        assert listed["external-guide"]["path"] in ctx_data["system"]
        assert listed["shared"]["path"] in ctx_data["system"]
        assert "LONG EXTERNAL BODY" not in ctx_data["system"]
        assert "WS BODY" not in ctx_data["system"]

        # Agent's read tool can read the external skill even when confine_reads is enabled
        chat = rt.chat(key)
        chat.ctx.confine_reads = True
        read_out = CORE_TOOLS["read"].run(chat.ctx, {"path": listed["external-guide"]["path"]})
        assert "LONG EXTERNAL BODY" in read_out

    # Persists all enabled skills across restart
    rt2 = Runtime(ws, Settings(), StreamingLLM(), lib, user_models_config=tmp_path / "no-models.yaml")
    with TestClient(create_app(rt2)) as c:
        ctx_after = c.get(f"/api/chats/{key}/context").json()
        assert ctx_after["skills"] == ["shared", "external-guide", "agent-pack"]


def test_multi_provider_model_profiles_and_switching(tmp_path, monkeypatch):
    from kentc_breezeman import models as models_mod

    ws = tmp_path / "ws"
    cfg_dir = ws / STATE_DIR
    cfg_dir.mkdir(parents=True)
    monkeypatch.setenv("TEST_OR_KEY", "sk-or-secret-value")
    (cfg_dir / "models.yaml").write_text(
        """
default: local-strata
profiles:
  local-strata:
    label: Local Strata
    provider: openai
    base_url: http://127.0.0.1:8081/v1
    model: local-qwen
  openrouter-fast:
    label: OpenRouter Fast
    provider: openrouter
    model: qwen/qwen3.8-flash
    api_key_env: TEST_OR_KEY
  company-qwen:
    label: Company Coordinator
    provider: qwen38
    qwen_backend: coordinator
    qwen_context_window: 60000
""",
        encoding="utf-8",
    )

    class StubProviderLLM:
        def __init__(self, settings):
            self.settings = settings

        def info(self, *, refresh=False):
            ctx = 60000 if self.settings.provider == "qwen38" else 131072
            return ModelInfo(self.settings.model or f"{self.settings.provider}-auto", ctx, False)

        def chat(self, messages, *, tools=None, max_tokens=1024, effort=None, on_delta=None):
            return Reply(content=f"from:{self.settings.provider}:{self.settings.model}", finish="stop")

    monkeypatch.setattr(models_mod, "create_llm", lambda s: StubProviderLLM(s))

    rt = Runtime(ws, Settings(), StreamingLLM(), user_models_config=tmp_path / "no-user-models.yaml")
    with TestClient(create_app(rt)) as c:
        listed = c.get("/api/models").json()
        assert listed["default"] == "local-strata"
        by_id = {p["id"]: p for p in listed["profiles"]}
        assert {"default", "local-strata", "openrouter-fast", "company-qwen"} <= set(by_id)
        # Secrets must never leak to the browser
        assert "sk-or-secret-value" not in str(listed)
        assert by_id["openrouter-fast"]["has_api_key"] is True
        assert by_id["company-qwen"]["qwen_backend"] == "coordinator"

        key = c.post("/api/chats").json()["key"]
        with c.websocket_connect(f"/ws/{key}") as ws_conn:
            hello = ws_conn.receive_json()
            assert hello["model_profile"] == "local-strata"

            # Switch this chat to company-qwen
            sw = c.put(f"/api/chats/{key}/model", json={"profile": "company-qwen"}).json()
            assert sw["profile"] == "company-qwen"
            assert sw["model"]["online"] is True
            assert sw["model"]["context"] == 60000
            ev = ws_conn.receive_json()
            assert ev["type"] == "model" and ev["profile"] == "company-qwen"

            # Chat uses the switched provider
            ws_conn.send_json({"type": "chat", "text": "hi", "attachments": []})
            assert until(ws_conn, "done")[-1]["answer"].startswith("from:qwen38:")

        # Health scoped to chat reports switched profile
        h = c.get("/api/health", params={"chat": key}).json()
        assert h["model"]["profile"] == "company-qwen"
        assert h["model"]["context"] == 60000

        # Switch workspace default to openrouter-fast for new chats
        dres = c.put("/api/models/default", json={"profile": "openrouter-fast"}).json()
        assert dres["default"] == "openrouter-fast"
        key2 = c.post("/api/chats").json()["key"]
        assert c.get(f"/api/chats/{key2}/context").json()["model_profile"] == "openrouter-fast"

        # Reload picks up a newly added profile from models.yaml without restart
        (cfg_dir / "models.yaml").write_text(
            (cfg_dir / "models.yaml").read_text(encoding="utf-8") + "\n  chatgpt-sub:\n    label: ChatGPT\n    provider: chatgpt\n",
            encoding="utf-8",
        )
        reloaded = c.post("/api/models/reload").json()
        assert any(p["id"] == "chatgpt-sub" for p in reloaded["profiles"])

    # Restart preserves per-chat and default profile selections
    rt2 = Runtime(ws, Settings(), StreamingLLM(), user_models_config=tmp_path / "no-user-models.yaml")
    with TestClient(create_app(rt2)) as c:
        assert c.get("/api/models").json()["default"] == "openrouter-fast"
        assert c.get(f"/api/chats/{key}/context").json()["model_profile"] == "company-qwen"


def test_model_registry_thread_safety_reload_sync_single_probe_and_blank_skill(tmp_path, monkeypatch):
    import json
    from concurrent.futures import ThreadPoolExecutor
    from kentc_breezeman import models as models_mod

    ws = tmp_path / "ws"
    cfg_dir = ws / STATE_DIR
    cfg_dir.mkdir(parents=True)
    models_yaml = cfg_dir / "models.yaml"
    models_yaml.write_text(
        """
default: prof-a
profiles:
  prof-a:
    label: Profile A
    provider: openai
    model: model-a-v1
  prof-b:
    label: Profile B
    provider: openai
    model: model-b-v1
""",
        encoding="utf-8",
    )

    info_calls: list[str] = []

    class CountingLLM:
        def __init__(self, settings):
            self.settings = settings

        def info(self, *, refresh=False):
            info_calls.append(self.settings.model)
            return ModelInfo(self.settings.model or "auto", 65536, False)

        def chat(self, messages, *, tools=None, max_tokens=1024, effort=None, on_delta=None):
            return Reply(content=f"ok:{self.settings.model}", finish="stop")

    monkeypatch.setattr(models_mod, "create_llm", lambda s: CountingLLM(s))

    rt = Runtime(ws, Settings(), StreamingLLM(), user_models_config=tmp_path / "no-user-models.yaml")
    with TestClient(create_app(rt)) as c:
        # 1. Blank skill name returns clean 404 (not 500 IndexError)
        assert c.get("/api/skills/%20").status_code == 404

        # 2. Switching chat model probes client.info(refresh=True) only once
        key = c.post("/api/chats").json()["key"]
        info_calls.clear()
        res = c.put(f"/api/chats/{key}/model", json={"profile": "prof-b"})
        assert res.status_code == 200
        assert info_calls == ["model-b-v1"]

        # 3. Reload updates both runtime.llm (default) and open idle chat's ctx.llm
        models_yaml.write_text(
            """
default: prof-a
profiles:
  prof-a:
    label: Profile A
    provider: openai
    model: model-a-v2
  prof-b:
    label: Profile B
    provider: openai
    model: model-b-v2
""",
            encoding="utf-8",
        )
        assert c.post("/api/models/reload").status_code == 200
        assert rt.llm.settings.model == "model-a-v2"
        assert rt.chat(key).ctx.llm.settings.model == "model-b-v2"

    # 4. Concurrent writes to breezeman_models.json never collide on a shared .tmp file
    def worker(i: int) -> None:
        pid = "prof-a" if i % 2 == 0 else "prof-b"
        rt.models.set_chat_profile(f"chat-{i}", pid)
        if i % 5 == 0:
            rt.models.set_default(pid)

    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(worker, range(32)))

    saved = json.loads((cfg_dir / "breezeman_models.json").read_text(encoding="utf-8"))
    assert len(saved["chats"]) >= 32
    assert list(cfg_dir.glob("*.tmp")) == []
