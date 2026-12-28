"""Unit tests for Supernote .pdf.mark flattener and Vertex AI contextual OCR."""

from __future__ import annotations

import io
import json
import os
import sys
from unittest import mock

import pytest
from pypdf import PdfReader
from reportlab.lib.pagesizes import LETTER
from reportlab.pdfgen import canvas as rl_canvas

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from utils.supernote_mark import (  # noqa: E402
    SupernoteMarkError,
    flatten_pdf_with_mark,
)
from utils.supernote_pdf import FONT  # noqa: E402
from utils.vertex_annotations import (  # noqa: E402
    VertexAnnotationError,
    transcribe_annotated_pdf_page,
)


def _make_base_pdf(num_pages: int = 2) -> bytes:
    buf = io.BytesIO()
    can = rl_canvas.Canvas(buf, pagesize=LETTER, initialFontName=FONT)
    for i in range(1, num_pages + 1):
        can.setFont(FONT, 11)
        can.drawString(72, 720, f"Document test page {i}")
        can.showPage()
    can.save()
    return buf.getvalue()


def _encode_rle(runs: list[tuple[int, int]]) -> bytes:
    """Encode ``[(color_code, pixel_count), ...]`` into valid Supernote RATTA_RLE."""
    out = bytearray()
    for cc, count in runs:
        rem = count
        while rem > 0:
            if rem >= 16384:
                out.extend((cc, 0xFF))
                rem -= 16384
            elif rem >= 129:
                high = min((rem - 1) >> 7, 127)
                low = rem - (high << 7) - 1
                if low > 127:
                    # Emit high chunk alone, continue remaining
                    out.extend((cc, 0x80 | (high - 1)))
                    out.extend((cc, 127))
                    rem -= (high << 7) + 128
                else:
                    out.extend((cc, 0x80 | (high - 1)))
                    out.extend((cc, low))
                    rem = 0
            else:
                out.extend((cc, rem - 1))
                rem = 0
    return bytes(out)


def build_synthetic_mark(
    pages: dict[int, list[tuple[int, int]]],
    *,
    equipment: str = "N5",
    highlights: dict[int, list[list[int]]] | None = None,
) -> bytes:
    """Build a valid ``markSN_FILE_VER_20260016`` binary container for tests."""
    buf = bytearray(b"markSN_FILE_VER_20260016")

    def _append_block(payload: bytes) -> int:
        off = len(buf)
        buf.extend(len(payload).to_bytes(4, "little"))
        buf.extend(payload)
        return off

    _append_block(f"<APPLY_EQUIPMENT:{equipment}><FILE_TYPE:MARK>".encode("ascii"))

    footer_tags: list[str] = [f"<APPLY_EQUIPMENT:{equipment}>"]
    for pno in sorted(pages):
        rle = _encode_rle(pages[pno])
        bm_off = _append_block(rle)
        layer_meta = (
            f"<LAYERTYPE:MARK><LAYERPROTOCOL:RATTA_RLE>"
            f"<LAYERNAME:MAINLAYER><LAYERBITMAP:{bm_off}>"
        ).encode("ascii")
        layer_off = _append_block(layer_meta)

        hl_off = 0
        if highlights and pno in highlights:
            hl_json = json.dumps([{"rects": highlights[pno]}]).encode("utf-8")
            hl_off = _append_block(hl_json)

        page_meta = (
            f"<ORIENTATION:1000><LAYERSEQ:MAINLAYER>"
            f"<MAINLAYER:{layer_off}><HIGHLIGHTINFO:{hl_off}>"
        ).encode("ascii")
        page_off = _append_block(page_meta)
        footer_tags.append(f"<PAGE{pno}:{page_off}>")

    footer_off = _append_block("".join(footer_tags).encode("ascii"))
    buf.extend(footer_off.to_bytes(4, "little"))
    return bytes(buf)


