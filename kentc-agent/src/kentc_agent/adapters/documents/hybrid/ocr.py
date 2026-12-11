"""Zero-dependency HTTP OCR client for hybrid document parsing.

Supports:
  - Local PaddleOCR microservice (`POST <url>`, multipart `file`, JSON response)
  - Remote Coordinator OCR gateway (optional Bearer auth, JSON or SSE stream)

Fails soft to `("", None)` on network/server errors so callers can cleanly fall back
to VLM vision or native PyMuPDF text without breaking `read`.
"""

from __future__ import annotations

import importlib.util
import json
import shlex
import ssl
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from dataclasses import dataclass
from typing import Any

_LAUNCH_LOCK = threading.Lock()
_LAUNCH_COOLDOWN: dict[str, float] = {}  # base_url -> unix timestamp until next launch attempt


@dataclass(frozen=True)
class OCRResult:
    text: str
    confidence: float | None = None
    ok: bool = False


def _extract_text(obj: Any) -> str:
    if obj is None:
        return ""
    if isinstance(obj, str):
        return obj
    if isinstance(obj, list):
        return "\n".join(p for p in (_extract_text(x) for x in obj) if p)
    if isinstance(obj, dict):
        for key in ("markdown", "text", "content", "page_content", "ocr_text", "raw_text", "output"):
            val = obj.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()
            if isinstance(val, list):
                joined = _extract_text(val)
                if joined:
                    return joined
        for wrap in ("data", "result", "response"):
            if wrap in obj:
                nested = _extract_text(obj[wrap])
                if nested:
                    return nested
    return ""


def _extract_confidence(obj: Any) -> float | None:
    if not isinstance(obj, dict):
        return None
    for key in ("avg_score", "confidence", "avg_confidence", "mean_confidence", "score"):
        val = obj.get(key)
        if isinstance(val, (int, float)):
            return float(val)
    for key in ("scores", "confidences"):
        arr = obj.get(key)
        if isinstance(arr, list) and arr:
            nums = [float(x) for x in arr if isinstance(x, (int, float))]
            if nums:
                return sum(nums) / len(nums)
    for wrap in ("data", "result", "response"):
        if isinstance(obj.get(wrap), dict):
            nested = _extract_confidence(obj[wrap])
            if nested is not None:
                return nested
    return None


def _parse_response(body: str, content_type: str = "") -> OCRResult:
    raw = (body or "").strip()
    if not raw:
        return OCRResult("", None, False)
    ct = (content_type or "").lower()
    if "text/event-stream" in ct or any(ln.lstrip().startswith("data:") for ln in raw.splitlines()[:5]):
        parts: list[str] = []
        confs: list[float] = []
        for line in raw.splitlines():
            s = line.strip()
            if not s.startswith("data:"):
                continue
            payload = s[5:].strip()
            if not payload or payload == "[DONE]":
                continue
            try:
                obj = json.loads(payload)
            except ValueError:
                parts.append(payload)
                continue
            t = _extract_text(obj)
            if t:
                parts.append(t)
            c = _extract_confidence(obj)
            if c is not None:
                confs.append(c)
        text = "\n".join(parts).strip()
        conf = (sum(confs) / len(confs)) if confs else None
        return OCRResult(text, conf, bool(text))
    try:
        obj = json.loads(raw)
    except ValueError:
        return OCRResult(raw, None, True)
    text = _extract_text(obj).strip()
    conf = _extract_confidence(obj)
    return OCRResult(text, conf, bool(text))


