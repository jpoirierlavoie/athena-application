"""Tests for utils/docx_fill.py — synthetic in-memory .docx fixtures only."""

import io
import os
import re
import sys
import zipfile

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from utils.docx_fill import (
    DocxFillError,
    extract_placeholders,
    fill_docx,
    validate_template,
)

_CONTENT_TYPES = (
    '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
    '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types"/>'
)

_W_NS = 'xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"'


def _para(text: str, ppr: str = "") -> str:
    ppr_xml = f"<w:pPr>{ppr}</w:pPr>" if ppr else ""
    return f"<w:p>{ppr_xml}<w:r><w:t>{text}</w:t></w:r></w:p>"


def _doc(*paragraphs: str) -> str:
    return (
        f'<?xml version="1.0"?><w:document {_W_NS}><w:body>'
        + "".join(paragraphs)
        + "</w:body></w:document>"
    )


def _hdr(*paragraphs: str) -> str:
    return (
        f'<?xml version="1.0"?><w:hdr {_W_NS}>' + "".join(paragraphs) + "</w:hdr>"
    )


def _tc(text: str, tcpr: str = "") -> str:
    """A table cell holding one paragraph (optional cell properties)."""
    tcpr_xml = f"<w:tcPr>{tcpr}</w:tcPr>" if tcpr else ""
    return f"<w:tc>{tcpr_xml}<w:p><w:r><w:t>{text}</w:t></w:r></w:p></w:tc>"


def _tr(*cells: str) -> str:
    return f"<w:tr>{''.join(cells)}</w:tr>"


def _tbl(*rows: str) -> str:
    return f"<w:tbl><w:tblPr/>{''.join(rows)}</w:tbl>"


def _make_docx(
    document_xml: str,
    headers: list[str] | None = None,
    footers: list[str] | None = None,
    extra: dict[str, bytes] | None = None,
    include_document: bool = True,
) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("[Content_Types].xml", _CONTENT_TYPES)
        if include_document:
            zf.writestr("word/document.xml", document_xml)
        for i, xml in enumerate(headers or [], start=1):
            zf.writestr(f"word/header{i}.xml", xml)
        for i, xml in enumerate(footers or [], start=1):
            zf.writestr(f"word/footer{i}.xml", xml)
        for name, data in (extra or {}).items():
            zf.writestr(name, data)
    return buf.getvalue()


def _document_xml(docx: bytes) -> str:
    with zipfile.ZipFile(io.BytesIO(docx)) as zf:
        return zf.read("word/document.xml").decode("utf-8")


# ── Scalar substitution ─────────────────────────────────────────────────

def test_scalar_substitution_accented_and_spaced():
    docx = _make_docx(_doc(
        _para("Réf : {{référence_interne}}"),
        _para("Ville : {{ ville_lettre }}"),
        _para("Civ : {{civilité}}"),
    ))
    out = _document_xml(fill_docx(docx, {
        "référence_interne": "2026-042",
        "ville_lettre": "Montréal",
        "civilité": "Maître",
    }))
    assert "Réf : 2026-042" in out
    assert "Ville : Montréal" in out
    assert "Civ : Maître" in out
    assert "{{" not in out


def test_unmapped_placeholder_left_untouched():
    docx = _make_docx(_doc(_para("{{connu}} et {{inconnu}}")))
    out = _document_xml(fill_docx(docx, {"connu": "X"}))
    assert "X et {{inconnu}}" in out


def test_single_newline_in_scalar_becomes_space():
    docx = _make_docx(_doc(_para("{{objet_lettre}}")))
    out = _document_xml(fill_docx(docx, {"objet_lettre": "ligne1\nligne2"}))
    assert "ligne1 ligne2" in out


def test_xml_escaping_control_chars_and_backslash_g():
    docx = _make_docx(_doc(_para("V: {{v}}")))
    out = _document_xml(fill_docx(docx, {"v": "A & B <w:evil> \\g<0> fin\x01\x02\tok"}))
    assert "A &amp; B &lt;w:evil&gt;" in out
    assert "\\g&lt;0&gt;" in out
    assert "\x01" not in out and "\x02" not in out
    assert "fin\tok" in out
    assert "<w:evil>" not in out

def test_every_character_xml_forbids_is_stripped():
    """XML-forbidden characters (U+FFFE, U+FFFF, surrogates) are stripped."""
    from defusedxml import ElementTree as ET
    from utils.docx_fill import _escape_xml

    docx = _make_docx(_doc(_para("V: {{v}}")))
    out = _document_xml(fill_docx(docx, {"v": "a\ufffeb\uffffc\ud800d"}))
    assert "V: abcd" in out
    # Every other character of the Basic Multilingual Plane is legal XML.
    every = "".join(chr(c) for c in range(0x10000))
    ET.fromstring(f"<w:t {_W_NS}>{_escape_xml(every)}</w:t>")


# ── Block expansion ─────────────────────────────────────────────────────

_NUM_PPR = '<w:numPr><w:ilvl w:val="0"/><w:numId w:val="7"/></w:numPr>'


def test_block_three_chunks_clone_paragraph_preserving_numbering():
    docx = _make_docx(_doc(_para("{{FAITS}}", ppr=_NUM_PPR)))
    value = "Premier fait.\n\nDeuxième fait.\n\nTroisième fait."
    out = _document_xml(fill_docx(docx, {"FAITS": value}))
    assert out.count('<w:numId w:val="7"/>') == 3
    assert out.index("Premier fait.") < out.index("Deuxième fait.") < out.index(
        "Troisième fait."
    )
    assert "{{FAITS}}" not in out


def test_block_in_second_paragraph_still_expands_no_count_1_regression():
    docx = _make_docx(_doc(
        _para("Paragraphe d'introduction sans champ."),
        _para("{{CONCLUSIONS}}", ppr=_NUM_PPR),
    ))
    out = _document_xml(fill_docx(docx, {"CONCLUSIONS": "Un.\n\nDeux."}))
    assert out.count('<w:numId w:val="7"/>') == 2
    assert "Un." in out and "Deux." in out
    assert "{{CONCLUSIONS}}" not in out


def test_block_crlf_and_whitespace_only_blank_lines():
    # Textareas submit \r\n; blank lines may carry stray spaces.
    docx = _make_docx(_doc(_para("{{CONTENU_LETTRE}}")))
    out = _document_xml(
        fill_docx(docx, {"CONTENU_LETTRE": "a\r\n \r\nb\r\n\r\n\r\nc"})
    )
    assert "a" in out and "b" in out and "c" in out
    assert out.count("<w:p>") == 3

def test_block_value_without_blank_line_fills_inline():
    docx = _make_docx(_doc(_para("{{FAITS}}", ppr=_NUM_PPR)))
    out = _document_xml(fill_docx(docx, {"FAITS": "Un seul paragraphe."}))
    assert out.count('<w:numId w:val="7"/>') == 1
    assert "Un seul paragraphe." in out


