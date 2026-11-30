"""Acceptance tests for the unified Finite-State Workflow (FSM) engine in kentc_agent.fsm_workflow."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from kentc_agent.adapters.llm import Reply, Usage
from kentc_agent.fsm_workflow import BUNDLED, NeedsAnswer, Runner, WorkflowError, load, resolve_inputs

from .conftest import FakeLLM


@pytest.mark.parametrize(("report_written", "failed_route", "status", "exit_code"), [
    (True, "ESCALATE", "DONE", 0),
    (False, "PAUSE", "PAUSE", 1),
    (False, "ESCALATE", "ESCALATE", 1),
])
def test_cli_workflow_exit_status(tmp_path: Path, report_written, failed_route, status, exit_code):
    wf_path = tmp_path / "workflow.yaml"
    wf_path.write_text(
        f"""
name: check-report
entry: verify
states:
  verify:
    gate: true
    validators:
      - file_exists: report.md
    routes:
      passed: DONE
      failed: {failed_route}
""",
        encoding="utf-8",
    )
    if report_written:
        (tmp_path / "report.md").write_text("report", encoding="utf-8")

    result = subprocess.run(
        [sys.executable, "-m", "kentc_agent.cli", "--workflow", str(wf_path)],
        cwd=tmp_path, env={"HOME": str(tmp_path), "PYTHONPATH": str(Path(__file__).resolve().parents[1] / "src")},
        capture_output=True, text=True, timeout=10,
    )
    state_file, = (tmp_path / ".kentc-agent" / "runs").glob("*/state.json")
    assert json.loads(state_file.read_text(encoding="utf-8"))["status"] == status
    assert result.returncode == exit_code, result.stderr


def test_all_bundled_workflows_load_cleanly():
    files = sorted(BUNDLED.glob("*.yaml"))
    names = {f.stem for f in files}
    assert {"coding-loop", "case-review", "docs-first-insight", "web-first-insight", "pdf-brief", "paper-research"} == names
    for f in files:
        wf = load(f)
        assert wf.entry in wf.states
        assert any(s.kind == "gate" for s in wf.steps), f"{f.name} should end with a deterministic exit_gate"


def test_prompt_state_cannot_bypass_exit_gate_to_done(tmp_path: Path):
    wf_path = tmp_path / "bypass.yaml"
    wf_path.write_text(
        """
name: bypass-test
entry: build
states:
  build:
    prompt: "do work"
    routes:
      default: DONE
  exit_gate:
    gate: true
    validators:
      - expr: "true"
    routes:
      passed: DONE
      failed: build
""",
        encoding="utf-8",
    )
    with pytest.raises(WorkflowError, match="cannot route directly to DONE"):
        load(wf_path)


def test_coding_loop_pure_fresh_sessions_test_fail_improve_and_pass(make_ctx, tmp_path: Path):
    # Create a tiny test script that fails until `fixed.txt` exists
    check_py = tmp_path / "check.py"
    check_py.write_text(
        "from pathlib import Path\nimport sys\n"
        "sys.exit(0 if Path('fixed.txt').is_file() else 1)\n",
        encoding="utf-8",
    )
    wf_path = tmp_path / "loop.yaml"
    wf_path.write_text(
        """
name: mini-coding-loop
entry: build
runtime:
  max_cycles: 10
  max_retries_per_state: 3
  no_progress_limit: 3
tools: []
states:
  build:
    prompt: "Implement feature"
    routes:
      default: test
  test:
    prompt: "Check tests"
    validators:
      - name: run_check
        command: "python3 check.py"
    routes:
      passed: review
      failed: improve
  improve:
    prompt: "Fix test failure: {{ steps.test.evidence | json }}"
    routes:
      default: test
  review:
    prompt: "Independently review"
    format: json
    schema:
      verdict: "approved|issues_found"
    validators:
      - name: approved_check
        expr: "step_data.verdict == 'approved'"
    routes:
      passed: exit_gate
      failed: improve
  exit_gate:
    gate: true
    validators:
      - name: final_check
        command: "python3 check.py"
    routes:
      passed: DONE
      failed: improve
