import os
import sys
import textwrap

import pytest

from kentc_agent.adapters.codex import _run_worker
from kentc_agent.errors import Aborted


@pytest.mark.skipif(os.name != "posix", reason="Codex uses POSIX pipes")
def test_cancelled_codex_stream_stops_and_reaps_worker():
    # A deterministic protocol peer, not a Pi installation or a live model call.
    script = textwrap.dedent("""
        import json
        import os
        import signal
        import sys
        assert len(sys.stdin.buffer.read()) == 256 * 1024
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        print(json.dumps({"type": "delta", "kind": "content", "text": str(os.getpid())}), flush=True)
        while True:
            signal.pause()
    """)
    pids = []

    def cancel(kind: str, text: str) -> None:
        assert kind == "content"
        pids.append(int(text))
        raise Aborted

    with pytest.raises(Aborted):
        _run_worker([sys.executable, "-c", script], b"x" * (256 * 1024), 5, cancel)

    with pytest.raises(ChildProcessError):
        os.waitpid(pids[0], os.WNOHANG)