def test_self_closing_empty_paragraph_not_swallowed():
    # Word serializes blank paragraphs as self-closing <w:p .../>; never match as opening tag.
    empty = '<w:p w:rsidR="00A" w:rsidRDefault="00A"/>'
    docx = _make_docx(_doc(empty, _para("{{FAITS}}", ppr=_NUM_PPR)))
    out = _document_xml(fill_docx(docx, {"FAITS": "Un.\n\nDeux.\n\nTrois."}))
    assert out.count(empty) == 1
    assert out.count('<w:numId w:val="7"/>') == 3
    assert out.index("Un.") < out.index("Deux.") < out.index("Trois.")


def test_textbox_inner_block_placeholder_stays_well_formed():
    # Match innermost <w:p> inside <w:txbxContent> to keep XML balanced.
    from defusedxml import ElementTree as ET

    outer = (
        "<w:p><w:r><w:drawing><w:txbxContent>"
        "<w:p><w:r><w:t>{{CONTENU_LETTRE}}</w:t></w:r></w:p>"
        "</w:txbxContent></w:drawing></w:r></w:p>"
    )
    docx = _make_docx(_doc(outer))
    out = _document_xml(fill_docx(docx, {"CONTENU_LETTRE": "Alpha.\n\nBravo."}))
    ET.fromstring(out)
    assert "Alpha." in out and "Bravo." in out
    assert "{{CONTENU_LETTRE}}" not in out


def test_block_outside_matchable_paragraph_falls_back_inline():
    # Block placeholder sharing a paragraph with a text box falls back to inline joining.
    from defusedxml import ElementTree as ET

    outer = (
        "<w:p><w:r><w:drawing><w:txbxContent>"
        "<w:p><w:r><w:t>logo</w:t></w:r></w:p>"
        "</w:txbxContent></w:drawing></w:r>"
        "<w:r><w:t>{{FAITS}}</w:t></w:r></w:p>"
    )
    docx = _make_docx(_doc(outer))
    out = _document_xml(fill_docx(docx, {"FAITS": "Un.\n\nDeux."}))
    ET.fromstring(out)
    assert "{{FAITS}}" not in out
    assert "Un. Deux." in out


def test_quotes_escaped_in_values():
    docx = _make_docx(_doc(_para("V: {{v}}")))
    out = _document_xml(fill_docx(docx, {"v": 'dit "bonjour" à l\'avocat'}))
    assert "&quot;bonjour&quot;" in out
    assert "&#39;avocat" in out
    assert '"bonjour"' not in out


# ── Run normalization: repeated + Word-fragmented placeholders ───────────

def test_repeated_field_all_occurrences_filled():
    docx = _make_docx(_doc(
        _para("Devant le {{tribunal}}"),
        _para("au {{tribunal}}"),
        _para("le {{tribunal}} siégeant"),
    ))
    out = _document_xml(fill_docx(docx, {"tribunal": "Cour supérieure"}))
    assert out.count("Cour supérieure") == 3
    assert "{{tribunal}}" not in out

def test_partial_split_repeat_last_clean_still_fills_all():
    split = ("<w:p><w:r><w:t>{{</w:t></w:r>"
             "<w:r><w:t>tribunal}}</w:t></w:r></w:p>")
    docx = _make_docx(_doc(split, split, _para("{{tribunal}}")))
    out = _document_xml(fill_docx(docx, {"tribunal": "CS"}))
    assert out.count("CS") == 3
    assert "{{" not in out

def test_proof_err_split_is_healed_and_filled():
    body = ('<w:p><w:r><w:t>{{</w:t></w:r>'
            '<w:proofErr w:type="spellStart"/><w:r><w:t>tribunal}}</w:t></w:r>'
            '<w:proofErr w:type="spellEnd"/></w:p>')
    docx = _make_docx(_doc(body))
    assert validate_template(docx).split_run_suspects == []
    out = _document_xml(fill_docx(docx, {"tribunal": "CS"}))
    assert "CS" in out and "{{" not in out
    assert "proofErr" not in out

def test_format_split_placeholder_heals_and_fills():
    body = ('<w:p><w:r><w:rPr><w:b/></w:rPr><w:t>{{</w:t></w:r>'
            '<w:r><w:t>tribunal}}</w:t></w:r></w:p>')
    docx = _make_docx(_doc(body))
    assert validate_template(docx).split_run_suspects == []
    out = _document_xml(fill_docx(docx, {"tribunal": "CS"}))
    assert "CS" in out and "{{" not in out

def test_dotted_name_language_split_heals_and_fills():
    body = (
        "<w:p>"
        '<w:r><w:rPr><w:lang w:val="fr-CA"/></w:rPr><w:t>{{dossier.</w:t></w:r>'
        '<w:r><w:rPr><w:lang w:val="en-US"/></w:rPr><w:t>defendeur}}</w:t></w:r>'
        "</w:p>"
    )
    docx = _make_docx(_doc(body))
    assert validate_template(docx).split_run_suspects == []
    out = _document_xml(fill_docx(docx, {"dossier.defendeur": "Marc Lavoie"}))
    assert "Marc Lavoie" in out
    assert "{{dossier." not in out and "defendeur}}" not in out

def test_three_way_format_split_heals():
    body = (
        "<w:p>"
        "<w:r><w:rPr><w:b/></w:rPr><w:t>{{</w:t></w:r>"
        "<w:r><w:rPr><w:i/></w:rPr><w:t>dossier.</w:t></w:r>"
        "<w:r><w:t>defendeur}}</w:t></w:r>"
        "</w:p>"
    )
    docx = _make_docx(_doc(body))
    assert validate_template(docx).split_run_suspects == []
    out = _document_xml(fill_docx(docx, {"dossier.defendeur": "X"}))
    assert "X" in out and "{{" not in out


def test_split_between_opening_braces_heals():
    # Word split BETWEEN the two opening braces: "{" | "{district}}".
    body = ('<w:p><w:r><w:rPr><w:b/></w:rPr><w:t>{</w:t></w:r>'
            '<w:r><w:t>{district}}</w:t></w:r></w:p>')
    docx = _make_docx(_doc(body))
    assert validate_template(docx).split_run_suspects == []
    out = _document_xml(fill_docx(docx, {"district": "Montréal"}))
    assert "Montréal" in out

def test_run_attribute_split_heals():
    body = (
        "<w:p>"
        '<w:r w:rsidR="00AB12"><w:rPr><w:lang w:val="fr-CA"/></w:rPr><w:t>{{dossier.</w:t></w:r>'
        '<w:r w:rsidR="00CD34"><w:rPr><w:lang w:val="en-US"/></w:rPr><w:t>defendeur}}</w:t></w:r>'
        "</w:p>"
    )
    docx = _make_docx(_doc(body))
    assert validate_template(docx).split_run_suspects == []
    out = _document_xml(fill_docx(docx, {"dossier.defendeur": "Marc Lavoie"}))
    assert "Marc Lavoie" in out


def test_bridge_does_not_merge_unrelated_formatted_runs():
    # Differently formatted runs without a placeholder stay distinct.
    body = ('<w:p><w:r><w:rPr><w:b/></w:rPr><w:t>Gras</w:t></w:r>'
            '<w:r><w:t> et normal</w:t></w:r></w:p>')
    docx = _make_docx(_doc(body))
    out = _document_xml(fill_docx(docx, {}))
    # The bold run keeps its own formatting (not flattened into the next).
    assert "<w:rPr><w:b/></w:rPr><w:t>Gras</w:t>" in out


