"""kentc-breezeteam: multi-agent Jira board + group-chat dashboard.

    kentc-breezeteam --workspace ~/work                 # open http://127.0.0.1:9002
    kentc-breezeteam -w ~/work --config team.yaml --port 9002
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

import uvicorn

from kentc_agent.config import load_settings

from .app import create_app
from .runtime import TeamRuntime

LOOPBACK = {"127.0.0.1", "localhost", "::1"}


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(
        prog="kentc-breezeteam",
        description="Multi-agent Jira board and group-chat dashboard (kentc-agent, Antigravity CLI, Codex CLI)",
    )
    ap.add_argument("-w", "--workspace", default=".", help="workspace directory shared by the team")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=9002)
    ap.add_argument("--token", help="API token (default: $KENTC_BREEZETEAM_TOKEN); required when host is not loopback")
    ap.add_argument("--config", help="optional path to team.yaml (default: <workspace>/.breezeteam/team.yaml)")
    ap.add_argument("--base-url", help="default OpenAI-compatible server URL for native members")
    ap.add_argument("--model", help="default model ID for native members")
    ap.add_argument("--effort", choices=["none", "low", "medium", "high"], help="default reasoning effort")
    args = ap.parse_args(argv)

    token = args.token or os.environ.get("KENTC_BREEZETEAM_TOKEN", "")
    if args.host not in LOOPBACK and not token:
        sys.exit("refusing to bind a non-loopback host without --token or $KENTC_BREEZETEAM_TOKEN")

    ws = Path(args.workspace).expanduser().resolve()
    ws.mkdir(parents=True, exist_ok=True)
    try:
        settings = load_settings(
            ws,
            {"base_url": args.base_url, "model": args.model, "reasoning_effort": args.effort},
        )
    except ValueError as e:
        sys.exit(f"configuration error: {e}")

    cfg_path = Path(args.config).expanduser().resolve() if args.config else None
    runtime = TeamRuntime(ws, settings, config_path=cfg_path)
    roster = ", ".join(f"@{m.id}({m.provider})" for m in runtime.store.list_members())
    print(f"kentc-breezeteam · workspace {ws} · members [{roster}] · http://{args.host}:{args.port}")
    uvicorn.run(create_app(runtime, token=token), host=args.host, port=args.port, log_level="warning")


if __name__ == "__main__":
    main()
