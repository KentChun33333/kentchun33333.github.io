"""
CML Application foreground Python launcher (`proxy.py`).

Launches `proxy.sh` via a supervised foreground child subprocess so CML Application
runtimes that evaluate `.py` scripts inside an IPython/Jupyter kernel (which already
owns a running asyncio event loop) never collide with Uvicorn or replace the kernel
process image.
"""

from __future__ import annotations

import os
import signal
import subprocess
from pathlib import Path


def resolve_proxy_sh() -> Path:
    configured = (os.environ.get("CML_PROXY_SH") or "").strip()
    if configured:
        p = Path(configured)
        if not p.is_absolute():
            root = Path(os.environ.get("CML_PROJECT_ROOT", "/home/cdsw")).resolve()
            p = root / p
        return p.resolve(strict=True)

    source = globals().get("__file__")
    if source and Path(source).is_file():
        return Path(source).resolve().with_name("proxy.sh").resolve(strict=True)

    # Fallback when a CML Jupyter kernel evaluates source without setting __file__
    for base in (Path.cwd(), Path(os.environ.get("CML_PROJECT_ROOT", "/home/cdsw"))):
        cand = base / "proxy.sh"
        if cand.is_file():
            return cand.resolve(strict=True)
    raise FileNotFoundError("Could not locate proxy.sh; set CML_PROXY_SH or run from project directory.")


def main() -> int:
    env = os.environ.copy()
    env.setdefault("CML_HOSTED", "1")
    if env.get("CML_HOSTED") == "1" and not (env.get("CDSW_APP_PORT") or "").strip():
        raise SystemExit("CML_HOSTED=1 requires CDSW_APP_PORT")

    proxy_sh = resolve_proxy_sh()
    proc = subprocess.Popen(
        ["bash", str(proxy_sh)],
        cwd=str(proxy_sh.parent),
        env=env,
    )

    def _forward_signal(signum: int, _frame) -> None:
        if proc.poll() is None:
            try:
                proc.send_signal(signum)
            except ProcessLookupError:
                pass

    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            signal.signal(sig, _forward_signal)
        except (ValueError, OSError):
            pass

    try:
        rc = proc.wait()
    except KeyboardInterrupt:
        _forward_signal(signal.SIGINT, None)
        rc = proc.wait()

    if rc != 0:
        raise SystemExit(rc)
    return 0


if __name__ == "__main__" or os.environ.get("CML_RUN_PROXY_ON_IMPORT") == "1":
    main()