def test_normalization_preserves_non_text_runs():
    # A run holding <w:br/> (not a plain <w:t>) must never be merged away.
    body = ('<w:p><w:r><w:t>{{</w:t></w:r><w:r><w:br/></w:r>'
            '<w:r><w:t>tribunal}}</w:t></w:r></w:p>')
    docx = _make_docx(_doc(body))
    out = _document_xml(fill_docx(docx, {"tribunal": "CS"}))
    assert "<w:br/>" in out


def test_per_occurrence_split_detection_not_masked_by_clean_copy():
    clean = _para("{{tribunal}} en clair")
    split = ('<w:p><w:r><w:t>{{</w:t></w:r><w:r><w:br/></w:r>'
             '<w:r><w:t>tribunal}}</w:t></w:r></w:p>')
    docx = _make_docx(_doc(clean, split))
    assert validate_template(docx).split_run_suspects == ["tribunal"]

# ── Headers / footers ───────────────────────────────────────────────────

def test_header_and_footer_placeholders_filled():
    docx = _make_docx(
        _doc(_para("corps {{x}}")),
        headers=[_hdr(_para("En-tête : {{cabinet.nom}}"))],
        footers=[_hdr(_para("Pied : {{date.aujourdhui_iso}}"))],
    )
    filled = fill_docx(docx, {
        "x": "B",
        "cabinet.nom": "Me Jason Poirier Lavoie",
        "date.aujourdhui_iso": "2026-07-07",
    })
    with zipfile.ZipFile(io.BytesIO(filled)) as zf:
        assert "Me Jason Poirier Lavoie" in zf.read("word/header1.xml").decode()
        assert "2026-07-07" in zf.read("word/footer1.xml").decode()


# ── Extraction & split-run detection ────────────────────────────────────

def test_extract_placeholders_document_order_distinct():
    docx = _make_docx(
        _doc(_para("{{beta}} puis {{alpha}} puis {{beta}}")),
        headers=[_hdr(_para("{{gamma}}"))],
    )
    assert extract_placeholders(docx) == ["beta", "alpha", "gamma"]


def test_split_run_detection_flags_fragmented_and_passes_clean():
    # Structural split — a <w:br/> inside the braces can't be bridged.
    fragmented = (
        "<w:p><w:r><w:t>{{dis</w:t></w:r><w:r><w:br/></w:r>"
        "<w:r><w:t>trict}}</w:t></w:r></w:p>"
    )
    clean = _para("{{tribunal}}")
    docx = _make_docx(_doc(fragmented, clean))
    result = validate_template(docx)
    assert result.errors == []
    assert set(result.placeholders) == {"district", "tribunal"}
    assert result.split_run_suspects == ["district"]


def test_split_run_detected_per_target_not_globally():
    # A name typed cleanly in the body must not mask an UNHEALABLE
    # fragmented copy in a header (a <w:br/> between the halves can't be
    # bridged — so it stays a genuine suspect).
    fragmented_header = _hdr(
        '<w:p><w:r><w:t>{{dis</w:t></w:r><w:r><w:br/></w:r>'
        '<w:r><w:t>trict}}</w:t></w:r></w:p>'
    )
    docx = _make_docx(_doc(_para("{{district}}")), headers=[fragmented_header])
    result = validate_template(docx)
    assert result.errors == []
    assert result.split_run_suspects == ["district"]


def test_validate_clean_template_no_suspects():
    docx = _make_docx(_doc(_para("{{a}}"), _para("{{B_LOC}}")))
    result = validate_template(docx)
    assert result.errors == []
    assert result.split_run_suspects == []
    assert result.placeholders == ["a", "B_LOC"]


# ── Zip safety ──────────────────────────────────────────────────────────

def test_not_a_zip_rejected():
    result = validate_template(b"ceci n'est pas un docx")
    assert result.errors
    with pytest.raises(DocxFillError):
        fill_docx(b"ceci n'est pas un docx", {})


def test_missing_document_xml_rejected():
    docx = _make_docx("", include_document=False)
    result = validate_template(docx)
    assert any("word/document.xml" in e for e in result.errors)


def test_dotdot_entry_name_rejected():
    docx = _make_docx(_doc(_para("ok")), extra={"word/../../evil.txt": b"x"})
    result = validate_template(docx)
    assert any("interdit" in e for e in result.errors)


def test_oversized_compressed_template_rejected(monkeypatch):
    monkeypatch.setattr("utils.docx_fill.MAX_COMPRESSED_BYTES", 64)
    docx = _make_docx(_doc(_para("beaucoup de texte " * 50)))
    result = validate_template(docx)
    assert any("10 Mo" in e for e in result.errors)


def test_oversized_xml_target_rejected(monkeypatch):
    monkeypatch.setattr("utils.docx_fill.MAX_SINGLE_XML_BYTES", 32)
    docx = _make_docx(_doc(_para("un contenu qui dépasse trente-deux octets")))
    result = validate_template(docx)
    assert any("volumineuse" in e for e in result.errors)
    with pytest.raises(DocxFillError):
        fill_docx(docx, {})


def test_total_decompressed_cap(monkeypatch):
    monkeypatch.setattr("utils.docx_fill.MAX_TOTAL_DECOMPRESSED_BYTES", 128)
    docx = _make_docx(_doc(_para("x")), extra={"word/media/big.bin": b"0" * 200})
    result = validate_template(docx)
    assert any("décompressé" in e for e in result.errors)


def test_entry_count_cap(monkeypatch):
    monkeypatch.setattr("utils.docx_fill.MAX_ENTRY_COUNT", 3)
    docx = _make_docx(_doc(_para("x")), extra={"a.txt": b"1", "b.txt": b"2"})
    result = validate_template(docx)
    assert any("entrées" in e for e in result.errors)


# ── Pass-through integrity ──────────────────────────────────────────────

def test_non_target_entries_byte_identical_after_fill():
    png = bytes(range(256)) * 4
    styles = b'<?xml version="1.0"?><w:styles/>'
    docx = _make_docx(
        _doc(_para("{{x}}")),
        extra={"word/media/image1.png": png, "word/styles.xml": styles},
    )
    filled = fill_docx(docx, {"x": "rempli"})
    with zipfile.ZipFile(io.BytesIO(filled)) as zf:
        assert zf.read("word/media/image1.png") == png
        assert zf.read("word/styles.xml") == styles
        assert zf.read("[Content_Types].xml") == _CONTENT_TYPES.encode()
        original_order = zipfile.ZipFile(io.BytesIO(docx)).namelist()
        assert zf.namelist() == original_order

def test_filled_document_is_valid_zip_with_deflate():
    docx = _make_docx(_doc(_para("{{x}}")))
    filled = fill_docx(docx, {"x": "ok"})
    assert filled.startswith(b"PK\x03\x04")
    with zipfile.ZipFile(io.BytesIO(filled)) as zf:
        assert zf.testzip() is None


# ── Repeating table rows ────────────────────────────────────────────────

_CELL_BORDER = '<w:tcBorders><w:top w:val="single"/></w:tcBorders>'


