"""Guardrails for agents that read untrusted documents (confined reads and media size limits)."""

from __future__ import annotations

import zipfile

import pytest

from kentc_agent.adapters.documents.common import Source
from kentc_agent.adapters.tools import CORE_TOOLS, ToolError


def test_confined_read_refuses_outside_paths_and_symlink_escapes(make_ctx, tmp_path):
    secret = tmp_path.parent / f"{tmp_path.name}-secret.txt"
    secret.write_text("api key")
    (tmp_path / "doc.txt").write_text("case note" * 20)
    (tmp_path / "link.txt").symlink_to(secret)
    read = CORE_TOOLS["read"].run

    assert read(make_ctx(), {"path": str(secret)}) == "api key"         # CLI default: reads go anywhere

    ctx = make_ctx()
    ctx.confine_reads = True
    assert read(ctx, {"path": "doc.txt"}).startswith("case note")
    for path in (str(secret), f"../{secret.name}", "link.txt"):
        with pytest.raises(ToolError, match="reads are limited to the workspace"):
            read(ctx, {"path": path})


def test_office_media_skips_oversized_embedded_files(make_ctx, tmp_path, monkeypatch):
    import kentc_agent.adapters.documents.loaders as loaders_mod

    monkeypatch.setattr(loaders_mod, "MAX_MEDIA_BYTES", 100)
    docx = tmp_path / "sample.docx"
    with zipfile.ZipFile(docx, "w") as z:
        z.writestr("word/media/small.png", b"x" * 50)
        z.writestr("word/media/huge.png", b"y" * 250)
    src = Source(docx, "docx", "sample.docx")
    loaders_mod.office_media(make_ctx(), docx, src)
    assert [p.name for p in src.attachments] == ["small.png"]
    assert "1 embedded image(s) skipped (exceeded size limit)" in src.notes
