"""Pure-Python Supernote ``.pdf.mark`` decoder and PDF overlay flattener.

Imports neither Flask, ``models/``, nor ``PIL``. Decodes Ratta ``RATTA_RLE``
stroke bitmaps from ``markSN_FILE_VER_*`` sidecars directly into streaming RGBA
PNG layers (fountain-pen dark blue ``#1E3A8A`` strokes + soft yellow ``#FACC15``
highlights) and stamps them onto matching PDF pages via ReportLab + ``pypdf``.
"""

from __future__ import annotations

import hashlib
import io
import json
import re
import struct
import zlib
from typing import Any, NamedTuple, Optional

from pypdf import PdfReader, PdfWriter
from reportlab.lib import colors
from reportlab.lib.utils import ImageReader
from reportlab.pdfgen import canvas as rl_canvas

from utils.supernote_pdf import FONT

__all__ = [
    "AnnotatedPage",
    "MAX_ANNOTATED_PAGES",
    "MAX_MARK_BYTES",
    "MarkFlattenResult",
    "SupernoteMarkError",
    "flatten_pdf_with_mark",
]

MAX_MARK_BYTES = 40 * 1024 * 1024
MAX_ANNOTATED_PAGES = 25

_MARK_PREFIX = b"markSN_FILE_VER_"
_HEADER_BLOCK_OFFSET = 24
_DEFAULT_DIMS = (1404, 1872)
_EQUIPMENT_DIMS: dict[str, tuple[int, int]] = {
    "N5": (1920, 2560),
    "A5X2": (1920, 2560),
}
_LANDSCAPE_ORIENTATIONS = frozenset({"1090", "1270"})
_TRANSPARENT_CODES = frozenset({0x62, 0x65, 0x66, 0xFF})
_HIGHLIGHT_FILL = colors.Color(0.98, 0.80, 0.08, alpha=0.32)

# Linear tag scanner over metadata blocks (fixed disjoint classes, CWE-1333 safe).
_TAG_RE = re.compile(rb"<([A-Z0-9_]+):([^>]*)>")
_PAGE_KEY_RE = re.compile(r"\APAGE([0-9]+)\Z")


def _build_rgba_lut() -> tuple[bytes, ...]:
    """Build 256-entry RGBA lookup table for Supernote ``RATTA_RLE`` pixels."""
    table: list[bytes] = []
    for code in range(256):
        if code in _TRANSPARENT_CODES:
            table.append(b"\x00\x00\x00\x00")
        elif code == 0x61:
            table.append(b"\x1e\x3a\x8a\xff")
        elif code in (0x63, 0x9D, 0xC9):
            table.append(b"\x1e\x3a\x8a\xbe")
        elif code in (0x64, 0x9E, 0xCA):
            table.append(b"\xfa\xcc\x15\x5f")
        else:
            alpha = max(0, min(255, 255 - code))
            table.append(bytes((0x1E, 0x3A, 0x8A, alpha)))
    return tuple(table)


_RGBA_LUT: tuple[bytes, ...] = _build_rgba_lut()