def test_repeating_rows_clone_tr_preserving_cell_formatting():
    data_row = _tr(
        _tc("{{#ligne_honoraire}}{{h.date}}", tcpr=_CELL_BORDER),
        _tc("{{h.description}}"),
        _tc("{{h.temps}}"),
    )
    header = _tr(_tc("Date"), _tc("Description"), _tc("Temps"))
    docx = _make_docx(_doc(_tbl(header, data_row)))
    rows = {"ligne_honoraire": [
        {"h.date": "1er mai 2026", "h.description": "Recherche", "h.temps": "2,50"},
        {"h.date": "2 mai 2026", "h.description": "Rédaction", "h.temps": "1,00"},
        {"h.date": "3 mai 2026", "h.description": "Appel", "h.temps": "0,50"},
    ]}
    out = _document_xml(fill_docx(docx, {}, rows_by_region=rows))
    from defusedxml import ElementTree as ET
    ET.fromstring(out)
    assert out.count("<w:tr>") == 4
    assert "1er mai 2026" in out and "Rédaction" in out and "0,50" in out
    assert "{{#ligne_honoraire}}" not in out and "{{h.date}}" not in out
    # Cell formatting (borders) preserved in each clone (once per data row).
    assert out.count("<w:tcBorders>") == 3
    assert out.index("Recherche") < out.index("Rédaction") < out.index("Appel")


def test_two_regions_both_expand_no_count_1():
    r1 = _tr(_tc("{{#ligne_honoraire}}{{h.description}}"))
    r2 = _tr(_tc("{{#ligne_debours_tx}}{{d.description}}"))
    docx = _make_docx(_doc(_tbl(r1), _tbl(r2)))
    rows = {
        "ligne_honoraire": [{"h.description": "A"}, {"h.description": "B"}],
        "ligne_debours_tx": [
            {"d.description": "X"}, {"d.description": "Y"}, {"d.description": "Z"}
        ],
    }
    out = _document_xml(fill_docx(docx, {}, rows_by_region=rows))
    assert out.count("<w:tr>") == 5
    assert "{{#" not in out


def test_empty_region_collapses_to_nothing():
    data_row = _tr(_tc("{{#ligne_debours_ntx}}{{d.description}}"))
    docx = _make_docx(_doc(_tbl(_tr(_tc("Entête")), data_row)))
    out = _document_xml(fill_docx(docx, {}, rows_by_region={"ligne_debours_ntx": []}))
    assert out.count("<w:tr>") == 1
    assert "{{#ligne_debours_ntx}}" not in out and "{{d.description}}" not in out


def test_row_scoped_field_escaping_and_backslash():
    data_row = _tr(_tc("{{#ligne_honoraire}}{{h.description}}"))
    docx = _make_docx(_doc(_tbl(data_row)))
    rows = {"ligne_honoraire": [{"h.description": "A & B <x> \\g<0>"}]}
    out = _document_xml(fill_docx(docx, {}, rows_by_region=rows))
    assert "A &amp; B &lt;x&gt;" in out
    assert "\\g&lt;0&gt;" in out
    assert "<x>" not in out


# ── Conditional regions ─────────────────────────────────────────────────

def test_conditional_true_keeps_content_strips_markers():
    from defusedxml import ElementTree as ET
    docx = _make_docx(_doc(
        _para("{{?si_honoraires}}"),
        _tbl(_tr(_tc("Honoraires professionnels"))),
        _para("{{/si_honoraires}}"),
    ))
    out = _document_xml(fill_docx(docx, {}, conditions={"si_honoraires": True}))
    ET.fromstring(out)
    assert "Honoraires professionnels" in out
    assert "{{?si_honoraires}}" not in out and "{{/si_honoraires}}" not in out


def test_conditional_true_removes_empty_marker_paragraphs_no_blank_line():
    # Marker-only paragraphs are removed completely so kept sections leave no blank line.
    from defusedxml import ElementTree as ET
    docx = _make_docx(_doc(
        _para("Avant"),
        _para("{{?si_honoraires}}"),
        _tbl(_tr(_tc("Honoraires"))),
        _para("{{/si_honoraires}}"),
        _para("Après"),
    ))
    out = _document_xml(fill_docx(docx, {}, conditions={"si_honoraires": True}))
    ET.fromstring(out)
    assert "Honoraires" in out and "Avant" in out and "Après" in out
    assert out.count("<w:p>") == 3
    assert "{{?" not in out and "{{/" not in out

def test_conditional_marker_paragraph_with_other_text_is_kept():
    # Marker sharing a paragraph with text strips only the marker.
    docx = _make_docx(_doc(
        _para("Détail {{?si_honoraires}}important"),
        _para("corps"),
        _para("fin {{/si_honoraires}} suite"),
    ))
    out = _document_xml(fill_docx(docx, {}, conditions={"si_honoraires": True}))
    assert "Détail important" in out and "corps" in out
    assert "fin" in out and "suite" in out
    assert "{{?si_honoraires}}" not in out and "{{/si_honoraires}}" not in out
    assert out.count("<w:p>") == 3


def test_adjacent_tables_after_conditional_get_minimal_separator():
    # Insert minimal (~1pt) separator so Word does not merge adjacent kept tables.
    from defusedxml import ElementTree as ET
    docx = _make_docx(_doc(
        _para("{{?si_honoraires}}"), _tbl(_tr(_tc("HON"))), _para("{{/si_honoraires}}"),
        _para("{{?si_debours_tx}}"), _tbl(_tr(_tc("TX"))), _para("{{/si_debours_tx}}"),
    ))
    out = _document_xml(fill_docx(
        docx, {}, conditions={"si_honoraires": True, "si_debours_tx": True}))
    ET.fromstring(out)
    assert "HON" in out and "TX" in out
    assert "</w:tbl><w:tbl>" not in out
    assert 'w:line="20"' in out


def test_conditional_false_removes_whole_span():
    from defusedxml import ElementTree as ET
    docx = _make_docx(_doc(
        _para("Avant"),
        _para("{{?si_debours_ntx}}"),
        _tbl(_tr(_tc("Débours non assujettis"))),
        _para("{{/si_debours_ntx}}"),
        _para("Après"),
    ))
    out = _document_xml(fill_docx(docx, {}, conditions={"si_debours_ntx": False}))
    ET.fromstring(out)
    assert "Débours non assujettis" not in out
    assert "Avant" in out and "Après" in out
    assert "{{?" not in out and "{{/" not in out


def test_conditional_false_does_not_swallow_preceding_blank_paragraph():
    """Self-closing <w:p .../> blank paragraphs before a false conditional survive removal."""
    from defusedxml import ElementTree as ET

    docx = _make_docx(_doc(
        _para("Avant"),
        '<w:p w:rsidR="00A1B2"/>',
        _para("{{?si_debours_ntx}}"),
        _tbl(_tr(_tc("Débours non assujettis"))),
        _para("{{/si_debours_ntx}}"),
        _para("Après"),
    ))
    out = _document_xml(fill_docx(docx, {}, conditions={"si_debours_ntx": False}))
    ET.fromstring(out)
    assert "Débours non assujettis" not in out
    assert 'w:rsidR="00A1B2"' in out
    assert "Avant" in out and "Après" in out