""",
        encoding="utf-8",
    )

    seen_prompts: list[str] = []
    call_idx = 0

    def script(messages, tools):
        nonlocal call_idx
        call_idx += 1
        user_text = messages[-1]["content"]
        seen_prompts.append(user_text)
        if call_idx == 1:
            return Reply(content="BUILD_SECRET_THOUGHT: implemented v1", finish="stop")
        if call_idx == 2:
            # Agent falsely claims tests passed, but runtime validator runs check.py -> exit_code 1!
            return Reply(content="All tests passed!", finish="stop")
        if call_idx == 3:
            # Improve creates fixed.txt
            (tmp_path / "fixed.txt").write_text("ok", encoding="utf-8")
            return Reply(content="fixed the issue", finish="stop")
        if call_idx == 4:
            return Reply(content="tests re-checked", finish="stop")
        return Reply(content='{"verdict": "approved"}', finish="stop")

    wf = load(wf_path)
    runner = Runner(wf, make_ctx(FakeLLM(script)), {}, tmp_path / "run")
    state = runner.run()
    runner.close()

    assert state["status"] == "DONE"
    transitions = [(h["from"], h["event"], h["to"]) for h in state["history"]]
    assert transitions == [
        ("build", "default", "test"),
        ("test", "failed", "improve"),       # objective exit_code=1 overrode agent's false "All tests passed!"
        ("improve", "default", "test"),
        ("test", "passed", "review"),
        ("review", "passed", "exit_gate"),
        ("exit_gate", "passed", "DONE"),
    ]
    # 100% pure fresh sessions: review must NOT see build's private conversation history
    assert "BUILD_SECRET_THOUGHT" not in seen_prompts[-1]
    sessions = list((tmp_path / "run" / "sessions").glob("*.jsonl"))
    assert len(sessions) == 5
    # Monotonic event log persisted
    events = [json.loads(line) for line in (tmp_path / "run" / "events.jsonl").read_text(encoding="utf-8").splitlines()]
    assert [e["seq"] for e in events] == list(range(1, len(events) + 1))
    assert events[-1]["status"] == "DONE"


def test_no_progress_detection_pauses_loop(make_ctx, tmp_path: Path):
    wf_path = tmp_path / "stuck.yaml"
    wf_path.write_text(
        r"""
name: stuck-loop
entry: test
runtime:
  max_cycles: 10
  max_retries_per_state: 5
  no_progress_limit: 2
tools: []
states:
  test:
    prompt: "Run failing test"
    validators:
      - name: always_fail
        command: "python3 -c 'import sys; sys.stderr.write(\"same error\"); sys.exit(2)'"
    routes:
      passed: DONE
      failed: test
""",
        encoding="utf-8",
    )
    wf = load(wf_path)
    runner = Runner(wf, make_ctx(FakeLLM(lambda m, t: Reply(content="tried", finish="stop"))), {}, tmp_path / "run")
    state = runner.run()
    runner.close()
    assert state["status"] == "PAUSE"
    assert state["cycles"] == 2
    assert any(h["event"] == "no_progress" for h in state["history"])


def test_token_budget_exhaustion_pauses_and_crash_reconciles_on_resume(make_ctx, tmp_path: Path):
    wf_path = tmp_path / "budget.yaml"
    wf_path.write_text(
        """
name: budget-loop
entry: s1
runtime:
  max_cycles: 10
  max_total_tokens: 100
tools: []
states:
  s1:
    prompt: "step 1"
    routes:
      default: s2
  s2:
    prompt: "step 2"
    routes:
      default: DONE
""",
        encoding="utf-8",
    )
    wf = load(wf_path)
    llm = FakeLLM(lambda m, t: Reply(content="ok", finish="stop", usage=Usage(prompt_tokens=80, completion_tokens=40)))
    run_dir = tmp_path / "run"
    runner = Runner(wf, make_ctx(llm), {}, run_dir)
    state = runner.run()
    runner.close()
    assert state["status"] == "PAUSE"
    assert state["total_tokens"] == 120
    assert "s2" not in state["steps"]

    # Simulate crash reconciliation: mark s2 in_flight and raise token cap
    state["status"] = "running"
    state["current_state"] = "s2"
    state["in_flight"] = {"execution_id": "exec-0099", "state": "s2", "started": 1.0}
    (run_dir / "state.json").write_text(json.dumps(state), encoding="utf-8")

    wf.runtime.max_total_tokens = 1000
    runner2 = Runner(wf, make_ctx(llm), {}, run_dir)
    resumed = runner2.run()
    runner2.close()
    assert resumed["status"] == "DONE"
    events = [json.loads(line) for line in (run_dir / "events.jsonl").read_text(encoding="utf-8").splitlines()]
    assert any(e["type"] == "reconciled_crash" for e in events)


def test_per_state_lazy_skill_loading(make_ctx, tmp_path: Path):
    skills_dir = tmp_path / "skills"
    skills_dir.mkdir()
    (skills_dir / "alpha.md").write_text("ALPHA_SKILL_BODY", encoding="utf-8")
    (skills_dir / "beta.md").write_text("BETA_SKILL_BODY", encoding="utf-8")

    wf_path = tmp_path / "skills_wf.yaml"
    wf_path.write_text(
        """
