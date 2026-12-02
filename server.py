"""
Unified foreground ASGI server entry point for both local runs and Cloudera Machine Learning (CML).

Usage:
  Local:      PORT=8765 python server.py
  CML hosted: CML_HOSTED=1 CDSW_APP_PORT=8100 python server.py   (launched via proxy.sh)
"""

from __future__ import annotations

import sys
from pathlib import Path

# Anchor imports to the project directory so launch works from any working directory (e.g. /home/cdsw or /tmp)
PROJECT_DIR = Path(__file__).resolve().parent
if str(PROJECT_DIR) not in sys.path:
    sys.path.insert(0, str(PROJECT_DIR))

import uvicorn

from app import app, resolve_server_bind


def main() -> None:
    host, port, root_path = resolve_server_bind()
    print(f"Starting your-financial-plan ASGI server on {host}:{port}", flush=True)
    uvicorn.run(
        app,
        host=host,
        port=port,
        root_path=root_path,
        proxy_headers=True,
        forwarded_allow_ips="*",
        log_level="info",
    )


if __name__ == "__main__":
    main()