class SupernoteMarkError(ValueError):
    """Fail-closed error carrying a machine-stable reason token (zero PII)."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = str(reason or "invalid_mark")[:64]


class AnnotatedPage(NamedTuple):
    """One PDF page that carried active ``.mark`` ink or highlights."""

    page_number: int
    page_hash: str
    single_page_pdf: bytes


class MarkFlattenResult(NamedTuple):
    """Flattened full PDF plus per-page composited PDFs for contextual OCR."""

    flattened_pdf: bytes
    annotated_pages: tuple[AnnotatedPage, ...]


def _read_block(raw: bytes, offset: int) -> bytes:
    """Read a length-prefixed little-endian binary block at *offset* safely."""
    if offset <= 0 or offset + 4 > len(raw):
        raise SupernoteMarkError("corrupt_offset")
    length = int.from_bytes(raw[offset : offset + 4], "little")
    end = offset + 4 + length
    if length < 0 or end > len(raw):
        raise SupernoteMarkError("corrupt_offset")
    return raw[offset + 4 : end]


def _parse_tags(block: bytes) -> dict[str, str]:
    tags: dict[str, str] = {}
    for m in _TAG_RE.finditer(block):
        key = m.group(1).decode("ascii", errors="ignore")
        val = m.group(2).decode("utf-8", errors="replace")
        tags[key] = val
    return tags


def _parse_int(value: Optional[str]) -> int:
    try:
        return int(str(value or "").strip())
    except (TypeError, ValueError):
        return 0


def _png_chunk(tag: bytes, data: bytes) -> bytes:
    crc = zlib.crc32(tag + data) & 0xFFFFFFFF
    return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", crc)


def _decode_rle_to_rgba_png(
    rle_bytes: bytes,
    width: int,
    height: int,
) -> Optional[bytes]:
    """Stream-decode ``RATTA_RLE`` pixels into a transparent RGBA PNG.

    Returns ``None`` immediately when the layer contains zero visible ink
    pixels (e.g. an erased page still listed in the ``.mark`` footer).
    """
    expected = width * height
    if expected <= 0 or not rle_bytes:
        return None

    row_bytes = width * 4
    row_buf = bytearray(1 + row_bytes)  # leading PNG filter byte 0x00
    pos = 1
    comp = zlib.compressobj(1)
    idat_parts: list[bytes] = []
    total_px = 0
    ink_px = 0

    def _emit_run(cc: int, count: int) -> None:
        nonlocal pos, total_px, ink_px
        if count <= 0 or total_px >= expected:
            return
        remaining_cap = expected - total_px
        actual = count if count <= remaining_cap else remaining_cap
        total_px += actual
        if cc not in _TRANSPARENT_CODES:
            ink_px += actual
        px = _RGBA_LUT[cc]
        left = actual
        while left > 0:
            space_px = (1 + row_bytes - pos) // 4
            take = left if left <= space_px else space_px
            end = pos + take * 4
            row_buf[pos:end] = px * take
            pos = end
            left -= take
            if pos == 1 + row_bytes:
                compressed = comp.compress(row_buf)
                if compressed:
                    idat_parts.append(compressed)
                pos = 1

    i = 0
    n_bytes = len(rle_bytes)
    holder: Optional[tuple[int, int]] = None
    while i + 1 < n_bytes and total_px < expected:
        cc = rle_bytes[i]
        lc = rle_bytes[i + 1]
        i += 2
        if holder is not None:
            pcc, plc = holder
            holder = None
            if cc == pcc:
                run_len = 1 + lc + (((plc & 0x7F) + 1) << 7)
                _emit_run(cc, run_len)
            else:
                prev_len = ((plc & 0x7F) + 1) << 7
                _emit_run(pcc, prev_len)
                if lc == 0xFF:
                    _emit_run(cc, 16384)
                elif lc & 0x80:
                    holder = (cc, lc)
                else:
                    _emit_run(cc, lc + 1)
        else:
            if lc == 0xFF:
                _emit_run(cc, 16384)
            elif lc & 0x80:
                holder = (cc, lc)
            else:
                _emit_run(cc, lc + 1)

    if total_px < expected:
        tail_cc = holder[0] if holder is not None else 0x62
        _emit_run(tail_cc, expected - total_px)

    if ink_px == 0:
        return None

    tail_compressed = comp.flush()
    if tail_compressed:
        idat_parts.append(tail_compressed)
    ihdr = struct.pack(">IIBBBBB", width, height, 8, 6, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + _png_chunk(b"IHDR", ihdr)
        + _png_chunk(b"IDAT", b"".join(idat_parts))
        + _png_chunk(b"IEND", b"")
    )


def _extract_highlight_rects(block: bytes) -> list[tuple[float, float, float, float]]:
    """Extract normalized ``(x, y, w, h)`` rectangles from ``HIGHLIGHTINFO`` JSON if present."""
    if not block or not block.lstrip().startswith((b"[", b"{")):
        return []
    try:
        parsed: Any = json.loads(block.decode("utf-8", errors="replace"))
    except (ValueError, TypeError):
        return []
    items = parsed if isinstance(parsed, list) else [parsed]
    rects: list[tuple[float, float, float, float]] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        raw_rects = item.get("rects") or item.get("rect")
        candidates = (
            raw_rects
            if isinstance(raw_rects, list) and raw_rects and isinstance(raw_rects[0], (list, dict))
            else ([raw_rects] if isinstance(raw_rects, (list, dict)) else [])
        )
        for rc in candidates:
            if isinstance(rc, list) and len(rc) == 4:
                try:
                    x, y, w, h = (float(rc[0]), float(rc[1]), float(rc[2]), float(rc[3]))
                    if w > 0 and h > 0:
                        rects.append((x, y, w, h))
                except (TypeError, ValueError):
                    continue
            elif isinstance(rc, dict):
                try:
                    x = float(rc.get("left", rc.get("x", 0)))
                    y = float(rc.get("top", rc.get("y", 0)))
                    if "right" in rc and "bottom" in rc:
                        w = float(rc["right"]) - x
                        h = float(rc["bottom"]) - y
                    else:
                        w = float(rc.get("width", rc.get("w", 0)))
                        h = float(rc.get("height", rc.get("h", 0)))
                    if w > 0 and h > 0:
                        rects.append((x, y, w, h))
                except (TypeError, ValueError):
                    continue
    return rects


def _resolve_canvas_dims(mark_bytes: bytes, footer_tags: dict[str, str]) -> tuple[int, int]:
    """Resolve portrait pixel dimensions ``(width, height)`` from header or footer."""
    equip = footer_tags.get("APPLY_EQUIPMENT", "").strip().upper()
    if not equip and len(mark_bytes) > _HEADER_BLOCK_OFFSET + 4:
        try:
            header_block = _read_block(mark_bytes, _HEADER_BLOCK_OFFSET)
            header_tags = _parse_tags(header_block)
            equip = header_tags.get("APPLY_EQUIPMENT", "").strip().upper()
        except SupernoteMarkError:
            equip = ""
    if equip in _EQUIPMENT_DIMS:
        return _EQUIPMENT_DIMS[equip]
    return _DEFAULT_DIMS


def _build_overlay_pdf(
    *,
    w_pdf: float,
    h_pdf: float,
    w_sn: int,
    h_sn: int,
    layer_pngs: list[bytes],
    highlight_rects: list[tuple[float, float, float, float]],
) -> bytes:
    """Render transparent ``.mark`` layers onto a single PDF page sized ``(w_pdf, h_pdf)``."""
    px_to_pt = max(w_pdf / float(w_sn), h_pdf / float(h_sn))
    draw_w = float(w_sn) * px_to_pt
    draw_h = float(h_sn) * px_to_pt
    draw_x = (w_pdf - draw_w) / 2.0
    draw_y = (h_pdf - draw_h) / 2.0

    buf = io.BytesIO()
    can = rl_canvas.Canvas(buf, pagesize=(w_pdf, h_pdf), initialFontName=FONT)

    if highlight_rects:
        can.saveState()
        can.setFillColor(_HIGHLIGHT_FILL)
        for rx, ry, rw, rh in highlight_rects:
            px_x = draw_x + rx * px_to_pt
            px_w = rw * px_to_pt
            px_h = rh * px_to_pt
            px_y = draw_y + (float(h_sn) - ry - rh) * px_to_pt
            can.rect(px_x, px_y, px_w, px_h, stroke=0, fill=1)
        can.restoreState()

    for png in layer_pngs:
        can.drawImage(
            ImageReader(io.BytesIO(png)),
            draw_x,
            draw_y,
            width=draw_w,
            height=draw_h,
            mask="auto",
        )

    can.showPage()
    can.save()
    return buf.getvalue()


def flatten_pdf_with_mark(
    base_pdf_bytes: bytes,
    mark_bytes: bytes,
) -> Optional[MarkFlattenResult]:
    """Composite a Supernote ``.pdf.mark`` sidecar onto *base_pdf_bytes*.

    Returns ``None`` when the ``.mark`` file contains zero visible ink or
    highlight pages. Raises :class:`SupernoteMarkError` on corrupt inputs.
    """
    if not mark_bytes or len(mark_bytes) < 32:
        raise SupernoteMarkError("invalid_header")
    if len(mark_bytes) > MAX_MARK_BYTES:
        raise SupernoteMarkError("oversized_mark")
    if not mark_bytes.startswith(_MARK_PREFIX):
        raise SupernoteMarkError("invalid_header")

    footer_off = int.from_bytes(mark_bytes[-4:], "little")
    footer_block = _read_block(mark_bytes, footer_off)
    footer_tags = _parse_tags(footer_block)
    base_w_sn, base_h_sn = _resolve_canvas_dims(mark_bytes, footer_tags)

    try:
        base_reader = PdfReader(io.BytesIO(base_pdf_bytes))
        num_pages = len(base_reader.pages)
    except Exception:
        raise SupernoteMarkError("invalid_base_pdf") from None
    if num_pages <= 0:
        raise SupernoteMarkError("invalid_base_pdf")

    page_offsets: dict[int, int] = {}
    for key, val in footer_tags.items():
        m = _PAGE_KEY_RE.match(key)
        if not m:
            continue
        pno = int(m.group(1))
        poff = _parse_int(val)
        if 1 <= pno <= num_pages and poff > 0:
            page_offsets[pno] = poff

    if not page_offsets:
        return None

    full_writer = PdfWriter()
    annotated_pages: list[AnnotatedPage] = []

    for page_idx in range(num_pages):
        page_num = page_idx + 1
        page_obj = base_reader.pages[page_idx]
        poff = page_offsets.get(page_num)

        if poff is None or len(annotated_pages) >= MAX_ANNOTATED_PAGES:
            full_writer.add_page(page_obj)
            continue

        page_block = _read_block(mark_bytes, poff)
        page_tags = _parse_tags(page_block)

        orient = page_tags.get("ORIENTATION", "").strip()
        w_sn, h_sn = (
            (base_h_sn, base_w_sn)
            if orient in _LANDSCAPE_ORIENTATIONS
            else (base_w_sn, base_h_sn)
        )

        raw_seq = page_tags.get("LAYERSEQ", "MAINLAYER")
        layer_names = [
            name.strip()
            for name in raw_seq.split(",")
            if name.strip() and name.strip().upper() != "BGLAYER"
        ]
        if not layer_names:
            layer_names = ["MAINLAYER"]

        page_hasher = hashlib.sha256()
        layer_pngs: list[bytes] = []
        for lname in layer_names:
            loff = _parse_int(page_tags.get(lname))
            if loff <= 0:
                continue
            lblock = _read_block(mark_bytes, loff)
            ltags = _parse_tags(lblock)
            boff = _parse_int(ltags.get("LAYERBITMAP"))
            if boff <= 0:
                continue
            rle_bytes = _read_block(mark_bytes, boff)
            png = _decode_rle_to_rgba_png(rle_bytes, w_sn, h_sn)
            if png is not None:
                layer_pngs.append(png)
                page_hasher.update(lname.encode("ascii", errors="ignore"))
                page_hasher.update(rle_bytes)

        highlight_rects: list[tuple[float, float, float, float]] = []
        hl_off = _parse_int(page_tags.get("HIGHLIGHTINFO"))
        if hl_off > 0:
            hl_block = _read_block(mark_bytes, hl_off)
            highlight_rects = _extract_highlight_rects(hl_block)
            if highlight_rects:
                page_hasher.update(b"HL")
                page_hasher.update(hl_block)

        if not layer_pngs and not highlight_rects:
            full_writer.add_page(page_obj)
            continue

        w_pdf = float(page_obj.mediabox.width)
        h_pdf = float(page_obj.mediabox.height)
        if w_pdf <= 0 or h_pdf <= 0:
            full_writer.add_page(page_obj)
            continue

        overlay_pdf = _build_overlay_pdf(
            w_pdf=w_pdf,
            h_pdf=h_pdf,
            w_sn=w_sn,
            h_sn=h_sn,
            layer_pngs=layer_pngs,
            highlight_rects=highlight_rects,
        )
        overlay_reader = PdfReader(io.BytesIO(overlay_pdf))
        # pypdf >= 7.0 requires pages to be attached to a PdfWriter before merge_page().
        merged_page = full_writer.add_page(page_obj)
        merged_page.merge_page(overlay_reader.pages[0])

        single_writer = PdfWriter()
        single_writer.add_page(merged_page)
        single_buf = io.BytesIO()
        single_writer.write(single_buf)

        annotated_pages.append(
            AnnotatedPage(
                page_number=page_num,
                page_hash=page_hasher.hexdigest(),
                single_page_pdf=single_buf.getvalue(),
            )
        )

    if not annotated_pages:
        return None

    full_buf = io.BytesIO()
    full_writer.write(full_buf)
    return MarkFlattenResult(
        flattened_pdf=full_buf.getvalue(),
        annotated_pages=tuple(annotated_pages),
    )