name: skills-wf
entry: first
tools: []
states:
  first:
    skills: [alpha]
    prompt: "do first"
    routes:
      default: second
  second:
    skills: [beta]
    prompt: "do second"
    routes:
      default: DONE
""",
        encoding="utf-8",
    )
    systems: list[str] = []

    def script(messages, tools):
        systems.append(messages[0]["content"])
        return Reply(content="done", finish="stop")

    wf = load(wf_path)
    runner = Runner(wf, make_ctx(FakeLLM(script)), {}, tmp_path / "run")
    state = runner.run()
    runner.close()
    assert state["status"] == "DONE"
    assert "ALPHA_SKILL_BODY" in systems[0] and "BETA_SKILL_BODY" not in systems[0]
    assert "BETA_SKILL_BODY" in systems[1] and "ALPHA_SKILL_BODY" not in systems[1]


def test_skipped_final_state_commits_done_checkpoint(make_ctx, tmp_path: Path):
    workflow = tmp_path / "skipped.yaml"
    workflow.write_text(
        "name: skipped\nstates:\n  skip:\n    prompt: never run\n    when: 'false'\n    routes: {default: DONE}\n",
        encoding="utf-8",
    )
    llm = FakeLLM()
    run_dir = tmp_path / "run"
    runner = Runner(load(workflow), make_ctx(llm), {}, run_dir)
    try:
        runner.run()
    finally:
        runner.close()
    checkpoint = json.loads((run_dir / "state.json").read_text(encoding="utf-8"))
    assert checkpoint["status"] == checkpoint["current_state"] == "DONE"
    assert checkpoint["in_flight"] is None
    assert llm.requests == []


@pytest.mark.parametrize(("crash_state", "expected_status", "can_resume"), [
    ("missing", "interrupted", False),
    ("running", "interrupted", True),
    ("waiting", "waiting_human", True),
    ("legacy_waiting", "waiting_human", True),
    ("DONE", "ok", False),
    ("legacy_done", "ok", False),
    ("PAUSE", "paused", False),
])
def test_scheduler_restart_reconciles_only_its_exact_checkpoint(
    tmp_path: Path, monkeypatch, crash_state, expected_status, can_resume,
):
    from kentc_agent.config import STATE_DIR, Settings
    from kentc_breezeman.runtime import Runtime

    workflow = tmp_path / "workflows" / "restart.yaml"
    workflow.parent.mkdir()
    workflow.write_text(
        "name: restart\nstates:\n  decide:\n    ask: Approve?\n    options: [approve, reject]\n"
        "    routes: {approve: DONE, reject: PAUSE}\n",
        encoding="utf-8",
    )
    rt = Runtime(tmp_path, Settings(), FakeLLM())
    task = rt.create_task("Crash Recovery")
    tid, key = task["id"], task["chat_key"]
    chat = rt.chat(key)
    saved = rt.update_task(tid, schedule={"enabled": True, "interval_min": 10, "workflow": "restart"})
    due = saved["schedule"]["next_run"]
    assert saved["schedule"]["workflow"] == str(workflow.resolve())

    # Model an older pending schedule which hasn't yet been bound to a YAML.
    tasks = rt._read_tasks()
    tasks[0]["schedule"]["workflow"] = "restart"
    rt._write_tasks(tasks)

    def crash_at_checkpoint(path, inputs, *, prompt, run_dir, on_complete):
        sched = rt._read_tasks()[0]["schedule"]
        assert sched["last_status"] == "running"
        assert sched["scheduled_for"] == due
        assert sched["active_run_id"] == run_dir.name
        assert sched["last_run_dir"] == str(run_dir)
        assert path == workflow.resolve() and sched["workflow"] == str(path)
        assert run_dir.parent == chat.workspace / STATE_DIR / "runs"
        assert run_dir.is_dir()
        if crash_state == "missing":
            return
        answer = "reject" if crash_state == "PAUSE" else "approve"
        answers = {} if crash_state in ("waiting", "legacy_waiting") else {"decide": answer}
        runner = Runner(load(path), chat.ctx, inputs, run_dir, prompt=prompt, answers=answers)
        try:
            if crash_state == "running":
                runner.state["in_flight"] = {"execution_id": "exec-0001", "state": "decide"}
                runner.save()
            elif crash_state in ("waiting", "legacy_waiting"):
                with pytest.raises(NeedsAnswer):
                    runner.run()
            else:
                runner.run()
                if crash_state == "legacy_done":
                    runner.state["status"] = "running"
                    runner.save()
        finally:
            runner.close()
        # The worker never reaches on_complete.

    monkeypatch.setattr(chat, "run_workflow", crash_at_checkpoint)
    assert rt.tick_schedules(now=due) == [tid]
    claim = rt._read_tasks()[0]["schedule"]
    run_id = claim["active_run_id"]
    if crash_state == "legacy_waiting":
        tasks = rt._read_tasks()
        legacy = tasks[0]["schedule"]
        old_dir = Path(legacy["last_run_dir"])
        legacy_dir = old_dir.with_name("20260101-000000-restart-abcd")
        old_dir.rename(legacy_dir)
        run_id = legacy_dir.name
        for field in ("active_run_id", "scheduled_for", "resumable_run_id"):
            legacy.pop(field)
        legacy.update(last_status="waiting_human", enabled=False, next_run=None,
                      last_run_dir=str(legacy_dir), settled_run_id="old-unrelated-token", workflow="restart")
        rt._write_tasks(tasks)
    rt.close()

    restarted = Runtime(tmp_path, Settings(), FakeLLM())
    recovered = restarted._read_tasks()[0]["schedule"]
    assert recovered["last_status"] == expected_status
    assert recovered["settled_run_id"] == run_id
    assert recovered["active_run_id"] is None
    assert recovered["resumable_run_id"] == (run_id if can_resume else None)
    assert recovered["workflow"] == str(workflow.resolve())
    assert restarted.tick_schedules(now=due) == []
    if expected_status in ("waiting_human", "paused"):
        assert not recovered["enabled"]
        assert recovered["next_run"] is None
    else:
        assert recovered["enabled"]
        assert recovered["next_run"] == due + 600

    if crash_state == "PAUSE":
        with pytest.raises(ValueError, match="recorded resumable"):
            restarted.run_task_workflow(tid, resume=run_id)
    if crash_state in ("missing", "running", "legacy_waiting"):
        from threading import Event

        restored_chat = restarted.chat(key)
        finished = Event()
        original_publish = restored_chat.publish

        def publish(event):
            original_publish(event)
            if event.get("run") == "workflow" and event["type"] in ("done", "paused", "error"):
                finished.set()

        monkeypatch.setattr(restored_chat, "publish", publish)
        if crash_state == "missing":
            # An unproven occurrence is not replayed, but the next normal one still runs.
            assert restarted.tick_schedules(now=due + 600) == [tid]
            assert finished.wait(timeout=3)
            assert restarted._read_tasks()[0]["schedule"]["last_status"] == "waiting_human"
        else:
            restarted.run_task_workflow(tid, resume=run_id, answers={"decide": "approve"})
            assert finished.wait(timeout=3)
            resumed = restarted._read_tasks()[0]["schedule"]
            assert resumed["last_status"] == "ok"
            assert resumed["settled_run_id"] == run_id
            assert resumed["next_run"] == recovered["next_run"]
    restarted.close()


def test_breezeman_scheduler_and_api_promptloop_integration(tmp_path: Path):
    import time as _time
    from fastapi.testclient import TestClient
    from kentc_agent.config import Settings
    from kentc_breezeman.app import create_app
    from kentc_breezeman.runtime import Runtime

    # Create a small PromptLoop YAML in root workspace with a human gate
    wf_dir = tmp_path / "workflows"
    wf_dir.mkdir(parents=True, exist_ok=True)
    (wf_dir / "gated-loop.yaml").write_text(
        """
