"""HTTP + WebSocket API of kentc-breezeman.

REST: /api/health, /api/tree, /api/file, /api/upload, /api/skills, /api/chats, /api/chats/{key}/transcript|context,
PUT /api/chats/{key}/skill {"name": <skill> | null} (one skill per chat)
WebSocket /ws/{key}: client → {"type": "chat", "text", "attachments"} | {"type": "stop"} | {"type": "compact", "focus"};
server → "hello" (snapshot) then the chat's live events (runtime.py).
"""

from __future__ import annotations

import asyncio
import json
import logging
import secrets
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile, WebSocket, WebSocketDisconnect
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import HTMLResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from starlette._utils import get_route_path

from kentc_agent.adapters.llm import LLMError
from kentc_agent.skills import SkillError

from . import focus_store
from . import graphs as graph_store
from . import workspace as wsfiles
from .runtime import Chat, ChatBusy, Runtime

ROOT = Path(__file__).resolve().parents[2]
WEB = ROOT / "web" / "breezeman"
logger = logging.getLogger(__name__)


def create_app(runtime: Runtime, token: str = "") -> FastAPI:
    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        runtime.loop = asyncio.get_running_loop()

        async def task_scheduler_loop() -> None:
            while True:
                await asyncio.sleep(5)
                try:
                    await run_in_threadpool(runtime.tick_schedules)
                except Exception:  # noqa: BLE001 - keep scheduler alive across transient errors
                    logger.exception("task scheduler tick failed")

        async def dream_scheduler_loop() -> None:
            while True:
                await asyncio.sleep(5)
                try:
                    await run_in_threadpool(runtime.tick_dream)
                except Exception:  # noqa: BLE001 - keep dreaming loop alive across transient errors
                    logger.exception("dream scheduler tick failed")

        task_sched = asyncio.create_task(task_scheduler_loop())
        dream_sched = asyncio.create_task(dream_scheduler_loop())
        try:
            yield
        finally:
            task_sched.cancel()
            dream_sched.cancel()
            runtime.close()

    app = FastAPI(title="kentc-breezeman", docs_url="/api/docs", lifespan=lifespan)
    app.mount("/assets", StaticFiles(directory=WEB / "assets"), name="assets")
    ws_root = runtime.workspace

    def authorized(supplied: str) -> bool:
        return not token or secrets.compare_digest(supplied, token)

    @app.middleware("http")
    async def guard(request: Request, call_next):
        path = get_route_path(request.scope)
        is_api = path.startswith("/api")
        if is_api:
            supplied = request.headers.get("x-api-token") or ""
            header = request.headers.get("authorization", "")
            if header.lower().startswith("bearer "):
                supplied = supplied or header[7:].strip()
            if not authorized(supplied):
                return JSONResponse({"detail": "unauthorized"}, status_code=401)
        response = await call_next(request)
        if not is_api:
            response.headers["Cache-Control"] = "no-cache"
        return response

    def bad_request(fn, *args):
        try:
            return fn(*args)
        except ValueError as e:
            raise HTTPException(400, str(e)) from None
        except OSError as e:
            raise HTTPException(500, str(e)) from None

    def chat_of(key: str) -> Chat:
        try:
            return runtime.chat(key)
        except KeyError:
            raise HTTPException(404, f"no chat {key}") from None
        except ValueError as e:                      # a journal that cannot be replayed
            raise HTTPException(409, str(e)) from None

    @app.get("/", response_class=HTMLResponse)
    def index() -> HTMLResponse:
        return HTMLResponse((WEB / "index.html").read_text(encoding="utf-8"))

    @app.get("/focus", response_class=HTMLResponse)
    def focus_page() -> HTMLResponse:
        return HTMLResponse((WEB / "focus.html").read_text(encoding="utf-8"))

    @app.get("/api/focus")
    def get_focus() -> dict[str, Any]:
        return bad_request(focus_store.load_focus, ws_root)

    @app.put("/api/focus")
    async def put_focus(request: Request) -> dict[str, Any]:
        body = await request.json()
        return bad_request(focus_store.save_focus, ws_root, body)

    @app.post("/api/focus/command")
    async def focus_command(request: Request) -> dict[str, Any]:
        body = await request.json()
        text = str(body.get("text") or "").strip()
        if not text:
            raise HTTPException(400, "missing command text")
        return await run_in_threadpool(focus_store.run_focus_command, ws_root, text, runtime.llm)

    @app.get("/api/health")
    def health(chat: str = "", profile: str = "") -> dict[str, Any]:
        pid = profile.strip()
        if not pid and chat.strip():
            try:
                pid = chat_of(chat.strip()).profile_id
            except HTTPException:
                pid = runtime.models.chat_profile_id(chat.strip())
        try:
            model = runtime.models.health(pid or None)
        except KeyError as e:
            raise HTTPException(404, str(e)) from None
        return {"model": model, "workspace": str(ws_root), "name": ws_root.name}

    @app.get("/api/models")
    def models_list() -> dict[str, Any]:
        return {"default": runtime.models.default_profile_id, "profiles": runtime.models.list_profiles()}

    @app.post("/api/models/reload")
    def models_reload() -> dict[str, Any]:
        profiles = bad_request(runtime.models.reload)
        return {"default": runtime.models.default_profile_id, "profiles": profiles}

    @app.put("/api/models/default")
    def models_set_default(body: dict[str, Any]) -> dict[str, Any]:
        profile = body.get("profile")
        if not isinstance(profile, str) or not profile.strip():
            raise HTTPException(400, "profile must be a non-empty string")
        try:
            return runtime.set_default_model(profile.strip())
        except KeyError as e:
            raise HTTPException(404, str(e)) from None
        except (LLMError, ValueError) as e:
            raise HTTPException(400, str(e)) from None

    @app.put("/api/chats/{key}/model")
    def set_chat_model(key: str, body: dict[str, Any]) -> dict[str, Any]:
        chat = chat_of(key)
        profile = body.get("profile")
        if not isinstance(profile, str) or not profile.strip():
            raise HTTPException(400, "profile must be a non-empty string")
        try:
            return chat.set_model(profile.strip())
        except ChatBusy as e:
            raise HTTPException(409, str(e)) from None
        except KeyError as e:
            raise HTTPException(404, str(e)) from None
        except (LLMError, ValueError) as e:
            raise HTTPException(400, str(e)) from None

    def workspace_of(task: str = "") -> Path:
        if not task:
            return ws_root
        try:
            return runtime.task_workspace(task)
        except KeyError:
            raise HTTPException(404, f"no task {task}") from None
        except ValueError as e:
            raise HTTPException(400, str(e)) from None

    @app.get("/api/tree")
    def tree(path: str = "", task: str = "", dirs_only: bool = False) -> list[dict[str, Any]]:
        return bad_request(lambda: wsfiles.list_dir(workspace_of(task), path, dirs_only=dirs_only))

    @app.get("/api/file")
    def file(path: str, task: str = "") -> dict[str, Any]:
        return bad_request(wsfiles.preview, workspace_of(task), path)

    @app.get("/api/file/raw")
    def file_raw(path: str, task: str = "") -> Response:
        resolved = bad_request(wsfiles.inside, workspace_of(task), path)
        if not resolved.is_file():
            raise HTTPException(400, f"not a file: {path}")
        media = "text/html; charset=utf-8" if resolved.suffix.lower() in {".html", ".htm"} else "text/plain; charset=utf-8"
        return Response(
            content=resolved.read_bytes(),
            media_type=media,
            headers={"Content-Security-Policy": "sandbox allow-scripts"},
        )

    @app.post("/api/upload")
    async def upload(folder: str = Form(""), task: str = Form(""), files: list[UploadFile] = File(...)) -> dict[str, Any]:
        root = workspace_of(task)
        saved = []
        for f in files:
            data = await f.read(wsfiles.MAX_UPLOAD_BYTES + 1)
            saved.append(await run_in_threadpool(bad_request, wsfiles.save_upload, root, folder,
                                                  f.filename or "", data))
        return {"saved": saved}

    @app.get("/api/tasks")
    def tasks() -> list[dict[str, Any]]:
        return runtime.list_tasks()

    @app.post("/api/tasks")
    def create_task(body: dict[str, Any]) -> dict[str, Any]:
        name = body.get("name")
        folder = body.get("folder") or ""
        if not isinstance(name, str) or not isinstance(folder, str):
            raise HTTPException(400, "name and folder must be strings")
        return bad_request(runtime.create_task, name, folder)

    @app.patch("/api/tasks/{task_id}")
    def update_task(task_id: str, body: dict[str, Any]) -> dict[str, Any]:
        name = body.get("name")
        status = body.get("status")
        schedule = body["schedule"] if "schedule" in body else ...
        requirements = body["requirements"] if "requirements" in body else ...
        if name is not None and not isinstance(name, str):
            raise HTTPException(400, "name must be a string")
        if status is not None and not isinstance(status, str):
            raise HTTPException(400, "status must be a string")
        try:
            return runtime.update_task(task_id, name=name, status=status, schedule=schedule, requirements=requirements)
        except KeyError:
            raise HTTPException(404, f"no task {task_id}") from None
        except ValueError as e:
            raise HTTPException(400, str(e)) from None

    @app.delete("/api/tasks/{task_id}")
    def delete_task(task_id: str) -> dict[str, bool]:
        try:
            runtime.delete_task(task_id)
        except KeyError:
            raise HTTPException(404, f"no task {task_id}") from None
        return {"ok": True}

    @app.get("/api/graphs")
    def list_graphs() -> list[dict[str, Any]]:
        return graph_store.list_graphs(ws_root)

    @app.get("/api/graphs/{name}")
    def get_graph(name: str) -> dict[str, Any]:
        try:
            return graph_store.get_graph(ws_root, name)
        except KeyError as e:
            raise HTTPException(404, str(e)) from None
        except ValueError as e:
            raise HTTPException(400, str(e)) from None

    @app.put("/api/graphs/{name}")
    def save_graph(name: str, body: dict[str, Any]) -> dict[str, Any]:
        content = body.get("content")
        prompts = body.get("prompts")
        if not isinstance(content, str):
            raise HTTPException(400, "content must be a YAML string")
        if prompts is not None and not isinstance(prompts, dict):
            raise HTTPException(400, "prompts must be an object of filename -> text")
        try:
            saved = graph_store.save_graph(ws_root, name, content, prompts=prompts)
            if body.get("auto_reconcile", True):
                saved["reconciled"] = graph_store.sync_graph_to_tasks(runtime, saved["name"])
            return saved
        except ValueError as e:
            raise HTTPException(400, str(e)) from None

    @app.get("/api/graphs/{name}/status")
    def graph_status(name: str) -> dict[str, Any]:
        try:
            return graph_store.get_graph_live_status(runtime, name)
        except KeyError as e:
            raise HTTPException(404, str(e)) from None
        except ValueError as e:
            raise HTTPException(400, str(e)) from None

    @app.post("/api/graphs/{name}/nodes/{node_id}/run")
    def run_graph_node(name: str, node_id: str) -> dict[str, Any]:
        try:
            graph_store.sync_graph_to_tasks(runtime, name)
            return runtime.trigger_graph_node_now(name, node_id)
        except KeyError as e:
            raise HTTPException(404, str(e)) from None
        except ValueError as e:
            raise HTTPException(400, str(e)) from None

    @app.post("/api/graphs/{name}/nodes/{node_id}/toggle")
    def toggle_graph_node(name: str, node_id: str, body: dict[str, Any]) -> dict[str, Any]:
        enabled = body.get("enabled")
        if not isinstance(enabled, bool):
            raise HTTPException(400, "enabled must be a boolean")
        try:
            return graph_store.toggle_graph_node(runtime, name, node_id, enabled)
        except KeyError as e:
            raise HTTPException(404, str(e)) from None
        except ValueError as e:
            raise HTTPException(400, str(e)) from None

    @app.delete("/api/graphs/{name}")
    def delete_graph(name: str) -> dict[str, bool]:
        try:
            graph_store.delete_graph(ws_root, name)
        except KeyError as e:
            raise HTTPException(404, str(e)) from None
        except ValueError as e:
            raise HTTPException(400, str(e)) from None
        return {"ok": True}

    @app.post("/api/graphs/{name}/sync")
    def sync_graph(name: str) -> dict[str, Any]:
        try:
            return graph_store.sync_graph_to_tasks(runtime, name)
        except KeyError as e:
            raise HTTPException(404, str(e)) from None
        except ValueError as e:
            raise HTTPException(400, str(e)) from None

    @app.get("/api/dream")
    def dream_status() -> dict[str, Any]:
        return runtime.dream_status()

    @app.get("/api/dream/nodes")
    def dream_nodes(q: str = "", track: str = "", archived: bool = False) -> list[dict[str, Any]]:
        return runtime.dream_nodes(q=q, track=track, include_archived=archived)

    @app.patch("/api/dream")
    def update_dream(body: dict[str, Any]) -> dict[str, Any]:
        enabled = body.get("enabled")
        interval_min = body.get("interval_min")
        if enabled is not None and not isinstance(enabled, bool):
            raise HTTPException(400, "enabled must be a boolean")
        if interval_min is not None:
            if not isinstance(interval_min, (int, float)) or isinstance(interval_min, bool):
                raise HTTPException(400, "interval_min must be a number")
            interval_min = float(interval_min)
        return bad_request(lambda: runtime.update_dream_schedule(enabled=enabled, interval_min=interval_min))

    @app.post("/api/dream/run")
    async def trigger_dream() -> dict[str, Any]:
        try:
            return await run_in_threadpool(runtime.run_dream_now)
        except ChatBusy as e:
            raise HTTPException(409, str(e)) from None

    @app.get("/api/chats")
    def chats() -> list[dict[str, Any]]:
        return runtime.list_chats()

    @app.post("/api/chats")
    def new_chat() -> dict[str, Any]:
        return {"key": runtime.new_chat().key}

    @app.get("/api/chats/{key}/transcript")
    def transcript(key: str) -> list[dict[str, Any]]:
        return chat_of(key).transcript()

    @app.get("/api/chats/{key}/context")
    def context(key: str) -> dict[str, Any]:
        return chat_of(key).context()

    @app.post("/api/chats/{key}/context/clear")
    def clear_context(key: str, body: dict[str, Any] | None = None) -> dict[str, Any]:
        scope = str((body or {}).get("scope") or "all").strip().lower()
        chat = chat_of(key)
        try:
            return chat.clear_context(scope)
        except ChatBusy as e:
            raise HTTPException(409, str(e)) from None
        except ValueError as e:
            raise HTTPException(400, str(e)) from None

    @app.get("/api/skills")
    def skills() -> list[dict[str, str]]:
        return runtime.list_skills()

    @app.get("/api/skills/{name}")
    def read_skill(name: str) -> dict[str, Any]:
        try:
            return runtime.read_skill(name)
        except SkillError as e:
            raise HTTPException(404, str(e)) from None
        except OSError as e:
            raise HTTPException(500, str(e)) from None

    @app.put("/api/chats/{key}/skill")
    def set_skill(key: str, body: dict[str, Any]) -> dict[str, Any]:
        chat = chat_of(key)
        if "names" in body:
            names = body.get("names")
            if not isinstance(names, list) or any(not isinstance(n, str) for n in names):
                raise HTTPException(400, "names must be a list of skill names")
        else:
            name = body.get("name")
            if name is not None and not isinstance(name, str):
                raise HTTPException(400, "name must be a skill name or null")
            names = [name] if name else []
        try:
            selected = chat.set_skills(names)
        except ChatBusy as e:
            raise HTTPException(409, str(e)) from None
        except SkillError as e:
            raise HTTPException(400, str(e)) from None
        return {"skills": selected, "skill": chat.skill}

    @app.get("/api/chats/{key}/requirements")
    def get_requirements(key: str) -> dict[str, Any]:
        return {"requirements": list(chat_of(key).session.requirements)}

    @app.post("/api/chats/{key}/requirements")
    def toggle_requirement(key: str, body: dict[str, Any]) -> dict[str, Any]:
        chat = chat_of(key)
        text = body.get("text")
        active = body.get("active", True)
        if not isinstance(text, str) or not isinstance(active, bool):
            raise HTTPException(400, "text must be a string and active must be a boolean")
        try:
            reqs = chat.set_requirement(text, active=active)
        except ChatBusy as e:
            raise HTTPException(409, str(e)) from None
        except ValueError as e:
            raise HTTPException(400, str(e)) from None
        return {"requirements": reqs}

    @app.put("/api/chats/{key}/requirements")
    def put_requirements(key: str, body: dict[str, Any]) -> dict[str, Any]:
        chat = chat_of(key)
        items = body.get("requirements")
        try:
            reqs = chat.sync_requirements(items)
        except ChatBusy as e:
            raise HTTPException(409, str(e)) from None
        except ValueError as e:
            raise HTTPException(400, str(e)) from None
        return {"requirements": reqs}

    @app.websocket("/ws/{key}")
    async def socket(ws: WebSocket, key: str) -> None:
        if not authorized(ws.query_params.get("token", "")):
            await ws.close(code=4401)
            return
        await ws.accept()
        try:
            chat = await run_in_threadpool(runtime.chat, key)
        except (KeyError, ValueError) as e:
            await ws.send_json({"type": "error", "message": f"cannot open chat {key}: {e}", "fatal": True})
            await ws.close(code=4404)
            return
        queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        await ws.send_json({"type": "hello", **chat.subscribe(queue)})

        async def forward() -> None:
            while True:
                event = await queue.get()
                await ws.send_text(json.dumps(event, ensure_ascii=False, default=str))

        sender = asyncio.create_task(forward())
        try:
            while True:
                msg = await ws.receive_json()
                kind = msg.get("type") if isinstance(msg, dict) else None
                try:
                    if kind == "chat":
                        attachments = msg.get("attachments") or []
                        if not isinstance(attachments, list) or not all(isinstance(a, str) for a in attachments):
                            raise ValueError("attachments must be workspace paths")
                        await run_in_threadpool(chat.send, str(msg.get("text", "")), attachments)
                    elif kind == "stop":
                        chat.stop()
                    elif kind == "compact":
                        chat.compact(str(msg.get("focus") or "").strip() or None)
                    else:
                        raise ValueError(f"unknown message type {kind!r}")
                except (ChatBusy, ValueError) as e:
                    await ws.send_json({"type": "error", "message": str(e)})
        except (WebSocketDisconnect, json.JSONDecodeError):
            pass
        finally:
            chat.unsubscribe(queue)
            sender.cancel()

    return app