class OCRClient:
    """Thin stdlib HTTP multipart OCR client with optional local auto-launch."""

    def __init__(
        self,
        url: str = "http://127.0.0.1:8866/ocr",
        *,
        token: str = "",
        timeout_sec: float = 15.0,
        verify_tls: bool = True,
        auto_start: bool = True,
        launch_cmd: str = "",
        startup_wait_sec: float = 8.0,
    ) -> None:
        self.url = (url or "").strip()
        self.token = (token or "").strip()
        self.timeout_sec = float(timeout_sec)
        self.verify_tls = bool(verify_tls)
        self.auto_start = bool(auto_start)
        self.launch_cmd = (launch_cmd or "").strip()
        self.startup_wait_sec = float(startup_wait_sec)

    @property
    def enabled(self) -> bool:
        return bool(self.url)

    def _local_origin(self) -> tuple[str, str, int] | None:
        parsed = urllib.parse.urlparse(self.url)
        host = (parsed.hostname or "").lower()
        if host not in ("127.0.0.1", "localhost"):
            return None
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
        return f"{parsed.scheme}://{host}:{port}", host, port

    def is_healthy(self, timeout_sec: float = 0.8) -> bool:
        origin = self._local_origin()
        if not origin:
            return bool(self.url)
        health_url = f"{origin[0]}/health"
        try:
            with urllib.request.urlopen(health_url, timeout=timeout_sec) as resp:
                return 200 <= getattr(resp, "status", 200) < 300
        except (urllib.error.URLError, OSError, TimeoutError):
            return False

    def ensure_running(self) -> bool:
        """Check local OCR server health; auto-launch in background if configured and unreachable."""
        if not self.enabled:
            return False
        origin = self._local_origin()
        if origin is None:
            return True  # remote gateway: assume reachable, fail soft on request
        base_url, host, port = origin
        if self.is_healthy():
            return True
        if not self.auto_start:
            return False
        now = time.time()
        with _LAUNCH_LOCK:
            if self.is_healthy():
                return True
            if _LAUNCH_COOLDOWN.get(base_url, 0.0) > now:
                return False
            cmd: list[str]
            if self.launch_cmd:
                cmd = shlex.split(self.launch_cmd)
            else:
                has_rapid = (
                    importlib.util.find_spec("rapidocr_onnxruntime") is not None
                    or importlib.util.find_spec("rapidocr") is not None
                )
                if not has_rapid:
                    _LAUNCH_COOLDOWN[base_url] = now + 60.0
                    return False
                cmd = [
                    sys.executable, "-m", "kentc_agent.adapters.documents.hybrid.ocr_server",
                    "--host", host, "--port", str(port),
                ]
            try:
                subprocess.Popen(
                    cmd,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    start_new_session=True,
                )
            except OSError:
                _LAUNCH_COOLDOWN[base_url] = now + 60.0
                return False
            deadline = time.time() + self.startup_wait_sec
            while time.time() < deadline:
                if self.is_healthy(timeout_sec=0.5):
                    return True
                time.sleep(0.25)
            _LAUNCH_COOLDOWN[base_url] = time.time() + 60.0
            return False

    def ocr_image(self, image_bytes: bytes, filename: str = "page.jpg", mime: str = "image/jpeg") -> OCRResult:
        if not self.enabled or not image_bytes:
            return OCRResult("", None, False)
        if not self.ensure_running():
            return OCRResult("", None, False)
        boundary = f"----kentc-ocr-{uuid.uuid4().hex}"
        body = (
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="file"; filename="{filename}"\r\n'
            f"Content-Type: {mime}\r\n\r\n"
        ).encode("utf-8") + image_bytes + f"\r\n--{boundary}--\r\n".encode("utf-8")
        headers = {"Content-Type": f"multipart/form-data; boundary={boundary}"}
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        req = urllib.request.Request(self.url, data=body, headers=headers, method="POST")
        ssl_ctx = None if self.verify_tls else ssl._create_unverified_context()
        try:
            with urllib.request.urlopen(req, timeout=self.timeout_sec, context=ssl_ctx) as resp:
                ct = resp.headers.get("Content-Type", "")
                raw = resp.read().decode("utf-8", errors="replace")
            return _parse_response(raw, ct)
        except (urllib.error.URLError, OSError, TimeoutError, ValueError):
            return OCRResult("", None, False)
