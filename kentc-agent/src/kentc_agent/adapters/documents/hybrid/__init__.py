"""Isolated hybrid document parsing sub-package (File Router + PyMuPDF + OCR + Vision Gate + Prompt Triage)."""

from .ocr import OCRClient, OCRResult
from .pipeline import load_hybrid_source
from .triage import extract_prompt_terms, triage_units
from .vision_gate import VisionDecision, evaluate_vision_gate, orphan_token_ratio

__all__ = [
    "OCRClient",
    "OCRResult",
    "VisionDecision",
    "evaluate_vision_gate",
    "extract_prompt_terms",
    "load_hybrid_source",
    "orphan_token_ratio",
    "triage_units",
]