def test_conditional_span_re_is_redos_safe():
    """Linearity guard (CWE-1333) for false-condition span removal."""
    import time

    docx = _make_docx(_doc(
        "<w:p>{{?si_debours_ntx}}</w:p>" * 20_000,
        _para("{{/si_debours_ntx}}"),
    ))
    start = time.perf_counter()
    fill_docx(docx, {}, conditions={"si_debours_ntx": False})
    elapsed = time.perf_counter() - start
    assert elapsed < 2.0, f"condition span took {elapsed:.2f}s — quadratic again?"


def test_unbalanced_condition_raises():
    docx = _make_docx(_doc(_para("{{?si_honoraires}}"), _tbl(_tr(_tc("x")))))
    with pytest.raises(DocxFillError):
        fill_docx(docx, {}, conditions={"si_honoraires": True})


def test_false_conditional_wrapping_table_skips_row_expansion():
    # Conditionals run before rows so removed tables expand no rows.
    from defusedxml import ElementTree as ET
    docx = _make_docx(_doc(
        _para("{{?si_debours_tx}}"),
        _tbl(_tr(_tc("{{#ligne_debours_tx}}{{d.description}}"))),
        _para("{{/si_debours_tx}}"),
    ))
    out = _document_xml(fill_docx(
        docx, {},
        rows_by_region={"ligne_debours_tx": [{"d.description": "NE DOIT PAS PARAÎTRE"}]},
        conditions={"si_debours_tx": False},
    ))
    ET.fromstring(out)
    assert "NE DOIT PAS PARAÎTRE" not in out
    assert "{{#ligne_debours_tx}}" not in out
    assert "<w:tbl>" not in out

def test_phase_h_callers_unaffected_without_extras():
    docx = _make_docx(_doc(_para("{{x}} et {{#pasunregion}} littéral")))
    out = _document_xml(fill_docx(docx, {"x": "rempli"}))
    assert "rempli" in out
    # A region marker with no rows_by_region is left untouched.
    assert "{{#pasunregion}}" in out


# ── Marker split-run detection ──────────────────────────────────────────

def test_structural_split_of_region_marker_flagged():
    # A <w:br/> inside {{#ligne_honoraire}} can't be bridged → suspect.
    split = ("<w:tr><w:tc><w:p><w:r><w:t>{{#ligne</w:t></w:r>"
             "<w:r><w:br/></w:r><w:r><w:t>_honoraire}}</w:t></w:r></w:p></w:tc></w:tr>")
    docx = _make_docx(_doc(_tbl(split)))
    result = validate_template(docx)
    assert "#ligne_honoraire" in result.split_run_suspects


def test_clean_markers_not_flagged():
    docx = _make_docx(_doc(
        _para("{{?si_honoraires}}"),
        _tbl(_tr(_tc("{{#ligne_honoraire}}{{h.date}}"))),
        _para("{{/si_honoraires}}"),
    ))
    result = validate_template(docx)
    assert result.split_run_suspects == []
    assert result.errors == []


def test_xml_tag_re_is_redos_safe_and_equivalent():
    """Tag-stripping regex excludes < from body to remain linear (CWE-1333 / py/polynomial-redos)."""
    import time

    from utils.docx_fill import _XML_TAG_RE

    # Well-formed XML: identical to the historical ``<[^>]+>`` behavior.
    assert _XML_TAG_RE.sub("", "<w:p><w:t>Bonjour</w:t></w:p>") == "Bonjour"
    assert _XML_TAG_RE.sub("", "plain text") == "plain text"

    assert _XML_TAG_RE.sub("", "<a<b>") == "<a"

    pathological = "<" * 100_000
    start = time.perf_counter()
    result = _XML_TAG_RE.sub("", pathological)
    elapsed = time.perf_counter() - start
    assert result == pathological
    assert elapsed < 2.0, f"tag strip took {elapsed:.2f}s — regex may be quadratic again"

# ── Run normalization: linearity (CWE-1333) and chain fold ───────────────


def test_proof_err_re_is_redos_safe_and_equivalent():
    """Paired proofErr pattern uses [^<]* instead of .*? under DOTALL for linearity and correctness."""
    import re as _re
    import time

    from utils.docx_fill import _PROOF_ERR_RE

    assert _PROOF_ERR_RE.sub("", '<w:proofErr w:type="spellStart"/>x') == "x"
    assert _PROOF_ERR_RE.sub("", '<w:proofErr w:type="x"></w:proofErr>y') == "y"
    assert _PROOF_ERR_RE.sub("", "<w:proofErr a>bruit</w:proofErr>z") == "z"

    inner = "<w:proofErr a><w:r><w:t>{{tribunal}}</w:t></w:r></w:proofErr>"
    assert _PROOF_ERR_RE.sub("", inner) == inner
    # An unclosed opening is left in place (and costs O(1) to reject).
    assert _PROOF_ERR_RE.sub("", "<w:proofErr a>") == "<w:proofErr a>"

    # No `.` and no DOTALL: Word XML is often minified onto single lines.
    assert "." not in _PROOF_ERR_RE.pattern
    assert not _PROOF_ERR_RE.flags & _re.DOTALL

    pathological = "<w:proofErr x>" * 40_000
    start = time.perf_counter()
    assert _PROOF_ERR_RE.sub("", pathological) == pathological
    elapsed = time.perf_counter() - start
    assert elapsed < 2.0, f"proofErr strip took {elapsed:.2f}s — quadratic again?"

def test_proof_err_paired_marker_preserves_inner_runs_and_fills():
    from defusedxml import ElementTree as ET

    body = ('<w:p><w:proofErr w:type="spellStart">'
            '<w:r><w:t>{{tribunal}}</w:t></w:r>'
            '</w:proofErr></w:p>')
    docx = _make_docx(_doc(body))
    result = validate_template(docx)
    assert result.errors == []
    assert result.placeholders == ["tribunal"]
    assert result.split_run_suspects == []
    out = _document_xml(fill_docx(docx, {"tribunal": "CS"}))
    assert "CS" in out and "{{" not in out
    ET.fromstring(out)


def test_run_chain_unit_is_redos_safe_and_equivalent():
    """Tempered rPr body prevents rescanning to end-of-string on unclosed <w:rPr>."""
    import re as _re
    import time

    from utils.docx_fill import _RUN_CHAIN_RE, _TEXT_RUN_RE

    run = ('<w:r w:rsidR="00A"><w:rPr><w:rFonts w:ascii="Arial"/>'
           '<w:lang w:val="fr-CA"/></w:rPr><w:t>{{a</w:t></w:r>')
    m = _TEXT_RUN_RE.match(run)
    assert m is not None
    assert m.group("t") == "{{a"
    assert "<w:lang" in m.group("rpr")
    # <w:rPr> is never confused with <w:rFonts>/<w:rStyle>.
    assert _TEXT_RUN_RE.match("<w:r><w:rFonts/><w:t>x</w:t></w:r>") is None
    # A single run is not a chain (`{2,}`), so it is never even visited.
    assert _RUN_CHAIN_RE.search("<w:r><w:t>x</w:t></w:r>") is None

    assert "." not in _TEXT_RUN_RE.pattern
    assert not _TEXT_RUN_RE.flags & _re.DOTALL
    assert not _RUN_CHAIN_RE.flags & _re.DOTALL

    pathological = "<w:r><w:rPr>" * 40_000
    start = time.perf_counter()
    _RUN_CHAIN_RE.sub("", pathological)
    elapsed = time.perf_counter() - start
    assert elapsed < 2.0, f"chain scan took {elapsed:.2f}s — quadratic again?"


