"""FastAPI REST + WebSocket application for BreezeTeam."""

from __future__ import annotations

import asyncio
import secrets
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from .runtime import MemberBusy, TeamRuntime

ROOT = Path(__file__).resolve().parents[2]
WEB = ROOT / "web" / "breezeteam"


def create_app(runtime: TeamRuntime, *, token: str = "") -> FastAPI:
    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        runtime.attach_loop(asyncio.get_running_loop())
        yield
        runtime.stop_all()

    app = FastAPI(title="kentc-breezeteam", docs_url="/api/docs", lifespan=lifespan)

    def authorized(candidate: str) -> bool:
        return not token or secrets.compare_digest(candidate or "", token)

    @app.middleware("http")
    async def auth_middleware(request: Request, call_next):
        if request.url.path.startswith("/api/"):
            supplied = request.headers.get("x-api-token", "") or request.query_params.get("token", "")
            if not authorized(supplied):
                return JSONResponse({"detail": "unauthorized"}, status_code=401)
        response = await call_next(request)
        if request.url.path == "/" or request.url.path.startswith("/assets/"):
            response.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
        return response

    # ------------------------------------------------------------------ UI static
    @app.get("/")
    def index() -> FileResponse:
        return FileResponse(WEB / "index.html")

    if (WEB / "assets").is_dir():
        app.mount("/assets", StaticFiles(directory=str(WEB / "assets")), name="breezeteam-assets")

    # ------------------------------------------------------------------ state & providers
    @app.get("/api/state")
    def get_state() -> dict[str, Any]:
        return runtime.snapshot()

    @app.get("/api/providers")
    def get_providers() -> list[dict[str, Any]]:
        return runtime.providers()

    # ------------------------------------------------------------------ rooms, folder tree, file preview & context
    @app.get("/api/rooms")
    def list_rooms() -> dict[str, Any]:
        return {"rooms": runtime.store.list_rooms(), "active_room": runtime.store.active_room()}

    @app.post("/api/rooms")
    def create_room(body: dict[str, Any]) -> dict[str, Any]:
        try:
            room = runtime.create_room(
                name=str(body.get("name") or ""),
                folder=str(body.get("folder") or ""),
            )
            return {
                "room": room,
                "rooms": runtime.store.list_rooms(),
                "active_room": runtime.store.active_room(),
                "messages": [m.to_dict() for m in runtime.store.list_messages(room_id=room["id"])],
            }
        except ValueError as e:
            raise HTTPException(400, str(e)) from None

    @app.post("/api/rooms/{room_id}/select")
    def select_room(room_id: str) -> dict[str, Any]:
        try:
            room = runtime.select_room(room_id)
            return {
                "room": room,
                "rooms": runtime.store.list_rooms(),
                "active_room": room,
                "messages": [m.to_dict() for m in runtime.store.list_messages(room_id=room["id"])],
            }
        except KeyError as e:
            raise HTTPException(404, str(e)) from None

    @app.delete("/api/rooms/{room_id}")
    def delete_room(room_id: str) -> dict[str, Any]:
        try:
            runtime.delete_room(room_id)
            active = runtime.store.active_room()
            return {
                "ok": True,
                "rooms": runtime.store.list_rooms(),
                "active_room": active,
                "messages": [m.to_dict() for m in runtime.store.list_messages(room_id=active["id"])],
            }
        except KeyError as e:
            raise HTTPException(404, str(e)) from None
        except ValueError as e:
            raise HTTPException(400, str(e)) from None

    @app.get("/api/tree")
    def get_tree(scope: str = "room", room: str = "", path: str = "") -> dict[str, Any]:
        try:
            return runtime.list_tree(scope=scope, room_id=room, rel=path)
        except (ValueError, KeyError) as e:
            raise HTTPException(400, str(e)) from None

    @app.get("/api/file")
    def get_file(path: str, scope: str = "root", room: str = "") -> dict[str, Any]:
        try:
            return runtime.read_file(path, scope=scope, room_id=room)
        except FileNotFoundError as e:
            raise HTTPException(404, str(e)) from None
        except (ValueError, KeyError) as e:
            raise HTTPException(400, str(e)) from None

    @app.get("/api/context")
    def get_context(room: str = "") -> dict[str, Any]:
        try:
            return runtime.context_snapshot(room_id=room)
        except KeyError as e:
            raise HTTPException(404, str(e)) from None

    @app.get("/api/team-config")
    def get_team_config(room: str = "") -> dict[str, Any]:
        try:
            return runtime.team_config_snapshot(room_id=room)
        except KeyError as e:
            raise HTTPException(404, str(e)) from None

    @app.put("/api/team-config/{member_id}")
    def put_member_team_config(member_id: str, body: dict[str, Any]) -> dict[str, Any]:
        try:
            return runtime.update_member_room_config(
                member_id,
                persona=body.get("persona") if "persona" in body else None,
                skills=body.get("skills") if "skills" in body else None,
                room_id=str(body.get("room_id") or ""),
            )
        except KeyError as e:
            raise HTTPException(404, str(e)) from None
        except ValueError as e:
            raise HTTPException(400, str(e)) from None

    @app.put("/api/settings")
    def put_settings(body: dict[str, Any]) -> dict[str, Any]:
        try:
            return runtime.update_settings(
                name=body.get("name") if "name" in body else None,
                max_relay_depth=body.get("max_relay_depth") if "max_relay_depth" in body else None,
            )
        except (ValueError, TypeError) as e:
            raise HTTPException(400, str(e)) from None

    # ------------------------------------------------------------------ team roster
    @app.get("/api/members")
    def list_members() -> list[dict[str, Any]]:
        return runtime.snapshot()["members"]

    @app.post("/api/members")
    def create_member(body: dict[str, Any]) -> dict[str, Any]:
        try:
            return runtime.upsert_member(body)
        except ValueError as e:
            raise HTTPException(400, str(e)) from None

    @app.put("/api/members/{member_id}")
    def update_member(member_id: str, body: dict[str, Any]) -> dict[str, Any]:
        try:
            return runtime.upsert_member(body, member_id=member_id)
        except ValueError as e:
            raise HTTPException(400, str(e)) from None

    @app.delete("/api/members/{member_id}")
    def delete_member(member_id: str) -> dict[str, Any]:
        try:
            runtime.delete_member(member_id)
            return {"ok": True}
        except KeyError as e:
            raise HTTPException(404, str(e)) from None
        except MemberBusy as e:
            raise HTTPException(409, str(e)) from None

    @app.post("/api/members/reload")
    def reload_members() -> list[dict[str, Any]]:
        try:
            return runtime.reload_roster()
        except ValueError as e:
            raise HTTPException(400, str(e)) from None

    @app.post("/api/members/{member_id}/reset")
    def reset_member(member_id: str) -> dict[str, Any]:
        try:
            return runtime.reset_member_session(member_id)
        except KeyError as e:
            raise HTTPException(404, str(e)) from None
        except MemberBusy as e:
            raise HTTPException(409, str(e)) from None

    @app.post("/api/members/{member_id}/stop")
    def stop_member(member_id: str) -> dict[str, Any]:
        return {"stopped": runtime.stop_member(member_id)}

    # ------------------------------------------------------------------ Jira board
    @app.get("/api/tickets")
    def list_tickets() -> list[dict[str, Any]]:
        return runtime.snapshot()["tickets"]

    @app.post("/api/tickets")
    def create_ticket(body: dict[str, Any]) -> dict[str, Any]:
        try:
            return runtime.create_ticket(body)
        except (ValueError, KeyError) as e:
            raise HTTPException(400, str(e)) from None

    @app.put("/api/tickets/{ticket_id}")
    def update_ticket(ticket_id: str, body: dict[str, Any]) -> dict[str, Any]:
        try:
            return runtime.update_ticket(ticket_id, body)
        except KeyError as e:
            raise HTTPException(404, str(e)) from None
        except ValueError as e:
            raise HTTPException(400, str(e)) from None

    @app.delete("/api/tickets/{ticket_id}")
    def delete_ticket(ticket_id: str) -> dict[str, Any]:
        try:
            runtime.delete_ticket(ticket_id)
            return {"ok": True}
        except KeyError as e:
            raise HTTPException(404, str(e)) from None

    @app.post("/api/tickets/{ticket_id}/comments")
    def comment_ticket(ticket_id: str, body: dict[str, Any]) -> dict[str, Any]:
        try:
            return runtime.add_ticket_comment(
                ticket_id,
                text=str(body.get("text") or ""),
                author=str(body.get("author") or "User"),
            )
        except KeyError as e:
            raise HTTPException(404, str(e)) from None
        except ValueError as e:
            raise HTTPException(400, str(e)) from None

    @app.post("/api/tickets/{ticket_id}/dispatch")
    def dispatch_ticket(ticket_id: str, body: dict[str, Any] | None = None) -> dict[str, Any]:
        try:
            instruction = str((body or {}).get("instruction") or "")
            return runtime.dispatch_ticket(ticket_id, instruction=instruction)
        except KeyError as e:
            raise HTTPException(404, str(e)) from None
        except MemberBusy as e:
            raise HTTPException(409, str(e)) from None
        except ValueError as e:
            raise HTTPException(400, str(e)) from None

    @app.post("/api/tickets/{ticket_id}/crosscheck")
    def crosscheck_ticket(ticket_id: str, body: dict[str, Any] | None = None) -> dict[str, Any]:
        data = body or {}
        try:
            ticket = runtime.store.get_ticket(ticket_id)
            enabled = [m.id for m in runtime.store.list_members() if m.enabled]
            member_a = str(data.get("member_a") or ticket.assignee or (enabled[0] if enabled else "")).strip()
            member_b = str(data.get("member_b") or next((m for m in enabled if m != member_a), "")).strip()
            if not member_a or not member_b:
                raise ValueError("need two enabled team members for cross-check")
            return runtime.start_cross_check(
                prompt=str(data.get("instruction") or ""),
                member_a_id=member_a,
                member_b_id=member_b,
                max_turns=int(data.get("max_turns") or 4),
                ticket_id=ticket.id,
            )
        except KeyError as e:
            raise HTTPException(404, str(e)) from None
        except MemberBusy as e:
            raise HTTPException(409, str(e)) from None
        except (ValueError, TypeError) as e:
            raise HTTPException(400, str(e)) from None

    # ------------------------------------------------------------------ group chat & cross-check
    @app.post("/api/crosscheck")
    def post_crosscheck(body: dict[str, Any]) -> dict[str, Any]:
        try:
            return runtime.start_cross_check(
                prompt=str(body.get("prompt") or ""),
                member_a_id=str(body.get("member_a") or ""),
                member_b_id=str(body.get("member_b") or ""),
                max_turns=int(body.get("max_turns") or 4),
                ticket_id=str(body.get("ticket_id") or ""),
                sender_name=str(body.get("sender_name") or "User"),
                room_id=str(body.get("room_id") or ""),
            )
        except KeyError as e:
            raise HTTPException(404, str(e)) from None
        except MemberBusy as e:
            raise HTTPException(409, str(e)) from None
        except (ValueError, TypeError) as e:
            raise HTTPException(400, str(e)) from None

    @app.get("/api/chat")
    def get_chat(room: str = "") -> list[dict[str, Any]]:
        try:
            rid = runtime.store.get_room(room)["id"] if room.strip() else runtime.store.active_room()["id"]
            return [m.to_dict() for m in runtime.store.list_messages(room_id=rid)]
        except KeyError as e:
            raise HTTPException(404, str(e)) from None

    @app.post("/api/chat")
    def post_chat(body: dict[str, Any]) -> dict[str, Any]:
        try:
            return runtime.post_user_message(
                str(body.get("text") or ""),
                sender_name=str(body.get("sender_name") or "User"),
                ticket_id=str(body.get("ticket_id") or ""),
                room_id=str(body.get("room_id") or ""),
            )
        except (ValueError, KeyError) as e:
            raise HTTPException(400, str(e)) from None

    @app.post("/api/chat/stop")
    def stop_chat() -> dict[str, Any]:
        return {"stopped": runtime.stop_all()}

    @app.delete("/api/chat")
    def clear_chat(room: str = "") -> dict[str, Any]:
        try:
            runtime.clear_chat(room_id=room)
            return {"ok": True}
        except KeyError as e:
            raise HTTPException(404, str(e)) from None

    # ------------------------------------------------------------------ WebSocket live stream
    @app.websocket("/ws")
    async def ws_hub(ws: WebSocket) -> None:
        supplied = ws.headers.get("x-api-token", "") or ws.query_params.get("token", "")
        if not authorized(supplied):
            await ws.close(code=4401)
            return
        await ws.accept()
        runtime.attach_loop(asyncio.get_running_loop())
        snap, q = runtime.subscribe()
        await ws.send_json({"type": "hello", **snap})

        async def _sender() -> None:
            while True:
                ev = await q.get()
                await ws.send_json(ev)

        async def _receiver() -> None:
            while True:
                data = await ws.receive_json()
                if not isinstance(data, dict):
                    continue
                kind = data.get("type")
                if kind == "ping":
                    await ws.send_json({"type": "pong"})
                elif kind == "chat":
                    try:
                        runtime.post_user_message(
                            str(data.get("text") or ""),
                            sender_name=str(data.get("sender_name") or "User"),
                            ticket_id=str(data.get("ticket_id") or ""),
                            room_id=str(data.get("room_id") or ""),
                        )
                    except (ValueError, KeyError) as e:
                        await ws.send_json({"type": "error", "message": str(e)})
                elif kind == "stop":
                    mid = str(data.get("member_id") or "").strip()
                    if mid:
                        runtime.stop_member(mid)
                    else:
                        runtime.stop_all()

        send_task = asyncio.create_task(_sender())
        recv_task = asyncio.create_task(_receiver())
        try:
            done, pending = await asyncio.wait({send_task, recv_task}, return_when=asyncio.FIRST_COMPLETED)
            for task in pending:
                task.cancel()
            for task in done:
                exc = task.exception()
                if exc and not isinstance(exc, WebSocketDisconnect):
                    raise exc
        except WebSocketDisconnect:
            pass
        finally:
            runtime.unsubscribe(q)

    return app
