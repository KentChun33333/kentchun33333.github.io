"""Isolated hybrid document parsing sub-package (File Router + PyMuPDF + OCR + Vision Gate + Prompt Triage)."""

from .ocr import OCRClient, OCRResult
from .pipeline import load_hybrid_source
from .triage import extract_prompt_terms, triage_units
from .vision_gate import (
    PageStructure,
    VisionDecision,
    collect_repeated_image_xrefs,
    evaluate_vision_gate,
    inspect_pdf_page,
    orphan_token_ratio,
    text_corruption_ratio,
)

__all__ = [
    "OCRClient",
    "OCRResult",
    "PageStructure",
    "VisionDecision",
    "collect_repeated_image_xrefs",
    "evaluate_vision_gate",
    "extract_prompt_terms",
    "inspect_pdf_page",
    "load_hybrid_source",
    "orphan_token_ratio",
    "text_corruption_ratio",
    "triage_units",
]