def test_odd_aligned_split_heals():
    """Single-pass fold flushes a refused bold run and promotes the second run as accumulator."""
    from defusedxml import ElementTree as ET

    body = ('<w:p><w:r><w:rPr><w:b/></w:rPr><w:t>Devant le </w:t></w:r>'
            '<w:r><w:t>{{trib</w:t></w:r>'
            '<w:r><w:rPr><w:i/></w:rPr><w:t>unal}}</w:t></w:r></w:p>')
    docx = _make_docx(_doc(body))
    result = validate_template(docx)
    assert result.placeholders == ["tribunal"]
    assert result.split_run_suspects == []
    out = _document_xml(fill_docx(docx, {"tribunal": "CS"}))
    assert "CS" in out and "{{" not in out
    assert "<w:rPr><w:b/></w:rPr><w:t>Devant le </w:t>" in out
    ET.fromstring(out)

def test_unmerged_runs_are_byte_identical():
    """Unmerged runs are emitted verbatim (no stray xml:space or dropped w:rsidR)."""
    from utils.docx_fill import _normalize_runs

    chain = ('<w:r w:rsidR="00A"><w:rPr><w:b/></w:rPr><w:t>Gras</w:t></w:r>'
             '<w:r><w:rPr><w:i/></w:rPr><w:t>Italique</w:t></w:r>')
    assert _normalize_runs(f"<w:p>{chain}</w:p>") == f"<w:p>{chain}</w:p>"


def test_normalize_runs_single_pass_on_deep_chains():
    """Run normalization folds uniform and alternating-rPr chains in a single pass."""
    import time

    from utils.docx_fill import _XML_TAG_RE, _normalize_runs

    uniform = '<w:r><w:rPr><w:b/></w:rPr><w:t>x</w:t></w:r>' * 4096
    name = "destinataire.nom_complet_avec_civilite"
    token = f"{{{{{name}}}}}"
    per_char = "".join(
        f'<w:r><w:rPr><w:lang w:val="fr-{i:03d}"/></w:rPr><w:t>{c}</w:t></w:r>'
        for i, c in enumerate(token)
    )
    start = time.perf_counter()
    out_uniform = _normalize_runs(f"<w:p>{uniform}</w:p>")
    out_split = _normalize_runs(f"<w:p>{per_char}</w:p>")
    elapsed = time.perf_counter() - start
    assert elapsed < 2.0, f"normalization took {elapsed:.2f}s — loop regression?"
    assert out_uniform.count("<w:r>") == 1
    assert "x" * 4096 in out_uniform
    assert token in _XML_TAG_RE.sub("", out_split)

# ── Rich values (markdown → formatted content, note printing) ────────────


def _rich_docx(host_para: str, **kwargs) -> bytes:
    return _make_docx(_doc(
        _para("Intro avant la note."),
        host_para,
        _para("Conclusion après la note."),
    ), **kwargs)


def test_rich_solo_host_replaced_with_seed_inheritance():
    host = (
        '<w:p><w:pPr><w:jc w:val="both"/></w:pPr>'
        '<w:r><w:rPr><w:rFonts w:ascii="Garamond"/><w:sz w:val="24"/></w:rPr>'
        "<w:t>{{note.contenu}}</w:t></w:r></w:p>"
    )
    out = fill_docx(
        _rich_docx(host), {},
        rich_values={"note.contenu": "# Titre\n\nTexte **gras**."},
    )
    xml = _document_xml(out)
    assert "{{note.contenu}}" not in xml
    assert '<w:sz w:val="38"/>' in xml
    assert '<w:jc w:val="both"/>' in xml
    assert 'w:ascii="Garamond"' in xml
    assert "<w:b/>" in xml
    assert "Intro avant la note." in xml
    assert "Conclusion après la note." in xml


def test_rich_shared_paragraph_demotes_to_plain_fill():
    docx = _make_docx(_doc(_para("Contenu : {{note.contenu}}")))
    out = fill_docx(
        docx, {}, rich_values={"note.contenu": "ligne\n\n**gras** encore"}
    )
    xml = _document_xml(out)
    assert "{{note.contenu}}" not in xml
    assert "**gras** encore" in xml
    assert xml.count("Contenu :") == 2

def test_rich_sectpr_host_demoted_and_section_break_preserved():
    host = (
        '<w:p><w:pPr><w:sectPr><w:pgSz w:w="12240" w:h="15840"/></w:sectPr>'
        "</w:pPr><w:r><w:t>{{note.contenu}}</w:t></w:r></w:p>"
    )
    out = fill_docx(_rich_docx(host), {}, rich_values={"note.contenu": "texte"})
    xml = _document_xml(out)
    assert "<w:sectPr>" in xml
    assert "{{note.contenu}}" not in xml
    assert "texte" in xml


def test_rich_textbox_inner_host_replaced_in_place():
    host = (
        "<w:p><w:r><w:pict><w:txbxContent>"
        "<w:p><w:r><w:t>{{note.contenu}}</w:t></w:r></w:p>"
        "</w:txbxContent></w:pict></w:r></w:p>"
    )
    # _PARAGRAPH_RE matches innermost <w:p>, so txbxContent paragraph is a valid solo host.
    out = fill_docx(_rich_docx(host), {}, rich_values={"note.contenu": "texte"})
    xml = _document_xml(out)
    assert "{{note.contenu}}" not in xml
    assert "texte" in xml


def test_rich_header_occurrence_left_verbatim():
    docx = _make_docx(
        _doc(_para("{{note.contenu}}")),
        headers=[_hdr(_para("{{note.contenu}}"))],
    )
    out = fill_docx(docx, {}, rich_values={"note.contenu": "corps"})
    xml = _document_xml(out)
    assert "corps" in xml
    with zipfile.ZipFile(io.BytesIO(out)) as zf:
        header = zf.read("word/header1.xml").decode("utf-8")
    assert "{{note.contenu}}" in header


def test_rich_and_scalar_same_name_refused():
    docx = _make_docx(_doc(_para("{{x}}")))
    with pytest.raises(DocxFillError):
        fill_docx(docx, {"x": "a"}, rich_values={"x": "b"})


def test_rich_converter_failure_degrades_to_plain(monkeypatch):
    import utils.markdown_docx as mdx

    def _boom(*args, **kwargs):
        raise RuntimeError("converter bug")

    monkeypatch.setattr(mdx, "markdown_to_ooxml", _boom)
    docx = _make_docx(_doc(_para("{{note.contenu}}")))
    out = fill_docx(docx, {}, rich_values={"note.contenu": "**gras**"})
    xml = _document_xml(out)
    assert "{{note.contenu}}" not in xml
    assert "**gras**" in xml


