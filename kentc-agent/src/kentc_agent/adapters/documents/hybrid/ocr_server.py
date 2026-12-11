"""Self-contained local RapidOCR (PaddleOCR PP-OCRv4/v5 ONNX) HTTP microservice.

Wire-compatible with `http://127.0.0.1:8866` (`/health`, `/ocr`).
Run directly:
    python -m kentc_agent.adapters.documents.hybrid.ocr_server --host 127.0.0.1 --port 8866
"""

from __future__ import annotations

import argparse
import io
import time
from typing import Any


def _load_engine() -> Any:
    try:
        from rapidocr_onnxruntime import RapidOCR
        return RapidOCR()
    except ImportError:
        from rapidocr import RapidOCR  # type: ignore[no-redef]
        return RapidOCR()


def build_app() -> Any:
    import numpy as np
    from fastapi import FastAPI, File, HTTPException, UploadFile
    from PIL import Image

    engine = _load_engine()
    app = FastAPI(title="kentc-agent local OCR")

    @app.get("/health")
    def health() -> dict[str, Any]:
        return {"status": "ok", "service": "kentc-ocr", "engine": "rapidocr"}

    @app.post("/ocr")
    async def ocr(file: UploadFile = File(...)) -> dict[str, Any]:
        raw = await file.read()
        if not raw:
            raise HTTPException(400, "empty file")
        t0 = time.perf_counter()
        img = Image.open(io.BytesIO(raw)).convert("RGB")
        w, h = img.size
        if max(w, h) > 1280:
            scale = 1280.0 / max(w, h)
            img = img.resize((max(1, int(w * scale)), max(1, int(h * scale))), Image.Resampling.LANCZOS)
        arr = np.asarray(img)
        result, _ = engine(arr) if callable(engine) else (None, None)
        lines: list[dict[str, Any]] = []
        scores: list[float] = []
        if result:
            for item in result:
                if not isinstance(item, (list, tuple)) or len(item) < 3:
                    continue
                txt = str(item[1] or "").strip()
                try:
                    sc = float(item[2])
                except (TypeError, ValueError):
                    sc = 1.0
                if txt:
                    lines.append({"text": txt, "score": round(sc, 4)})
                    scores.append(sc)
        avg_score = (sum(scores) / len(scores)) if scores else 0.0
        return {
            "text": "\n".join(x["text"] for x in lines),
            "lines": lines,
            "avg_score": round(avg_score, 4),
            "engine": "rapidocr",
            "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 1),
        }

    return app


def main() -> None:
    import uvicorn

    ap = argparse.ArgumentParser(description="kentc-agent local RapidOCR server")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8866)
    args = ap.parse_args()
    uvicorn.run(build_app(), host=args.host, port=args.port, log_level="warning")


if __name__ == "__main__":
    main()