def test_flatten_pdf_with_mark_overlays_only_annotated_pages_without_helvetica():
    base_pdf = _make_base_pdf(num_pages=2)
    # Page 1 is completely transparent (erased); Page 2 carries pen + anti-aliased + highlighter runs!
    total_px = 1920 * 2560
    page1_empty = [(0x62, total_px)]
    page2_ink = [
        (0x62, 50_000),
        (0x61, 600),   # solid dark-blue pen ink
        (0x7F, 200),   # anti-aliased edge
        (0x64, 1500),  # soft yellow highlighter
        (0x62, total_px - 52_300),
    ]
    mark_bytes = build_synthetic_mark(
        {1: page1_empty, 2: page2_ink},
        highlights={2: [[100, 200, 400, 40]]},
    )

    result = flatten_pdf_with_mark(base_pdf, mark_bytes)
    assert result is not None
    assert result.flattened_pdf.startswith(b"%PDF-")
    assert b"Helvetica" not in result.flattened_pdf

    full_reader = PdfReader(io.BytesIO(result.flattened_pdf))
    assert len(full_reader.pages) == 2
    assert "Document test page 1" in (full_reader.pages[0].extract_text() or "")
    assert "Document test page 2" in (full_reader.pages[1].extract_text() or "")

    # Only Page 2 carried ink -> only Page 2 is sent for contextual OCR!
    assert len(result.annotated_pages) == 1
    ap = result.annotated_pages[0]
    assert ap.page_number == 2
    assert len(ap.page_hash) == 64
    assert ap.single_page_pdf.startswith(b"%PDF-")
    assert b"Helvetica" not in ap.single_page_pdf
    single_reader = PdfReader(io.BytesIO(ap.single_page_pdf))
    assert len(single_reader.pages) == 1
    assert "Document test page 2" in (single_reader.pages[0].extract_text() or "")


def test_flatten_pdf_with_mark_returns_none_for_erased_all_transparent_mark():
    base_pdf = _make_base_pdf(num_pages=1)
    mark_bytes = build_synthetic_mark({1: [(0x62, 1920 * 2560)]})
    assert flatten_pdf_with_mark(base_pdf, mark_bytes) is None


def test_flatten_pdf_with_mark_fails_closed_on_corrupt_inputs():
    base_pdf = _make_base_pdf(num_pages=1)
    for bad_mark in (b"", b"not-a-mark-file", b"markSN_FILE_VER_20260016" + b"\xff" * 16):
        with pytest.raises(SupernoteMarkError):
            flatten_pdf_with_mark(base_pdf, bad_mark)

    good_mark = build_synthetic_mark({1: [(0x61, 100), (0x62, 1920 * 2560 - 100)]})
    with pytest.raises(SupernoteMarkError) as exc:
        flatten_pdf_with_mark(b"not-a-pdf", good_mark)
    assert exc.value.reason == "invalid_base_pdf"


def test_transcribe_annotated_pdf_page_success_and_error_isolation():
    page_pdf = _make_base_pdf(num_pages=1)
    fake_creds = mock.Mock(token="fake-access-token")

    fake_resp = mock.Mock(status_code=200)
    fake_resp.json.return_value = {
        "candidates": [
            {
                "content": {
                    "parts": [
                        {
                            "text": (
                                "```markdown\n"
                                "- **Élément visé :** Dossier 2026-014\n"
                                "  - **Annotation manuscrite :** Facturer aujourd'hui\n"
                                "```"
                            )
                        }
                    ]
                }
            }
        ]
    }

    with (
        mock.patch("utils.vertex_annotations.google.auth.default", return_value=(fake_creds, "athena-pallas")),
        mock.patch("utils.vertex_annotations.requests.post", return_value=fake_resp) as post_mock,
    ):
        text = transcribe_annotated_pdf_page(
            page_pdf,
            project_id="athena-pallas",
            page_number=2,
            document_label="Travaux en cours",
        )

    assert "Dossier 2026-014" in text
    assert "Facturer aujourd'hui" in text
    assert not text.startswith("```")
    called_url = post_mock.call_args[0][0]
    assert called_url == (
        "https://northamerica-northeast1-aiplatform.googleapis.com/v1/"
        "projects/athena-pallas/locations/northamerica-northeast1/"
        "publishers/google/models/gemini-2.5-flash:generateContent"
    )

    # HTTP 500 fails closed with machine code only (never echoing response body)
    err_resp = mock.Mock(status_code=500, text="sensitive-internal-detail")
    with (
        mock.patch("utils.vertex_annotations.google.auth.default", return_value=(fake_creds, "athena-pallas")),
        mock.patch("utils.vertex_annotations.requests.post", return_value=err_resp),
    ):
        with pytest.raises(VertexAnnotationError) as exc:
            transcribe_annotated_pdf_page(page_pdf, project_id="athena-pallas", page_number=1)
    assert exc.value.reason == "vertex_http_500"
    assert exc.value.status_code == 500
    assert "sensitive-internal-detail" not in str(exc.value)