def test_rich_none_is_byte_identical_to_omitting_the_kwarg():
    docx = _make_docx(_doc(
        _para("Réf : {{ref}}"),
        _para("{{bloc}}"),
    ))
    values = {"ref": "2026-001", "bloc": "Un.\n\nDeux."}
    assert fill_docx(docx, values) == fill_docx(docx, values, rich_values=None)
    assert fill_docx(docx, values) == fill_docx(docx, values, rich_values={})


def test_rich_table_against_template_table_gets_separator():
    md_table = "| A | B |\n|---|---|\n| 1 | 2 |\n"
    document = _doc(
        _tbl(_tr(_tc("table du gabarit"))),
        "<w:p><w:r><w:t>{{note.contenu}}</w:t></w:r></w:p>",
    )
    out = fill_docx(
        _make_docx(document), {}, rich_values={"note.contenu": md_table}
    )
    xml = _document_xml(out)
    assert "</w:tbl><w:tbl>" not in xml
    assert xml.count("<w:tbl>") >= 2


def test_rich_usable_width_read_from_sectpr():
    document = (
        f'<?xml version="1.0"?><w:document {_W_NS}><w:body>'
        "<w:p><w:r><w:t>{{note.contenu}}</w:t></w:r></w:p>"
        '<w:sectPr><w:pgSz w:w="11906" w:h="16838"/>'
        '<w:pgMar w:top="1440" w:right="1000" w:bottom="1440" w:left="1000"/>'
        "</w:sectPr></w:body></w:document>"
    )
    md_table = "| A | B |\n|---|---|\n| 1 | 2 |\n"
    out = fill_docx(_make_docx(document), {}, rich_values={"note.contenu": md_table})
    xml = _document_xml(out)
    assert '<w:gridCol w:w="4953"/>' in xml

def _load_analyse_seed() -> str:
    """Load _ANALYSE_SEED literal via AST without importing models."""
    import ast
    import pathlib

    seed_path = (pathlib.Path(__file__).resolve().parent.parent.parent
                 / "models" / "note.py")
    tree = ast.parse(seed_path.read_text(encoding="utf-8"))
    (value,) = [
        node.value for node in tree.body
        if isinstance(node, ast.Assign)
        and [getattr(t, "id", None) for t in node.targets] == ["_ANALYSE_SEED"]
    ]
    return ast.literal_eval(value)


def test_rich_analyse_seed_end_to_end():
    """Acceptance: the full « Théorie de la cause » seed through a synthetic
    gabarit — the heaviest real markdown in the app (tables with alignment,
    checkbox glyphs, headings, lists, blockquote, rules)."""
    from defusedxml import ElementTree as ET

    seed = _load_analyse_seed()
    assert len(seed) > 3000

    host = (
        '<w:p><w:pPr><w:jc w:val="both"/></w:pPr>'
        '<w:r><w:rPr><w:sz w:val="22"/></w:rPr>'
        "<w:t>{{note.contenu}}</w:t></w:r></w:p>"
    )
    docx = _make_docx(
        _doc(_para("En-tête du gabarit"), host, _para("Pied du gabarit")),
        headers=[_hdr(_para("Dossier {{numero_dossier}}"))],
        extra={"word/styles.xml": b"<styles/>"},
    )
    out = fill_docx(
        docx, {"numero_dossier": "2026-001"},
        rich_values={"note.contenu": seed},
    )
    xml = _document_xml(out)
    ET.fromstring(xml)
    assert "{{" not in xml
    assert xml.count("<w:tbl>") >= 5
    assert '<w:jc w:val="center"/>' in xml
    assert "☐" in xml
    assert '<w:sz w:val="36"/>' in xml
    assert "A6A6A6" in xml
    assert ">1.</w:t>" in xml
    with zipfile.ZipFile(io.BytesIO(out)) as zf:
        assert zf.read("word/styles.xml") == b"<styles/>"
        header = zf.read("word/header1.xml").decode("utf-8")
    assert "2026-001" in header

# ── Rich path in numbered host: replace numPr with numId 0 ───────────────
# Replacing (not dropping) numPr prevents falling back to the paragraph style's numbering.

_NUMBERING_REMOVED = '<w:numPr><w:ilvl w:val="0"/><w:numId w:val="0"/></w:numPr>'


def _numbering_references(xml: str) -> set:
    return set(re.findall(r'<w:numId w:val="([^"]*)"/>', xml))

_NUMBERED_HOST = (
    '<w:p><w:pPr><w:pStyle w:val="ListParagraph"/>' + _NUM_PPR
    + '<w:jc w:val="both"/></w:pPr>'
    '<w:r><w:rPr><w:sz w:val="24"/></w:rPr><w:t>{{FAITS}}</w:t></w:r></w:p>'
)
_EVERY_CONSTRUCT = (
    "# Titre\n\nUn paragraphe.\n\n- premier\n- second\n\nEnsuite :\n\n"
    "1. un\n2. deux\n\n"
    "> citation\n\n| A | B |\n|---|---|\n| 1 | 2 |\n\n---\n\n```\ncode\n```\n"
)


def test_rich_path_in_a_numbered_host_no_longer_double_numbers():
    from defusedxml import ElementTree as DET

    docx = _make_docx(_doc(_para("Avant."), _NUMBERED_HOST, _para("Après.")))
    out = fill_docx(docx, {}, rich_values={"FAITS": _EVERY_CONSTRUCT})
    xml = _document_xml(out)
    DET.fromstring(xml)
    assert "{{FAITS}}" not in xml
    assert _NUM_PPR not in xml
    assert _numbering_references(xml) == {"0"}
    assert xml.count(_NUMBERING_REMOVED) == xml.count(
        '<w:pStyle w:val="ListParagraph"/>')
    assert xml.count('<w:pStyle w:val="ListParagraph"/>') >= 8
    assert '<w:jc w:val="both"/>' in xml
    assert ">1.</w:t>" in xml and ">2.</w:t>" in xml
    assert "<w:tbl>" in xml

def test_an_empty_rich_value_in_a_numbered_host_leaves_no_lone_number():
    docx = _make_docx(_doc(_NUMBERED_HOST))
    xml = _document_xml(fill_docx(docx, {}, rich_values={"FAITS": ""}))
    assert "{{FAITS}}" not in xml
    assert _numbering_references(xml) == {"0"}
    assert xml.count(_NUMBERING_REMOVED) == 1
    assert xml.count("<w:p>") == 1


def test_the_plain_block_path_in_a_numbered_host_still_numbers_each_chunk():
    """Plain values path clones numbered host paragraphs verbatim so Word numbering repeats."""
    docx = _make_docx(_doc(_NUMBERED_HOST))
    xml = _document_xml(fill_docx(docx, {"FAITS": "Un.\n\nDeux.\n\nTrois."}))
    assert xml.count(_NUM_PPR) == 3


# ── Report channel ──────────────────────────────────────────────────────