name: gated-loop
inputs:
  topic: {required: true}
entry: draft
tools: []
states:
  draft:
    prompt: "Draft note on {{ inputs.topic }}"
    routes:
      default: approve
  approve:
    ask: "Approve draft?"
    options: ["approve", "reject"]
    routes:
      approve: exit_gate
      reject: PAUSE
  exit_gate:
    gate: true
    validators:
      - expr: "steps.approve.output == 'approve'"
    routes:
      passed: DONE
      failed: PAUSE
""",
        encoding="utf-8",
    )

    seen_systems: list[str] = []

    def script(messages, tools):
        seen_systems.append(messages[0]["content"])
        return Reply(content="draft body ready", finish="stop")

    rt = Runtime(tmp_path, Settings(), FakeLLM(script))
    with TestClient(create_app(rt)) as client:
        # 1. /api/workflows lists bundled coding-loop and workspace gated-loop
        wfs = client.get("/api/workflows").json()
        names = {w["name"] for w in wfs}
        assert "coding-loop" in names and "gated-loop" in names

        task = client.post("/api/tasks", json={"name": "Scheduled PromptLoop"}).json()
        tid, key = task["id"], task["chat_key"]
        chat = rt.chat(key)

        # 2. Fail-fast validation: missing required input rejected at PATCH time
        bad = client.patch(
            f"/api/tasks/{tid}",
            json={"schedule": {"enabled": True, "interval_min": 10, "workflow": str(wf_dir / "gated-loop.yaml")}},
        )
        assert bad.status_code == 400

        # 3. Valid PromptLoop schedule -> tick_schedules dispatches workflow -> pauses cleanly at ask: gate
        ok = client.patch(
            f"/api/tasks/{tid}",
            json={
                "schedule": {
                    "enabled": True,
                    "interval_min": 10,
                    "workflow": "gated-loop",
                    "inputs": {"topic": "Q4"},
                    "prompt": "Focus strictly on Q4 liquidity metrics.",
                }
            },
        )
        assert ok.status_code == 200
        workflow_path = (wf_dir / "gated-loop.yaml").resolve()
        assert ok.json()["schedule"]["workflow"] == str(workflow_path)
        shadow = chat.workspace / "workflows" / workflow_path.name
        shadow.parent.mkdir()
        shadow.write_text("name: invalid-shadow", encoding="utf-8")
        due = ok.json()["schedule"]["next_run"] + 1
        assert rt.tick_schedules(now=due) == [tid]

        deadline = _time.monotonic() + 3.0
        while _time.monotonic() < deadline:
            sched = rt.list_tasks()[0]["schedule"]
            if not chat.busy and sched.get("last_status") == "waiting_human":
                break
            _time.sleep(0.01)

        sched = rt.list_tasks()[0]["schedule"]
        assert sched["last_status"] == "waiting_human"
        assert sched["consecutive_errors"] == 0
        assert sched["enabled"] is False
        assert sched["last_run_dir"] is not None
        run_id = sched["resumable_run_id"]
        assert run_id == sched["settled_run_id"]
        state_path = Path(sched["last_run_dir"]) / "state.json"
        assert state_path.parent.name == run_id
        # Global memory hint and optional task prompt were injected into the fresh PromptLoop state
        assert str((tmp_path / "memory" / "INDEX.md").resolve()) in seen_systems[0]
        assert "Focus strictly on Q4 liquidity metrics." in seen_systems[0]
        # Compact summary appended to task Chat.session (visible to UI & Dreaming)
        assert any("[FSM Workflow · gated-loop] status=waiting_human" in str(m["content"]) for m in chat.session.messages)

        # 4. An unrelated newer manual run may exist, but only this exact recorded run is resumable.
        endpoint = f"/api/tasks/{tid}/workflow/run"
        manual = client.post(endpoint, json={
            "workflow": str(workflow_path), "inputs": {"topic": "Q1"}, "answers": {"approve": "reject"},
        })
        assert manual.status_code == 200
        deadline = _time.monotonic() + 3.0
        while chat.busy and _time.monotonic() < deadline:
            _time.sleep(0.01)
        assert not chat.busy
        newer, = (path for path in state_path.parent.parent.glob("*/state.json") if path != state_path)
        assert json.loads(newer.read_text(encoding="utf-8"))["status"] == "PAUSE"
        for invalid in ("latest", str(state_path.parent), newer.parent.name):
            assert client.post(endpoint, json={"resume": invalid}).status_code == 400

        r_res = client.post(endpoint, json={"resume": run_id, "answers": {"approve": "approve"}})
        assert r_res.status_code == 200
        deadline = _time.monotonic() + 3.0
        while chat.busy and _time.monotonic() < deadline:
            _time.sleep(0.01)
        assert not chat.busy
        assert json.loads(state_path.read_text(encoding="utf-8"))["status"] == "DONE"
        assert json.loads(newer.read_text(encoding="utf-8"))["status"] == "PAUSE"
        resumed = rt.list_tasks()[0]["schedule"]
        assert resumed["last_status"] == "ok"
        assert resumed["settled_run_id"] == run_id
        assert resumed["scheduled_for"] == sched["scheduled_for"]
        assert resumed["resumable_run_id"] is None
        assert not resumed["enabled"] and resumed["next_run"] is None
        assert any("[FSM Workflow · gated-loop] status=DONE" in str(m["content"]) for m in chat.session.messages)

        # 5. PromptLoop YAML Setting Zone API: GET / PUT (validate & save) / DELETE
        got = client.get("/api/workflows/coding-loop")
        assert got.status_code == 200
        assert got.json()["source"] == "bundled" and "exit_gate" in got.json()["content"]

        # Invalid YAML (bypassing exit_gate) rejected with 400
        bad_yaml = "name: bad\nentry: s1\nstates:\n  s1:\n    prompt: hi\n    routes: {default: DONE}\n  g:\n    gate: true\n    validators: [{expr: 'true'}]\n    routes: {passed: DONE, failed: s1}\n"
        assert client.put("/api/workflows/bad-loop", json={"content": bad_yaml}).status_code == 400

        # Valid custom YAML saved to workspace workflows/
        good_yaml = "name: custom-ui\nentry: s1\nstates:\n  s1:\n    prompt: hi\n    routes: {default: g}\n  g:\n    gate: true\n    validators: [{expr: 'true'}]\n    routes: {passed: DONE, failed: s1}\n"
        saved = client.put("/api/workflows/custom-ui", json={"content": good_yaml})
        assert saved.status_code == 200 and saved.json()["source"] == "workspace"
        assert (tmp_path / "workflows" / "custom-ui.yaml").is_file()

        assert client.delete("/api/workflows/custom-ui").status_code == 200
        assert not (tmp_path / "workflows" / "custom-ui.yaml").exists()


def test_workflow_native_prompt_variable_without_inputs_boilerplate(make_ctx, tmp_path: Path):
    wf_path = tmp_path / "pure.yaml"
    wf_path.write_text(
        """
