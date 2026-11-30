"""ChatGPT subscription LLM backed by Pi's OAuth and Codex transport SDKs."""

from __future__ import annotations

import json
import math
import os
import selectors
import shutil
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ..config import Settings
from .llm import ContextOverflow, DeltaHandler, IncompleteReply, LLMError, ModelInfo, RateLimitError, Reply, Usage

_BRIDGE = Path(__file__).with_name("codex_bridge.mjs")
_DISCOVERY_TIMEOUT = 10.0
_LOGIN_TIMEOUT = 900.0


@dataclass
class _CodexReply(Reply):
    replay: dict[str, Any] = field(default_factory=dict, repr=False)

    def message(self) -> dict[str, Any]:
        # Keep SDK replay metadata in our journal, not Pi's conversation state.
        return {**super().message(), "_codex": self.replay}


def _fail(frame: dict[str, Any]) -> None:
    message = frame["message"]
    kind = frame["kind"]
    if kind == "context":
        raise ContextOverflow(message)
    if kind == "rate_limit":
        raise RateLimitError(message, retry_after=frame.get("retry_after"))
    if kind == "incomplete":
        raise IncompleteReply(message)
    raise LLMError(message)


def _exchange(worker: subprocess.Popen[bytes], request: bytes | None, deadline: float,
              on_delta: DeltaHandler | None) -> dict[str, Any]:
    assert worker.stdout is not None
    data = memoryview(request) if request is not None else None
    pending = bytearray()
    with selectors.DefaultSelector() as selector:
        output = worker.stdout.fileno()
        os.set_blocking(output, False)
        selector.register(output, selectors.EVENT_READ)
        if data is not None:
            assert worker.stdin is not None
            input_fd = worker.stdin.fileno()
            os.set_blocking(input_fd, False)
            selector.register(input_fd, selectors.EVENT_WRITE)
        while (remaining := deadline - time.monotonic()) > 0:
            for key, event in selector.select(remaining):
                if event == selectors.EVENT_WRITE:
                    assert data is not None and worker.stdin is not None
                    try:
                        data = data[os.write(key.fd, data):]
                    except BlockingIOError:
                        continue
                    except BrokenPipeError:
                        pass  # Read the worker's startup diagnostic, if any.
                    else:
                        if data:
                            continue
                    selector.unregister(key.fd)
                    worker.stdin.close()
                    continue

                try:
                    chunk = os.read(key.fd, 65536)
                except BlockingIOError:
                    continue
                if not chunk:
                    raise IncompleteReply("the ChatGPT SDK worker exited before a terminal result")
                start, scan = 0, len(pending)
                pending.extend(chunk)
                while (end := pending.find(b"\n", scan)) >= 0:
                    try:
                        frame = json.loads(pending[start:end])
                    except ValueError:
                        raise LLMError("invalid response from the ChatGPT SDK worker") from None
                    if not isinstance(frame, dict):
                        raise LLMError("invalid response from the ChatGPT SDK worker")
                    match frame.get("type"):
                        case "result":
                            return frame
                        case "error":
                            _fail(frame)
                        case "delta":
                            if on_delta is not None:
                                on_delta(frame["kind"], frame["text"])
                        case _:
                            raise LLMError("unknown response from the ChatGPT SDK worker")
                    start = scan = end + 1
                del pending[:start]
    raise LLMError("the ChatGPT SDK worker timed out")


def _run(operation: str, *, timeout: float, request: dict[str, Any] | None = None,
         on_delta: DeltaHandler | None = None) -> dict[str, Any]:
    if not math.isfinite(timeout) or timeout <= 0:
        raise LLMError("ChatGPT request timeout must be positive and finite")
    if os.name != "posix":
        raise LLMError("the ChatGPT SDK worker requires POSIX pipe support")
    pi, node = shutil.which("pi"), shutil.which("node")
    if not pi or not node:
        raise LLMError("ChatGPT needs Node.js >=22.19 and @earendil-works/pi-coding-agent (Pi) on PATH")
    if not _BRIDGE.is_file():
        raise LLMError("the ChatGPT SDK worker is missing from this kentc-agent installation")
    interactive = operation == "login"
    # Only model inputs cross stdin. Login interaction is directly between the terminal and Node.
    payload = json.dumps(request, separators=(",", ":")).encode() if request is not None else None
    try:
        pi_script = str(Path(pi).resolve())
    except (OSError, RuntimeError):
        raise LLMError("could not locate the installed Pi SDK") from None
    timeout_ms = math.ceil(min(timeout, 2_147_483.647) * 1000)
    command = [node, "--experimental-import-meta-resolve", str(_BRIDGE), pi_script, operation, str(timeout_ms)]
    return _run_worker(command, payload, timeout_ms / 1000, on_delta, interactive=interactive)