def test_the_report_names_each_rich_value_that_fell_back_to_plain_text():
    host_ok = "<w:p><w:r><w:t>{{solo}}</w:t></w:r></w:p>"
    sect = (
        '<w:p><w:pPr><w:sectPr><w:pgSz w:w="12240" w:h="15840"/></w:sectPr>'
        "</w:pPr><w:r><w:t>{{section}}</w:t></w:r></w:p>"
    )
    docx = _make_docx(_doc(host_ok, _para("Voir : {{partage}}"), sect))
    report: dict = {}
    out = fill_docx(docx, {}, rich_values={
        "solo": "**a**", "partage": "**b**", "section": "**c**",
        "absent": "**d**",
    }, report=report)
    assert report == {"demoted": ["partage", "section"]}
    xml = _document_xml(out)
    assert "**b**" in xml and "**c**" in xml
    assert "**a**" not in xml


def test_the_report_names_a_converter_failure(monkeypatch):
    import utils.markdown_docx as mdx

    def _boom(*args, **kwargs):
        raise RuntimeError("converter bug")

    monkeypatch.setattr(mdx, "markdown_to_ooxml", _boom)
    docx = _make_docx(_doc(_para("{{note.contenu}}")))
    report: dict = {}
    fill_docx(docx, {}, rich_values={"note.contenu": "**gras**"}, report=report)
    assert report["demoted"] == ["note.contenu"]


def test_the_report_is_empty_without_rich_values_and_ignores_headers():
    docx = _make_docx(
        _doc(_para("{{x}}")), headers=[_hdr(_para("{{note.contenu}}"))],
    )
    report: dict = {"demoted": ["stale"]}
    fill_docx(docx, {"x": "a"}, report=report)
    assert report == {"demoted": []}
    report = {}
    fill_docx(docx, {"x": "a"}, rich_values={"note.contenu": "c"}, report=report)
    # Header-only rich names stay verbatim (never demoted/reported).
    assert report == {"demoted": []}

def test_rich_seed_pattern_linearity_invariant():
    import re as _re

    from utils.docx_fill import (
        _PGMAR_LEFT_RE,
        _PGMAR_RIGHT_RE,
        _PGSZ_W_RE,
        _PPR_SEED_RE,
    )

    for pat in (_PPR_SEED_RE, _PGSZ_W_RE, _PGMAR_LEFT_RE, _PGMAR_RIGHT_RE):
        assert "." not in pat.pattern.replace("\\.", ""), pat.pattern
        assert not pat.flags & _re.DOTALL, pat.pattern

# ── Multi-party block expansion ─────────────────────────────────────────

def test_party_block_from_template_fields_becomes_one_paragraph_per_party():
    from defusedxml import ElementTree as DET
    from utils.template_fields import resolve_values

    def _org(name, street, city, postal):
        return {
            "type": "organization", "organization_name": name,
            "contact_role": "partie_adverse",
            "address_street": street, "address_unit": "", "address_city": city,
            "address_province": "Québec", "address_postal_code": postal,
            "address_country": "Canada",
        }

    dossier = {
        "role": "demandeur",
        "clients": [{"id": "c", "name": "M. Cedric Bernier", "roles": ["demandeur"]}],
        "opposing_parties": [
            {"id": "a1", "name": "Alpha inc.", "roles": ["défendeur"]},
            {"id": "a2", "name": "Mme Béatrice Roy", "roles": ["défendeur"]},
            {"id": "a3", "name": "Gamma ltée", "roles": ["défendeur"]},
        ],
    }
    parties = {
        "a1": _org("Alpha inc.", "1 rue A", "Montréal", "H1A 1A1"),
        "a2": {"type": "individual", "first_name": "Béatrice", "last_name": "Roy",
               "contact_role": "partie_adverse", "address_street": "2 rue B",
               "address_unit": "", "address_city": "Laval", "address_province": "Québec",
               "address_postal_code": "H7N 1A2", "address_country": "Canada"},
        "a3": _org("Gamma ltée", "3 rue C", "Québec", "G1A 1A1"),
    }
    values = resolve_values(
        ["dossier.defendeurs_avec_adresse"], dossier=dossier, client=None,
        adverse=None, destinataire=None, firm={}, today=None, parties=parties,
    )

    # The host paragraph carries numbering + an indent: both must survive on
    # every clone, which is the whole reason this rides block expansion.
    ppr = _NUM_PPR + '<w:ind w:left="720"/>'
    docx = _make_docx(_doc(_para("{{dossier.defendeurs_avec_adresse}}", ppr=ppr)))
    out = _document_xml(fill_docx(docx, values))

    DET.fromstring(out)  # well-formed, and defusedxml (Bandit B314)
    assert out.count("<w:p>") == 3
    assert out.count('<w:numId w:val="7"/>') == 3
    assert out.count('<w:ind w:left="720"/>') == 3
    assert "{{dossier.defendeurs_avec_adresse}}" not in out
    assert out.index("Alpha inc.") < out.index("Béatrice Roy") < out.index("Gamma ltée")
    assert "1 rue A, Montréal (Québec) H1A 1A1" in out
    assert "3 rue C, Québec (Québec) G1A 1A1" in out

def test_single_party_block_stays_one_paragraph():
    from utils.template_fields import resolve_values
    dossier = {
        "role": "demandeur",
        "clients": [{"id": "c", "name": "M. Cedric Bernier", "roles": ["demandeur"]}],
        "opposing_parties": [{"id": "a1", "name": "Alpha inc.", "roles": ["défendeur"]}],
    }
    values = resolve_values(
        ["dossier.defendeurs_avec_adresse"], dossier=dossier, client=None,
        adverse=None, destinataire=None, firm={}, today=None, parties={},
    )
    docx = _make_docx(_doc(_para("{{dossier.defendeurs_avec_adresse}}", ppr=_NUM_PPR)))
    out = _document_xml(fill_docx(docx, values))
    assert out.count("<w:p>") == 1
    assert "Alpha inc." in out


def test_party_block_expands_inside_a_table_cell_without_cloning_the_row():
    # Two-column intitulé table: innermost <w:p> clones inside cell without cloning <w:tr>.
    from defusedxml import ElementTree as DET
    cell = (
        '<w:tc><w:tcPr><w:tcBorders/></w:tcPr>'
        '<w:p><w:pPr><w:ind w:left="360"/></w:pPr>'
        '<w:r><w:t>{{dossier.defendeurs_avec_adresse}}</w:t></w:r></w:p></w:tc>'
    )
    right = '<w:tc><w:p><w:r><w:t>Défendeurs</w:t></w:r></w:p></w:tc>'
    docx = _make_docx(
        f'<?xml version="1.0"?><w:document {_W_NS}><w:body>'
        f'<w:tbl><w:tr>{cell}{right}</w:tr></w:tbl>'
        '</w:body></w:document>'
    )
    value = "\n\n".join(["Alpha inc., 1 rue A", "Béatrice Roy, 2 rue B", "Gamma ltée, 3 rue C"])
    out = _document_xml(fill_docx(docx, {"dossier.defendeurs_avec_adresse": value}))

    DET.fromstring(out)
    assert out.count("<w:tr>") == 1
    assert out.count("<w:tc>") == 2
    assert out.count("<w:p>") == 4
    assert out.count('<w:ind w:left="360"/>') == 3
    assert out.count("Défendeurs") == 1