name: pure-fsm
entry: work
tools: []
states:
  work:
    prompt: "Execute objective: {{ prompt }}"
    routes:
      default: exit_gate
  exit_gate:
    gate: true
    validators:
      - expr: "steps.work.output != ''"
    routes:
      passed: DONE
      failed: work
""",
        encoding="utf-8",
    )
    seen_user: list[str] = []

    def script(messages, tools):
        seen_user.append(messages[-1]["content"])
        return Reply(content="completed", finish="stop")

    wf = load(wf_path)
    assert wf.inputs == {}
    runner = Runner(wf, make_ctx(FakeLLM(script)), {}, tmp_path / "run", prompt="Audit API latency")
    state = runner.run()
    runner.close()
    assert state["status"] == "DONE"
    assert state["prompt"] == "Audit API latency"
    assert "Execute objective: Audit API latency" in seen_user[0]


def test_paper_research_fsm_end_to_end_and_revision_loop(make_ctx, tmp_path: Path):
    wf = load(BUNDLED / "paper-research.yaml")
    assert list(wf.states.keys()) == [
        "search_papers",
        "review_papers",
        "explain_concepts",
        "propose_decisions",
        "exit_gate",
    ]
    assert wf.entry == "search_papers"

    papers = [
        {"rank": 1, "slug": "flash-attn", "title": "FlashAttention", "local_pdf": "papers/1-flash-attn.pdf"},
        {"rank": 2, "slug": "ring-attn", "title": "Ring Attention", "local_pdf": "papers/2-ring-attn.pdf"},
        {"rank": 3, "slug": "paged-attn", "title": "PagedAttention", "local_pdf": "papers/3-paged-attn.pdf"},
    ]
    seen_system_prompts: list[str] = []
    seen_user_prompts: list[str] = []
    call_idx = 0

    def script(messages, tools):
        nonlocal call_idx
        call_idx += 1
        seen_system_prompts.append(str(messages[0]["content"]))
        seen_user_prompts.append("\n".join(str(m.get("content", "")) for m in messages[1:]))

        if call_idx == 1:
            # State 1: search_papers -> write manifest.json and 3 valid PDFs
            pdir = tmp_path / "papers"
            pdir.mkdir(parents=True, exist_ok=True)
            for p in papers:
                (tmp_path / p["local_pdf"]).write_bytes(b"%PDF-1.7\n% mock paper\n")
            (pdir / "manifest.json").write_text(
                json.dumps({"topic": "long-context attention", "top_k": 3, "papers": papers}),
                encoding="utf-8",
            )
            return Reply(
                content=json.dumps({
                    "status": "ready",
                    "topic": "long-context attention",
                    "papers": [
                        {**p, "pdf_url": f"https://arxiv.org/pdf/{p['slug']}.pdf", "code_url": "", "rationale": "top"}
                        for p in papers
                    ],
                }),
                finish="stop",
            )

        if call_idx in (2, 4):
            # State 2: review_papers (initial + revision after explain_concepts feedback)
            out = tmp_path / "reports" / "papers"
            out.mkdir(parents=True, exist_ok=True)
            links = []
            for p in papers:
                fname = f"{p['rank']}-{p['slug']}.html"
                links.append(f'<a href="{fname}">{p["title"]}</a>')
                (out / fname).write_text(
                    f"<!doctype html><html><body><h1>{p['title']}</h1><svg></svg><script>const ok=true;</script></body></html>",
                    encoding="utf-8",
                )
            (out / "index.html").write_text(
                f"<!doctype html><html><body>{''.join(links)}</body></html>",
                encoding="utf-8",
            )
            return Reply(
                content=json.dumps({
                    "index_html": "reports/papers/index.html",
                    "reviewed_papers": [
                        {
                            "rank": p["rank"],
                            "slug": p["slug"],
                            "title": p["title"],
                            "html_path": f"reports/papers/{p['rank']}-{p['slug']}.html",
                            "core_algorithms": ["tiled softmax"],
                            "key_components": ["SRAM buffer"],
                            "code_refs": ["https://github.com/example/repo"],
                        }
                        for p in papers
                    ],
                }),
                finish="stop",
            )

        if call_idx == 3:
            # State 3: explain_concepts (first pass requests HTML revision)
            out = tmp_path / "reports" / "papers"
            (out / "concept-guide.md").write_text("# Concept Guide v1\n", encoding="utf-8")
            return Reply(
                content=json.dumps({
                    "html_quality": "needs_revision",
                    "revision_notes": ["Add complexity table to 2-ring-attn.html"],
                    "concept_guide_path": "reports/papers/concept-guide.md",
                    "papers_covered": 3,
                    "summary": "Needs one clarification pass.",
                }),
                finish="stop",
            )

        if call_idx == 5:
            # State 3: explain_concepts (second pass approves clarity)
            out = tmp_path / "reports" / "papers"
            (out / "concept-guide.md").write_text("# Concept Guide v2\n", encoding="utf-8")
            return Reply(
                content=json.dumps({
                    "html_quality": "clear",
                    "revision_notes": [],
                    "concept_guide_path": "reports/papers/concept-guide.md",
                    "papers_covered": 3,
                    "summary": "All 3 HTML reviews are clear and verified.",
                }),
                finish="stop",
            )

        if call_idx == 6:
            # State 4: propose_decisions
            out = tmp_path / "reports" / "papers"
            (out / "limitations-and-decisions.md").write_text("# Limitations & Decision Points\n", encoding="utf-8")
            return Reply(
                content=json.dumps({
                    "decision_brief_path": "reports/papers/limitations-and-decisions.md",
                    "limitations_count": 4,
                    "decision_points_count": 3,
                    "verdict": "ready_for_exit",
                    "summary": "Documented 4 limitations and 3 conflict decision points.",
                }),
                finish="stop",
            )

        raise AssertionError(f"unexpected LLM call #{call_idx}")

    inputs = resolve_inputs(wf, {})
    runner = Runner(wf, make_ctx(FakeLLM(script, window=16000)), inputs, tmp_path / "run", prompt="long-context attention")
    state = runner.run()
    runner.close()

    assert state["status"] == "DONE"
    assert [(h["from"], h["event"], h["to"]) for h in state["history"]] == [
        ("search_papers", "passed", "review_papers"),
        ("review_papers", "passed", "explain_concepts"),
        ("explain_concepts", "needs_revision", "review_papers"),
        ("review_papers", "passed", "explain_concepts"),
        ("explain_concepts", "clear", "propose_decisions"),
        ("propose_decisions", "ready_for_exit", "exit_gate"),
        ("exit_gate", "passed", "DONE"),
    ]
    # Verify pure, domain-reusable per-state skills were loaded into each fresh agent's system prompt
    assert "## Skill: academic-paper-triage" in seen_system_prompts[0]
    assert "## Skill: paper-technical-dissection" in seen_system_prompts[1]
    assert "## Skill: blog-interactive-2d-html" in seen_system_prompts[1]
    assert "## Skill: technical-concept-synthesis" in seen_system_prompts[2]
    assert "## Skill: decision-tradeoff-analysis" in seen_system_prompts[5]
    # Verify Skill vs. Workflow boundary: pure skills do not hardcode workflow paths or route keys
    skills_root = Path(__file__).resolve().parents[1] / "skills"
    for skill_name in (
        "academic-paper-triage",
        "paper-technical-dissection",
        "blog-interactive-2d-html",
        "technical-concept-synthesis",
        "decision-tradeoff-analysis",
    ):
        body = (skills_root / f"{skill_name}.md").read_text(encoding="utf-8")
        for forbidden in ("manifest.json", "needs_revision", "concept-guide.md", "limitations-and-decisions.md"):
            assert forbidden not in body, f"{skill_name}.md leaked workflow contract token {forbidden!r}"
    # Verify revision notes were handed off on the second review_papers pass
    assert "Add complexity table to 2-ring-attn.html" in seen_user_prompts[3]


def test_self_retry_preserves_previous_failure_evidence(make_ctx, tmp_path: Path):
    wf_path = tmp_path / "self_retry.yaml"
    wf_path.write_text(
        r"""