def _run_worker(command: list[str], payload: bytes | None, timeout: float, on_delta: DeltaHandler | None,
                *, interactive: bool = False) -> dict[str, Any]:
    worker = None
    try:
        try:
            worker = subprocess.Popen(
                command, stdin=None if interactive else subprocess.PIPE if payload is not None else subprocess.DEVNULL,
                stdout=subprocess.PIPE, stderr=None if interactive else subprocess.DEVNULL,
                start_new_session=not interactive, bufsize=0,
            )
        except OSError:
            raise LLMError("could not start the ChatGPT SDK worker") from None
        return _exchange(worker, payload, time.monotonic() + timeout, on_delta)
    finally:
        if worker is not None:
            # Includes KeyboardInterrupt, ACP cancellation, and callback exceptions.
            # Allow abort to release the OAuth lock before hard-stopping the worker.
            try:
                if worker.poll() is None:
                    worker.terminate()
                    try:
                        worker.wait(timeout=1)
                    except subprocess.TimeoutExpired:
                        pass
                    finally:
                        if worker.poll() is None:
                            worker.kill()
                            worker.wait()
            finally:
                if worker.stdin is not None:
                    worker.stdin.close()
                assert worker.stdout is not None
                worker.stdout.close()


def _model_info(entry: dict[str, Any]) -> ModelInfo:
    return ModelInfo(id=entry["id"], context_window=entry["context_window"], vision=entry["vision"])


def codex_models() -> list[ModelInfo]:
    """Return Pi's built-in Codex catalog when a subscription sign-in is present."""
    try:
        return [_model_info(entry) for entry in _run("models", timeout=_DISCOVERY_TIMEOUT)["models"]]
    except LLMError:
        return []


def login_chatgpt() -> None:
    """Interactively sign in using Pi's OAuth SDK and shared credential store."""
    if sys.stdin is None or sys.stderr is None or not sys.stdin.isatty() or not sys.stderr.isatty():
        raise LLMError("ChatGPT login needs a terminal; rerun without redirecting stdin or stderr")
    _run("login", timeout=_LOGIN_TIMEOUT)


class CodexClient:
    base = "ChatGPT subscription (openai-codex)"

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self._info: ModelInfo | None = None

    def info(self, *, refresh: bool = False) -> ModelInfo:
        if refresh:
            self._info = None
        if self._info is None:
            result = _run("info", timeout=_DISCOVERY_TIMEOUT, request={"model": self.settings.model})
            self._info = _model_info(result["model"])
        return self._info

    def chat(self, messages: list[dict[str, Any]], *, tools: list[dict[str, Any]] | None = None,
             max_tokens: int, effort: str | None = None, on_delta: DeltaHandler | None = None) -> Reply:
        result = _run("chat", timeout=self.settings.request_timeout, on_delta=on_delta, request={
            "model": self.settings.model,
            "messages": messages,
            "tools": tools,
            "max_tokens": max_tokens,
            "effort": self.settings.reasoning_effort if effort is None else effort,
            "temperature": self.settings.temperature,
            "stream_deltas": on_delta is not None,
        })
        usage = Usage(**result["usage"]) if result.get("usage") is not None else None
        # The upstream Codex transport ignores maxTokens in the request. Don't accept an
        # over-budget completion as evidence or execute its tool calls, even if it finished.
        finish = "length" if usage and usage.completion_tokens > max_tokens else result["finish"]
        return _CodexReply(content=result["content"], reasoning=result["reasoning"], tool_calls=result["tool_calls"],
                           finish=finish, usage=usage, replay=result["replay"])
