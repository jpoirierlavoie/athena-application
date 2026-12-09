"""Unit tests for utils/export_csv.py and utils/export_pdf.py — output-injection hardening."""

import sys
import os

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from utils.export_csv import export_csv, _format_value, _neutralize_formula
from utils.export_pdf import export_pdf, export_pdf_grouped


def _fmt(val, key="field", cents=None, hours=None):
    """Shortcut around _format_value with empty special-field sets."""
    return _format_value(val, key, "%Y-%m-%d", cents or set(), hours or set())


# ── CSV formula neutralization (_format_value) ────────────────────────────


def test_csv_equals_prefix_neutralized():
    assert _fmt('=HYPERLINK("http://evil")') == '\'=HYPERLINK("http://evil")'


def test_csv_plus_prefix_neutralized():
    assert _fmt("+1+1") == "'+1+1"


def test_csv_at_prefix_neutralized():
    assert _fmt("@SUM(1+1)") == "'@SUM(1+1)"


def test_csv_minus_prefix_neutralized():
    assert _fmt("-2+3") == "'-2+3"


def test_csv_tab_prefix_neutralized():
    assert _fmt("\t=1+1") == "'\t=1+1"


def test_csv_cr_prefix_neutralized():
    assert _fmt("\r=1+1") == "'\r=1+1"


def test_csv_negative_cents_not_prefixed():
    # Negative amounts rendered through cents_fields legitimately start
    # with '-' and must NOT receive the quote prefix.
    assert _fmt(-15000, key="amount", cents={"amount"}) == "-150.00"


def test_csv_negative_hours_not_prefixed():
    assert _fmt(-1.5, key="hours", hours={"hours"}) == "-1.5"


def test_csv_plain_string_untouched():
    assert _fmt("Tremblay c. Lavoie") == "Tremblay c. Lavoie"


def test_csv_list_with_formula_first_item_neutralized():
    assert _fmt(["=cmd|' /C calc'!A0", "ok"]) == "'=cmd|' /C calc'!A0, ok"


def test_neutralize_formula_passthrough():
    assert _neutralize_formula("Honoraires") == "Honoraires"



def test_export_csv_neutralizes_cell_but_not_amounts():
    rows = [{"description": '=HYPERLINK("http://evil")', "amount": -15000}]
    columns = [("description", "Description"), ("amount", "Montant")]
    resp = export_csv(rows, columns, cents_fields=["amount"])
    body = resp.get_data(as_text=True)
    assert "'=HYPERLINK" in body
    assert "-150.00" in body
    assert "'-150.00" not in body



def test_export_pdf_dangling_angle_bracket_does_not_raise():
    rows = [
        {"title": "Réunion c. <Gagnon le 5"},
        {"title": "Vigneault & Fils <inc>"},
    ]
    columns = [("title", "Titre", 1.0)]
    resp = export_pdf(rows, columns, title="Rapport", filename="test.pdf")
    assert resp.status_code == 200
    assert resp.mimetype == "application/pdf"
    assert resp.data.startswith(b"%PDF")


def test_export_pdf_grouped_dangling_angle_bracket_does_not_raise():
    groups = [
        ("Dossier <2025-001 & autres", [{"title": "Réunion c. <Gagnon le 5"}]),
    ]
    columns = [("title", "Titre", 1.0)]
    resp = export_pdf_grouped(groups, columns, title="Rapport", filename="test.pdf")
    assert resp.status_code == 200
    assert resp.mimetype == "application/pdf"
    assert resp.data.startswith(b"%PDF")


def _pdf_text(data: bytes) -> str:
    import io

    from pypdf import PdfReader

    return "\n".join(p.extract_text() or "" for p in PdfReader(io.BytesIO(data)).pages)


def test_a_lone_angle_bracket_in_the_title_or_subtitle_prints_as_typed():
    """A lone ``<`` survives sanitization and must be escaped before reportlab paragraph parsing."""
    rows = [{"title": "x"}]
    columns = [("title", "Titre", 1.0)]
    for build in (
        lambda **kw: export_pdf(rows, columns, filename="t.pdf", **kw),
        lambda **kw: export_pdf_grouped([("G", rows)], columns,
                                         filename="t.pdf", **kw),
    ):
        resp = build(title="Carte <client", subtitle="Client : A <B & C")
        assert resp.status_code == 200
        text = _pdf_text(resp.data)
        assert "Carte <client" in text
        assert "Client : A <B & C" in text

# Load vendored NotoSerif TTFs at import and verify BaseFont embedding (no Helvetica fallback).


def test_pdf_font_files_exist():
    from utils.export_pdf import _FONT_DIR

    assert (_FONT_DIR / "NotoSerif-Regular.ttf").is_file()
    assert (_FONT_DIR / "NotoSerif-Bold.ttf").is_file()


def test_export_pdf_embeds_noto_serif():
    rows = [{"title": "Tremblay c. Lavoie"}]
    columns = [("title", "Titre", 1.0)]
    resp = export_pdf(rows, columns, title="Rapport", filename="test.pdf")
    assert resp.status_code == 200
    # reportlab writes the (subset-prefixed) BaseFont name uncompressed.
    assert b"NotoSerif" in resp.data
    assert b"Helvetica" not in resp.data


def test_export_pdf_grouped_embeds_noto_serif():
    groups = [("Dossier 2025-001", [{"title": "Tremblay c. Lavoie"}])]
    columns = [("title", "Titre", 1.0)]
    resp = export_pdf_grouped(groups, columns, title="Rapport", filename="test.pdf")
    assert resp.status_code == 200
    assert b"NotoSerif" in resp.data
    assert b"Helvetica" not in resp.data


def test_export_pdf_french_typography_does_not_raise():
    rows = [{"title": "Éché ance — « Mtre Cœur d’Alène… » àçûï"}]
    columns = [("title", "Titre", 1.0)]
    resp = export_pdf(rows, columns, title="Rapport", filename="test.pdf")
    assert resp.status_code == 200
    assert resp.data.startswith(b"%PDF")