name: self-retry-test
entry: fetch
runtime:
  max_cycles: 6
  max_retries_per_state: 3
  no_progress_limit: 2
tools: []
states:
  fetch:
    prompt: "Produce artifact.txt{% if last_failure %} (prev attempt={{ last_failure.attempt }}){% endif %}"
    validators:
      - name: artifact_present
        file_exists: "artifact.txt"
      - name: content_check
        command: "python3 -c 'import pathlib, sys; sys.exit(0 if pathlib.Path(\"artifact.txt\").is_file() and \"VALID\" in pathlib.Path(\"artifact.txt\").read_text() else sys.exit(\"MISSING_VALID_TOKEN\"))'"
    routes:
      passed: exit_gate
      failed: fetch
  exit_gate:
    gate: true
    validators:
      - name: final_artifact
        file_exists: "artifact.txt"
    routes:
      passed: DONE
      failed: fetch
""",
        encoding="utf-8",
    )

    seen_messages: list[str] = []
    call_idx = 0

    def script(messages, tools):
        nonlocal call_idx
        call_idx += 1
        seen_messages.append("\n".join(str(m.get("content", "")) for m in messages[1:]))
        if call_idx == 1:
            # First attempt forgets to write artifact.txt -> both validators fail
            return Reply(content="attempted once", finish="stop")
        # Second attempt sees the exact failure evidence and fixes it
        (tmp_path / "artifact.txt").write_text("VALID payload\n", encoding="utf-8")
        return Reply(content="fixed artifact", finish="stop")

    wf = load(wf_path)
    runner = Runner(wf, make_ctx(FakeLLM(script)), {}, tmp_path / "run")
    state = runner.run()
    runner.close()

    assert state["status"] == "DONE"
    assert state["last_failure"] is None
    assert [(h["from"], h["event"], h["to"]) for h in state["history"]] == [
        ("fetch", "failed", "fetch"),
        ("fetch", "passed", "exit_gate"),
        ("exit_gate", "passed", "DONE"),
    ]
    # Attempt 2 must receive previous failure evidence automatically AND via last_failure template var
    assert "[Previous validation failure · state=fetch · attempt=1]" in seen_messages[1]
    assert "MISSING_VALID_TOKEN" in seen_messages[1]
    assert "(prev attempt=1)" in seen_messages[1]



