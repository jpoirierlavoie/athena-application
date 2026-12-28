"""Pure e-ink ``Noto Serif`` PDF renderers for the Supernote dossier briefcase.

Imports neither Flask nor ``models/``. Generates high-contrast, Helvetica-free
PDFs for ``/Document/Athéna/{file_number}/``:

* :func:`render_dossier_apercu_pdf` — ``00 - Aperçu.pdf`` (parties, court info,
  prescription, protocol milestones, upcoming hearings, and full untruncated
  open tasks with descriptions; never billing, trust, or KYC identity proofs).
* :func:`render_note_pdf` — dossier notes and *Théorie de la cause*.
* :func:`render_courriel_pdf` — filed ``.eml`` emails via ``utils.email_text``.
"""

from __future__ import annotations

import io
import re
from datetime import date, datetime
from html.parser import HTMLParser
from pathlib import Path
from typing import Any, Optional
from xml.sax.saxutils import escape

from reportlab.lib import colors
from reportlab.lib.enums import TA_CENTER, TA_LEFT, TA_RIGHT
from reportlab.lib.pagesizes import LETTER
from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
from reportlab.lib.units import mm
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.pdfmetrics import registerFontFamily
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.platypus import (
    HRFlowable,
    KeepTogether,
    Paragraph,
    SimpleDocTemplate,
    Spacer,
    Table,
    TableStyle,
)

from tz import to_mtl
from utils import email_text
from utils.format_fr import format_cents_fr
from utils.markdown_docx import MAX_MARKDOWN_CHARS, markdown_to_safe_html
from utils.pdf_text import DocumentTextError

__all__ = [
    "FONT",
    "FONT_BOLD",
    "render_cabinet_repertoire_dossiers_pdf",
    "render_cabinet_tableau_bord_pdf",
    "render_cabinet_wip_ar_pdf",
    "render_courriel_pdf",
    "render_dossier_apercu_pdf",
    "render_note_pdf",
]

_FONT_DIR = Path(__file__).parent / "fonts"
FONT = "NotoSerif"
FONT_BOLD = "NotoSerif-Bold"

if FONT not in pdfmetrics.getRegisteredFontNames():
    pdfmetrics.registerFont(TTFont(FONT, str(_FONT_DIR / "NotoSerif-Regular.ttf")))
if FONT_BOLD not in pdfmetrics.getRegisteredFontNames():
    pdfmetrics.registerFont(TTFont(FONT_BOLD, str(_FONT_DIR / "NotoSerif-Bold.ttf")))
registerFontFamily(FONT, normal=FONT, bold=FONT_BOLD, italic=FONT, boldItalic=FONT_BOLD)

_INK = colors.HexColor("#111827")
_EM_INK = colors.HexColor("#374151")
_MUTED = colors.HexColor("#4B5563")
_RULE = colors.HexColor("#D1D5DB")
_BAND = colors.HexColor("#F3F4F6")

# Glyphs verified present in vendored NotoSerif-Regular.ttf (latin-greek-cyrillic).
_BULLET_GLYPHS = ("•", "–", "·")
_HEADING_STYLES = {
    "h1": "h1",
    "h2": "h2",
    "h3": "h3",
    "h4": "h4",
    "h5": "h4",
    "h6": "h4",
}
_WS_RE = re.compile(r"[ \t\r\n]+")
_CODE_BLOCK_MAX_LINES = 35
_PDF_GLYPH_FALLBACKS = str.maketrans({
    "☐": "[ ]",
    "☑": "[x]",
    "☒": "[x]",
    "✓": "[x]",
    "✔": "[x]",
    "✗": "[ ]",
    "✘": "[ ]",
    "▪": "•",
    "◦": "–",
    "→": "->",
    "←": "<-",
    "↔": "<->",
    "⇒": "=>",
})


def _normalize_pdf_glyphs(text: str) -> str:
    """Map symbols absent from vendored NotoSerif onto crisp Latin equivalents."""
    return str(text or "").translate(_PDF_GLYPH_FALLBACKS)


def _esc(text: Any) -> str:
    return escape(_normalize_pdf_glyphs(str(text or "")), {'"': "&quot;"})

_DOSSIER_STATUS_LABELS = {
    "actif": "Actif",
    "en_attente": "En attente",
    "fermé": "Fermé",
    "archivé": "Archivé",
}
_MANDATE_LABELS = {
    "judiciaire": "Judiciaire (ad litem)",
    "service_conseils": "Service-conseils",
    "general": "Général",
    "special": "Spécial",
}
_PRESCRIPTION_STATUS_LABELS = {
    "courante": "Courante",
    "interrompue": "Interrompue (demande déposée)",
    "echue": "Échue",
    "imprescriptible": "Imprescriptible",
    "a_verifier": "À vérifier",
}
_TASK_STATUS_LABELS = {
    "à_faire": "À faire",
    "en_cours": "En cours",
    "terminée": "Terminée",
    "annulée": "Annulée",
}
_TASK_PRIORITY_LABELS = {
    "haute": "Haute",
    "normale": "Normale",
    "basse": "Basse",
}
_STEP_STATUS_LABELS = {
    "à_venir": "À venir",
    "en_cours": "En cours",
    "complété": "Complété",
    "en_retard": "En retard",
}
_PROTOCOL_TYPE_LABELS = {
    "cq_simplifié": "CQ — Procédure simplifiée",
    "cs_ordinaire": "CS — Procédure ordinaire",
    "conventionnel": "Conventionnel",
    "prejudiciaire": "Préjudiciaire",
    "ouverture": "Ouverture de dossier",
}
_HEARING_TYPE_LABELS = {
    "conférence_de_gestion": "Conférence de gestion",
    "conférence_de_règlement": "Conférence de règlement à l'amiable",
    "conférence_préparatoire": "Conférence préparatoire",
    "audience": "Audience",
    "instruction": "Instruction",
    "consultation": "Consultation",
    "rencontre": "Rencontre",
    "conférence": "Conférence",
    "interrogatoire": "Interrogatoire",
    "autre": "Autre",
}


def _styles() -> dict[str, ParagraphStyle]:
    base = getSampleStyleSheet()
    base["Normal"].fontName = FONT
    base["Heading1"].fontName = FONT_BOLD
    return {
        "title": ParagraphStyle(
            "SNTitle",
            parent=base["Heading1"],
            fontName=FONT_BOLD,
            fontSize=15,
            leading=19,
            textColor=_INK,
            spaceAfter=4,
        ),
        "subtitle": ParagraphStyle(
            "SNSubtitle",
            parent=base["Normal"],
            fontName=FONT,
            fontSize=9.5,
            leading=13,
            textColor=_MUTED,
            spaceAfter=8,
        ),
        "h1": ParagraphStyle(
            "SNH1",
            parent=base["Heading1"],
            fontName=FONT_BOLD,
            fontSize=13.5,
            leading=17,
            textColor=_INK,
            spaceBefore=11,
            spaceAfter=4,
            keepWithNext=True,
        ),
        "h2": ParagraphStyle(
            "SNH2",
            parent=base["Heading1"],
            fontName=FONT_BOLD,
            fontSize=12,
            leading=15.5,
            textColor=_INK,
            spaceBefore=10,
            spaceAfter=3.5,
            keepWithNext=True,
        ),
        "h3": ParagraphStyle(
            "SNH3",
            parent=base["Heading1"],
            fontName=FONT_BOLD,
            fontSize=10.8,
            leading=14,
            textColor=_INK,
            spaceBefore=7.5,
            spaceAfter=2.5,
            keepWithNext=True,
        ),
        "h4": ParagraphStyle(
            "SNH4",
            parent=base["Heading1"],
            fontName=FONT_BOLD,
            fontSize=10,
            leading=13.5,
            textColor=_INK,
            spaceBefore=6,
            spaceAfter=2,
            keepWithNext=True,
        ),
        "body": ParagraphStyle(
            "SNBody",
            parent=base["Normal"],
            fontName=FONT,
            fontSize=10,
            leading=14,
            textColor=_INK,
            spaceAfter=4,
        ),
        "quote": ParagraphStyle(
            "SNQuote",
            parent=base["Normal"],
            fontName=FONT,
            fontSize=9.8,
            leading=13.8,
            leftIndent=14,
            textColor=_EM_INK,
            spaceAfter=4,
        ),
        "muted": ParagraphStyle(
            "SNMuted",
            parent=base["Normal"],
            fontName=FONT,
            fontSize=9,
            leading=12.5,
            textColor=_MUTED,
            spaceAfter=3,
        ),
        "bullet": ParagraphStyle(
            "SNBullet",
            parent=base["Normal"],
            fontName=FONT,
            fontSize=10,
            leading=14,
            leftIndent=12,
            firstLineIndent=-8,
            textColor=_INK,
            spaceAfter=3,
        ),
        "code": ParagraphStyle(
            "SNCode",
            parent=base["Normal"],
            fontName=FONT,
            fontSize=9,
            leading=12,
            leftIndent=10,
            textColor=_INK,
            backColor=_BAND,
            spaceAfter=4,
        ),
        "cell": ParagraphStyle(
            "SNCell",
            parent=base["Normal"],
            fontName=FONT,
            fontSize=8.5,
            leading=11.5,
            textColor=_INK,
            alignment=TA_LEFT,
        ),
        "cell_center": ParagraphStyle(
            "SNCellCenter",
            parent=base["Normal"],
            fontName=FONT,
            fontSize=8.5,
            leading=11.5,
            textColor=_INK,
            alignment=TA_CENTER,
        ),
        "cell_right": ParagraphStyle(
            "SNCellRight",
            parent=base["Normal"],
            fontName=FONT,
            fontSize=8.5,
            leading=11.5,
            textColor=_INK,
            alignment=TA_RIGHT,
        ),
        "cell_bold": ParagraphStyle(
            "SNCellBold",
            parent=base["Normal"],
            fontName=FONT_BOLD,
            fontSize=8.5,
            leading=11.5,
            textColor=_INK,
            alignment=TA_LEFT,
        ),
        "cell_bold_center": ParagraphStyle(
            "SNCellBoldCenter",
            parent=base["Normal"],
            fontName=FONT_BOLD,
            fontSize=8.5,
            leading=11.5,
            textColor=_INK,
            alignment=TA_CENTER,
        ),
        "cell_bold_right": ParagraphStyle(
            "SNCellBoldRight",
            parent=base["Normal"],
            fontName=FONT_BOLD,
            fontSize=8.5,
            leading=11.5,
            textColor=_INK,
            alignment=TA_RIGHT,
        ),
    }


def _fmt_date(val: Any) -> str:
    """Format a date-only UTC-midnight datetime or date as ``YYYY-MM-DD``."""
    if isinstance(val, datetime):
        return val.date().isoformat()
    if isinstance(val, date):
        return val.isoformat()
    return str(val or "").strip()


def _fmt_instant_mtl(val: Any) -> str:
    """Format an instant in Montréal civil time (``YYYY-MM-DD HH:MM``)."""
    if not isinstance(val, datetime):
        return _fmt_date(val)
    mtl = to_mtl(val)
    if mtl is None:
        return val.date().isoformat()
    return mtl.strftime("%Y-%m-%d %H:%M")


def _esc_multiline(text: str) -> str:
    cleaned = _normalize_pdf_glyphs(str(text or "")).replace("\r\n", "\n").replace("\r", "\n")
    return escape(cleaned, {'"': "&quot;"}).replace("\n", "<br/>")


def _build_pdf(
    elements: list[Any],
    *,
    doc_title: str,
    footer_left: str = "",
) -> bytes:
    buf = io.BytesIO()
    doc = SimpleDocTemplate(
        buf,
        pagesize=LETTER,
        topMargin=16 * mm,
        bottomMargin=16 * mm,
        leftMargin=16 * mm,
        rightMargin=16 * mm,
        title=doc_title,
        initialFontName=FONT,
    )

    def _draw_footer(canvas, doc_obj) -> None:
        canvas.saveState()
        canvas.setFont(FONT, 8)
        canvas.setFillColor(_MUTED)
        y = 10 * mm
        if footer_left:
            canvas.drawString(16 * mm, y, footer_left[:90])
        canvas.drawRightString(LETTER[0] - 16 * mm, y, f"Page {doc_obj.page}")
        canvas.restoreState()

    doc.build(elements, onFirstPage=_draw_footer, onLaterPages=_draw_footer)
    return buf.getvalue()


def _party_line(entry: dict[str, Any]) -> str:
    name = str(entry.get("name") or "").strip() or "—"
    roles = [str(r) for r in (entry.get("roles") or []) if str(r).strip()]
    avocat = str(entry.get("avocat_name") or "").strip()
    parts = [name]
    if roles:
        parts.append(f"({', '.join(roles)})")
    if avocat:
        parts.append(f"— Procureur : {avocat}")
    return " ".join(parts)


def _format_size(n: int) -> str:
    if n < 1024:
        return f"{n} o"
    if n < 1024 * 1024:
        return f"{n / 1024:.1f} Ko"
    return f"{n / (1024 * 1024):.1f} Mo"


def render_dossier_apercu_pdf(
    dossier: dict[str, Any],
    *,
    prescription: Optional[dict[str, Any]] = None,
    instance_protocol: Optional[dict[str, Any]] = None,
    ouverture_protocol: Optional[dict[str, Any]] = None,
    open_tasks: Optional[list[dict[str, Any]]] = None,
    upcoming_hearings: Optional[list[dict[str, Any]]] = None,
    generated_at: Optional[datetime] = None,
) -> bytes:
    """Render ``00 - Aperçu.pdf`` for an active dossier (excludes billing/accounting/KYC)."""
    st = _styles()
    fn = str(dossier.get("file_number") or "").strip()
    title = str(dossier.get("title") or "").strip()
    header_text = f"{fn} — {title}" if (fn and title) else (fn or title or "Dossier")

    elements: list[Any] = [Paragraph(_esc(header_text), st["title"])]

    meta_bits: list[str] = []
    status_lbl = _DOSSIER_STATUS_LABELS.get(str(dossier.get("status") or ""), "")
    if status_lbl:
        meta_bits.append(f"Statut : {status_lbl}")
    mandate_lbl = _MANDATE_LABELS.get(str(dossier.get("mandate_type") or ""), "")
    if mandate_lbl:
        meta_bits.append(f"Mandat : {mandate_lbl}")
    tribunal = str(dossier.get("tribunal") or "").strip()
    if tribunal:
        meta_bits.append(tribunal)
    district = str(dossier.get("district_judiciaire") or "").strip()
    if district:
        meta_bits.append(f"District de {district}")
    cfn = str(dossier.get("court_file_number") or "").strip()
    if cfn:
        meta_bits.append(f"N° de cour : {cfn}")
    if generated_at is not None:
        meta_bits.append(f"Mis à jour : {_fmt_instant_mtl(generated_at)}")
    if meta_bits:
        elements.append(Paragraph(_esc(" | ".join(meta_bits)), st["subtitle"]))
    elements.append(HRFlowable(width="100%", thickness=0.6, color=_RULE))
    elements.append(Spacer(1, 4))

    # Parties
    clients = [c for c in (dossier.get("clients") or []) if isinstance(c, dict)]
    opposing = [o for o in (dossier.get("opposing_parties") or []) if isinstance(o, dict)]
    elements.append(Paragraph("Parties", st["h2"]))
    if clients:
        elements.append(Paragraph("<b>Client(s)</b>", st["body"]))
        for c in clients:
            elements.append(Paragraph(f"• {escape(_party_line(c))}", st["bullet"]))
    if opposing:
        elements.append(Paragraph("<b>Partie(s) adverse(s)</b>", st["body"]))
        for o in opposing:
            elements.append(Paragraph(f"• {escape(_party_line(o))}", st["bullet"]))
    if not clients and not opposing:
        elements.append(Paragraph("Aucune partie consignée.", st["muted"]))

    # Prescription
    presc = prescription or {}
    p_status_key = str(presc.get("status") or "")
    p_status_lbl = _PRESCRIPTION_STATUS_LABELS.get(p_status_key, p_status_key or "À vérifier")
    p_eff = _fmt_date(presc.get("date_effective"))
    p_start = _fmt_date(dossier.get("droit_action_date"))
    p_prise = _fmt_date(dossier.get("prise_action_date"))
    p_notes = str(dossier.get("prescription_notes") or "").strip()
    elements.append(Paragraph("Prescription", st["h2"]))
    p_line = f"Statut : {p_status_lbl}"
    if p_eff:
        p_line += f" — Échéance effective : {p_eff}"
    if p_start:
        p_line += f" — Point de départ : {p_start}"
    if p_prise:
        p_line += f" — Prise d'action : {p_prise}"
    elements.append(Paragraph(_esc(p_line), st["body"]))
    if p_notes:
        elements.extend(_markdown_to_flowables(p_notes, st))

    # Sommaire
    sommaire = str(dossier.get("sommaire") or "").strip()
    if sommaire:
        elements.append(Paragraph("Sommaire du dossier", st["h2"]))
        elements.extend(_markdown_to_flowables(sommaire, st))

    # Upcoming hearings
    hearings = list(upcoming_hearings or [])
    if hearings:
        elements.append(Paragraph("Audiences et rencontres à venir", st["h2"]))
        for h in hearings:
            when = _fmt_instant_mtl(h.get("start_datetime"))
            htype = _HEARING_TYPE_LABELS.get(str(h.get("hearing_type") or ""), "")
            htitle = str(h.get("title") or "").strip() or htype or "Événement"
            loc = str(h.get("location") or "").strip()
            modalite = str(h.get("modalite") or "").strip()
            detail_parts = [p for p in (htype if htype != htitle else "", modalite, loc) if p]
            line = f"<b>{escape(when)}</b> — {escape(htitle)}"
            if detail_parts:
                line += f" ({escape(' · '.join(detail_parts))})"
            elements.append(Paragraph(f"• {line}", st["bullet"]))

    # Active protocols
    usable_w = LETTER[0] - 32 * mm
    for label, proto in (
        ("Protocole de l'instance", instance_protocol),
        ("Ouverture du dossier", ouverture_protocol),
    ):
        if not proto:
            continue
        steps = list(proto.get("steps") or [])
        if not steps:
            continue
        if proto is ouverture_protocol and all(s.get("status") == "complété" for s in steps):
            continue
        ptype = _PROTOCOL_TYPE_LABELS.get(str(proto.get("protocol_type") or ""), "")
        heading = f"{label} ({ptype})" if ptype else label
        elements.append(Paragraph(escape(heading), st["h2"]))
        rows = [[
            Paragraph("<b>#</b>", st["cell_bold"]),
            Paragraph("<b>Étape</b>", st["cell_bold"]),
            Paragraph("<b>Échéance</b>", st["cell_bold"]),
            Paragraph("<b>Statut</b>", st["cell_bold"]),
        ]]
        for idx, s in enumerate(steps, 1):
            stitle = str(s.get("title") or "").strip()
            cpc = str(s.get("cpc_reference") or "").strip()
            step_text = f"{stitle} ({cpc})" if cpc else stitle
            s_due = _fmt_date(s.get("deadline_date")) or "—"
            s_stat = _STEP_STATUS_LABELS.get(str(s.get("status") or ""), str(s.get("status") or ""))
            rows.append([
                Paragraph(escape(str(s.get("order") or idx)), st["cell"]),
                Paragraph(escape(step_text), st["cell"]),
                Paragraph(escape(s_due), st["cell"]),
                Paragraph(escape(s_stat), st["cell"]),
            ])
        tbl = Table(
            rows,
            colWidths=[usable_w * 0.07, usable_w * 0.59, usable_w * 0.18, usable_w * 0.16],
            repeatRows=1,
        )
        tbl.setStyle(TableStyle([
            ("FONTNAME", (0, 0), (-1, -1), FONT),
            ("BACKGROUND", (0, 0), (-1, 0), _BAND),
            ("LINEBELOW", (0, 0), (-1, 0), 0.7, _INK),
            ("LINEBELOW", (0, 1), (-1, -1), 0.3, _RULE),
            ("VALIGN", (0, 0), (-1, -1), "TOP"),
            ("TOPPADDING", (0, 0), (-1, -1), 3),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 3),
            ("LEFTPADDING", (0, 0), (-1, -1), 4),
            ("RIGHTPADDING", (0, 0), (-1, -1), 4),
        ]))
        elements.append(tbl)

    # Full untruncated open tasks + descriptions
    tasks = list(open_tasks or [])
    elements.append(Paragraph(f"Tâches ouvertes ({len(tasks)})", st["h2"]))
    if not tasks:
        elements.append(Paragraph("Aucune tâche ouverte dans ce dossier.", st["muted"]))
    else:
        def _task_sort_key(t: dict[str, Any]) -> tuple[int, str, str]:
            due = _fmt_date(t.get("due_date"))
            return (0 if due else 1, due or "9999-12-31", str(t.get("title") or "").lower())

        for t in sorted(tasks, key=_task_sort_key):
            ttitle = str(t.get("title") or "").strip() or "Tâche"
            t_due = _fmt_date(t.get("due_date"))
            t_prio = _TASK_PRIORITY_LABELS.get(str(t.get("priority") or ""), "")
            t_stat = _TASK_STATUS_LABELS.get(str(t.get("status") or ""), "")
            badges = [b for b in (t_stat, f"Priorité {t_prio.lower()}" if t.get("priority") == "haute" else "", f"Échéance : {t_due}" if t_due else "") if b]
            block = [Paragraph(f"• <b>{_esc(ttitle)}</b>", st["bullet"])]
            if badges:
                block.append(Paragraph(_esc(" · ".join(badges)), st["muted"]))
            desc = str(t.get("description") or "").strip()
            if desc:
                block.extend(_markdown_to_flowables(desc, st, base_left_indent=12))
            if len(desc) < 600:
                elements.append(KeepTogether(block))
            else:
                elements.extend(block)

    return _build_pdf(
        elements,
        doc_title=f"Aperçu — {header_text}",
        footer_left=f"Athéna · {fn}" if fn else "Athéna",
    )


class _PdfCell:
    __slots__ = ("header", "align", "runs", "plain")

    def __init__(self, header: bool, align: Optional[str]) -> None:
        self.header = header
        self.align = align if align in ("left", "center", "right") else None
        self.runs: list[str] = []
        self.plain: list[str] = []


class _HtmlToPlatypus(HTMLParser):
    """Linear, balanced-XML HTML-to-Platypus walker over bleach-sanitized Markdown."""

    def __init__(
        self,
        st: dict[str, ParagraphStyle],
        *,
        base_left_indent: float = 0.0,
    ) -> None:
        super().__init__(convert_charrefs=True)
        self.st = st
        self.base_left_indent = base_left_indent
        self._derived_styles: dict[tuple[str, float, float], ParagraphStyle] = {}

        self.flowables: list[Any] = []
        self.runs: list[str] = []
        self.para_open = False
        self.heading: Optional[str] = None

        self.bold = 0
        self.italic = 0
        self.strike = 0
        self.code = 0
        self.link_stack: list[tuple[str, list[str]]] = []

        self.list_stack: list[dict[str, Any]] = []
        self.li_pending_glyph = False
        self.quote_depth = 0

        self.in_pre = False
        self.pre_chunks: list[str] = []

        self.table_rows: Optional[list[list[_PdfCell]]] = None
        self.current_row: Optional[list[_PdfCell]] = None
        self.current_cell: Optional[_PdfCell] = None

    def _get_style(
        self,
        base_key: str,
        *,
        left_indent: float,
        first_line_indent: float = 0.0,
    ) -> ParagraphStyle:
        base = self.st[base_key]
        if (
            left_indent == base.leftIndent
            and first_line_indent == base.firstLineIndent
        ):
            return base
        cache_key = (base_key, left_indent, first_line_indent)
        cached = self._derived_styles.get(cache_key)
        if cached is None:
            cached = ParagraphStyle(
                f"{base.name}_{int(left_indent)}_{int(first_line_indent)}",
                parent=base,
                leftIndent=left_indent,
                firstLineIndent=first_line_indent,
            )
            self._derived_styles[cache_key] = cached
        return cached

    def _cell_style(self, cell: _PdfCell) -> ParagraphStyle:
        prefix = "cell_bold" if cell.header else "cell"
        if cell.align == "center":
            return self.st[f"{prefix}_center"]
        if cell.align == "right":
            return self.st[f"{prefix}_right"]
        return self.st[prefix]

    def _wrap_inline(self, text: str) -> str:
        """Wrap one escaped fragment in balanced ReportLab tags (never unbalanced)."""
        frag = escape(text, {'"': "&quot;"})
        if self.code > 0 and not self.in_pre:
            frag = f'<font backColor="#F3F4F6" size="9.2">{frag}</font>'
        if self.strike > 0:
            frag = f"<strike>{frag}</strike>"
        if self.link_stack:
            frag = f"<u>{frag}</u>"
        if self.italic > 0:
            if self.bold == 0 and self.heading is None:
                frag = f'<i><font color="#374151">{frag}</font></i>'
            else:
                frag = f"<i>{frag}</i>"
        if self.bold > 0:
            frag = f"<b>{frag}</b>"
        return frag

    def _append_raw_run(self, xml_fragment: str, *, plain: str = "") -> None:
        if self.current_cell is not None:
            self.current_cell.runs.append(xml_fragment)
            if plain:
                self.current_cell.plain.append(plain)
        else:
            self.para_open = True
            self.runs.append(xml_fragment)

    def _emit_text(self, text: str) -> None:
        if not text:
            return
        if self.link_stack:
            self.link_stack[-1][1].append(text)
        self._append_raw_run(self._wrap_inline(text), plain=text)

    def _emit_break(self) -> None:
        if self.current_cell is not None:
            self.current_cell.runs.append("<br/>")
            self.current_cell.plain.append("\n")
        elif self.para_open or self.runs:
            self.runs.append("<br/>")

    def _flush_para(self) -> None:
        if self.current_cell is not None:
            return
        if not self.runs:
            self.para_open = False
            return

        q_level = min(self.quote_depth, 4)
        runs = self.runs
        if self.heading is not None:
            style_key = _HEADING_STYLES.get(self.heading, "h4")
            left = self.base_left_indent + 12 * q_level
            style = self._get_style(style_key, left_indent=left, first_line_indent=0.0)
        elif self.list_stack:
            list_level = min(len(self.list_stack), 6)
            left = self.base_left_indent + 14 * list_level + 12 * q_level
            base_key = "quote" if q_level > 0 else "bullet"
            if self.li_pending_glyph:
                frame = self.list_stack[-1]
                if frame["type"] == "ol":
                    frame["counter"] += 1
                    prefix = f"<b>{frame['counter']}.</b> "
                else:
                    glyph = _BULLET_GLYPHS[(list_level - 1) % len(_BULLET_GLYPHS)]
                    prefix = f"{glyph} "
                runs = [prefix] + runs
                first_line = -10.0
                self.li_pending_glyph = False
            else:
                first_line = 0.0
            style = self._get_style(base_key, left_indent=left, first_line_indent=first_line)
        else:
            left = self.base_left_indent + 14 * q_level
            base_key = "quote" if q_level > 0 else "body"
            style = self._get_style(base_key, left_indent=left, first_line_indent=0.0)

        self.flowables.append(Paragraph("".join(runs), style))
        self.runs = []
        self.para_open = False

    def _flush_pre(self) -> None:
        raw = "".join(self.pre_chunks)
        self.pre_chunks = []
        self.in_pre = False
        lines = raw.replace("\r\n", "\n").replace("\r", "\n").split("\n")
        while lines and not lines[-1].strip():
            lines.pop()
        if not lines:
            return
        escaped_lines: list[str] = []
        for line in lines:
            expanded = line.expandtabs(4)
            n_lead = len(expanded) - len(expanded.lstrip(" "))
            rest = escape(expanded[n_lead:], {'"': "&quot;"}).replace("  ", " &nbsp;")
            escaped_lines.append(("&nbsp;" * n_lead) + rest if (n_lead or rest) else "&nbsp;")
        code_style = self._get_style(
            "code",
            left_indent=self.base_left_indent + 10.0,
            first_line_indent=0.0,
        )
        for i in range(0, len(escaped_lines), _CODE_BLOCK_MAX_LINES):
            chunk = escaped_lines[i : i + _CODE_BLOCK_MAX_LINES]
            self.flowables.append(Paragraph("<br/>".join(chunk), code_style))

    def _flush_table(self) -> None:
        rows = [r for r in (self.table_rows or []) if r]
        self.table_rows = None
        if not rows:
            return
        ncols = max(len(r) for r in rows)
        for r in rows:
            while len(r) < ncols:
                r.append(_PdfCell(header=False, align=None))

        avail_w = max((LETTER[0] - 32 * mm) - self.base_left_indent, 120.0)
        weights: list[float] = []
        for col_idx in range(ncols):
            max_line = 0
            for r in rows:
                plain_txt = "".join(r[col_idx].plain)
                for line in plain_txt.split("\n"):
                    max_line = max(max_line, len(line.strip()))
            weights.append(float(min(max(max_line, 8), 45)))
        total_w = sum(weights) or float(ncols)
        min_col = avail_w / max(ncols * 2.2, 2.0)
        raw_widths = [max(avail_w * (w / total_w), min_col) for w in weights]
        scale = avail_w / sum(raw_widths)
        col_widths = [w * scale for w in raw_widths]

        has_header = any(c.header for c in rows[0])
        platypus_rows = [
            [Paragraph("".join(c.runs) or "&nbsp;", self._cell_style(c)) for c in r]
            for r in rows
        ]
        # FONTNAME is mandatory on every TableStyle so ReportLab never injects Helvetica.
        style_cmds: list[tuple[Any, ...]] = [
            ("FONTNAME", (0, 0), (-1, -1), FONT),
            ("GRID", (0, 0), (-1, -1), 0.35, _RULE),
            ("VALIGN", (0, 0), (-1, -1), "TOP"),
            ("TOPPADDING", (0, 0), (-1, -1), 3),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 3),
            ("LEFTPADDING", (0, 0), (-1, -1), 4),
            ("RIGHTPADDING", (0, 0), (-1, -1), 4),
        ]
        if has_header:
            style_cmds.extend([
                ("BACKGROUND", (0, 0), (-1, 0), _BAND),
                ("LINEBELOW", (0, 0), (-1, 0), 0.7, _INK),
            ])
        tbl = Table(
            platypus_rows,
            colWidths=col_widths,
            repeatRows=1 if has_header else 0,
            hAlign="LEFT",
        )
        tbl.setStyle(TableStyle(style_cmds))
        self.flowables.append(Spacer(1, 3))
        self.flowables.append(tbl)
        self.flowables.append(Spacer(1, 5))

    def handle_starttag(self, tag: str, attrs: list[tuple[str, Optional[str]]]) -> None:
        attrs_d = dict(attrs)
        if tag in _HEADING_STYLES:
            self._flush_para()
            self.heading = tag
        elif tag == "p":
            if self.current_cell is not None:
                if self.current_cell.runs and self.current_cell.runs[-1] != "<br/>":
                    self._emit_break()
            else:
                self._flush_para()
                self.para_open = True
        elif tag == "br":
            self._emit_break()
        elif tag == "hr":
            self._flush_para()
            self.flowables.append(Spacer(1, 3))
            self.flowables.append(HRFlowable(width="100%", thickness=0.5, color=_RULE))
            self.flowables.append(Spacer(1, 5))
        elif tag == "strong":
            self.bold += 1
        elif tag == "em":
            self.italic += 1
        elif tag == "del":
            self.strike += 1
        elif tag == "code":
            if not self.in_pre:
                self.code += 1
        elif tag == "pre":
            self._flush_para()
            self.in_pre = True
            self.pre_chunks = []
        elif tag in ("ul", "ol"):
            self._flush_para()
            self.list_stack.append({"type": tag, "counter": 0})
        elif tag == "li":
            self._flush_para()
            self.li_pending_glyph = True
            if self.current_cell is None:
                self.para_open = True
        elif tag == "blockquote":
            self._flush_para()
            self.quote_depth += 1
        elif tag == "a":
            href = str(attrs_d.get("href") or "").strip()
            self.link_stack.append((href, []))
        elif tag == "table":
            self._flush_para()
            if self.table_rows is None:
                self.table_rows = []
        elif tag == "tr":
            self.current_row = []
        elif tag in ("th", "td"):
            align = str(attrs_d.get("align") or "").strip().lower() or None
            self.current_cell = _PdfCell(header=(tag == "th"), align=align)

    def handle_startendtag(
        self, tag: str, attrs: list[tuple[str, Optional[str]]]
    ) -> None:
        if tag in ("br", "hr"):
            self.handle_starttag(tag, attrs)

    def handle_endtag(self, tag: str) -> None:
        if tag in _HEADING_STYLES:
            self._flush_para()
            self.heading = None
        elif tag == "p":
            self._flush_para()
        elif tag == "strong":
            self.bold = max(self.bold - 1, 0)
        elif tag == "em":
            self.italic = max(self.italic - 1, 0)
        elif tag == "del":
            self.strike = max(self.strike - 1, 0)
        elif tag == "code":
            if not self.in_pre:
                self.code = max(self.code - 1, 0)
        elif tag == "pre":
            self._flush_pre()
        elif tag in ("ul", "ol"):
            self._flush_para()
            if self.list_stack:
                self.list_stack.pop()
        elif tag == "li":
            self._flush_para()
            self.li_pending_glyph = False
        elif tag == "blockquote":
            self._flush_para()
            self.quote_depth = max(self.quote_depth - 1, 0)
        elif tag == "a":
            if self.link_stack:
                href, parts = self.link_stack.pop()
                label = "".join(parts).strip()
                if (
                    href.startswith(("http://", "https://"))
                    and href.rstrip("/") != label.rstrip("/")
                ):
                    esc_href = escape(href, {'"': "&quot;"})
                    self._append_raw_run(
                        f'<font color="#4B5563" size="8.5"> ({esc_href})</font>',
                        plain=f" ({href})",
                    )
                elif href.startswith("mailto:"):
                    addr = href[7:].strip()
                    if addr and addr != label:
                        esc_addr = escape(addr, {'"': "&quot;"})
                        self._append_raw_run(
                            f'<font color="#4B5563" size="8.5"> ({esc_addr})</font>',
                            plain=f" ({addr})",
                        )
        elif tag in ("th", "td"):
            if self.current_row is not None and self.current_cell is not None:
                self.current_row.append(self.current_cell)
            self.current_cell = None
        elif tag == "tr":
            if self.table_rows is not None and self.current_row is not None:
                self.table_rows.append(self.current_row)
            self.current_row = None
        elif tag == "table":
            self._flush_table()

    def handle_data(self, data: str) -> None:
        if self.in_pre:
            self.pre_chunks.append(data)
            return
        collapsed = _WS_RE.sub(" ", data)
        if collapsed == " ":
            if self.current_cell is not None:
                if not self.current_cell.runs:
                    return
            elif not self.runs:
                return
        self._emit_text(collapsed)

    def finish(self) -> list[Any]:
        if self.in_pre:
            self._flush_pre()
        self._flush_para()
        if self.table_rows is not None:
            self._flush_table()
        return self.flowables


def _markdown_to_flowables(
    text: str,
    st: dict[str, ParagraphStyle],
    *,
    base_left_indent: float = 0.0,
) -> list[Any]:
    """Convert Markdown via Athena's single safe-HTML pipeline to Platypus flowables."""
    cleaned = _normalize_pdf_glyphs(str(text or ""))[:MAX_MARKDOWN_CHARS]
    if not cleaned.strip():
        return []
    safe_html = markdown_to_safe_html(cleaned)
    walker = _HtmlToPlatypus(st, base_left_indent=base_left_indent)
    walker.feed(safe_html)
    walker.close()
    return walker.finish()


def render_note_pdf(
    note: dict[str, Any],
    *,
    file_number: str = "",
    category_label: str = "",
) -> bytes:
    """Render an Athena Note (including *Théorie de la cause*) as a ``Noto Serif`` PDF."""
    st = _styles()
    title = str(note.get("title") or "").strip() or "Note"
    elements: list[Any] = [Paragraph(_esc(title), st["title"])]

    meta: list[str] = []
    if file_number:
        meta.append(f"Dossier : {file_number}")
    if category_label:
        meta.append(f"Catégorie : {category_label}")
    if not note.get("dateless") and note.get("created_at"):
        meta.append(f"Créée : {_fmt_instant_mtl(note['created_at'])}")
    if note.get("updated_at"):
        meta.append(f"Modifiée : {_fmt_instant_mtl(note['updated_at'])}")
    if meta:
        elements.append(Paragraph(_esc(" | ".join(meta)), st["subtitle"]))
    elements.append(HRFlowable(width="100%", thickness=0.6, color=_RULE))
    elements.append(Spacer(1, 6))

    elements.extend(_markdown_to_flowables(str(note.get("content") or ""), st))
    return _build_pdf(
        elements,
        doc_title=title,
        footer_left=f"Athéna · {file_number}" if file_number else "Athéna",
    )


def render_courriel_pdf(
    eml_bytes: bytes,
    *,
    display_name: str = "",
    document_date: Optional[datetime] = None,
    file_number: str = "",
) -> bytes:
    """Render a filed ``.eml`` email as a clean e-ink ``Noto Serif`` PDF."""
    st = _styles()
    parse_error = ""
    parsed: Optional[email_text.EmailText] = None
    try:
        parsed = email_text.extract_eml(eml_bytes, char_cap=60_000)
    except DocumentTextError as exc:
        parse_error = exc.reason
    except Exception:
        parse_error = "invalid_email"

    headers = parsed.headers if parsed is not None else {}
    subject = (
        str(headers.get("subject") or "").strip()
        or str(display_name or "").strip()
        or "Courriel"
    )
    elements: list[Any] = [Paragraph(_esc(subject), st["title"])]

    header_lines: list[tuple[str, str]] = []
    if headers.get("from"):
        header_lines.append(("De", headers["from"]))
    if headers.get("to"):
        header_lines.append(("À", headers["to"]))
    if headers.get("cc"):
        header_lines.append(("Cc", headers["cc"]))
    date_line = headers.get("date") or (_fmt_date(document_date) if document_date else "")
    if date_line:
        header_lines.append(("Date", date_line))
    if parsed and parsed.attachments:
        att_labels = [
            f"{a.filename} ({_format_size(a.size_bytes)})" for a in parsed.attachments
        ]
        header_lines.append(("Pièces jointes", ", ".join(att_labels)))

    for lbl, val in header_lines:
        elements.append(
            Paragraph(f"<b>{_esc(lbl)} :</b> {_esc(val)}", st["muted"])
        )

    elements.append(Spacer(1, 4))
    elements.append(HRFlowable(width="100%", thickness=0.6, color=_RULE))
    elements.append(Spacer(1, 6))

    if parse_error:
        elements.append(
            Paragraph(
                "Ce courriel n'a pas pu être converti automatiquement en texte lisible. "
                "Consultez le fichier .eml original dans Athéna.",
                st["muted"],
            )
        )
    else:
        body = (parsed.body if parsed is not None else "").strip()
        if not body:
            elements.append(Paragraph("(Corps du message vide.)", st["muted"]))
        else:
            for block in body.split("\n\n"):
                cleaned = block.strip()
                if cleaned:
                    elements.append(Paragraph(_esc_multiline(cleaned), st["body"]))
        if parsed is not None and parsed.truncated:
            elements.append(Spacer(1, 4))
            elements.append(
                Paragraph(
                    "[Message tronqué pour la lecture sur tablette — consultez l'original dans Athéna.]",
                    st["muted"],
                )
            )

    return _build_pdf(
        elements,
        doc_title=subject,
        footer_left=f"Athéna · {file_number}" if file_number else "Athéna",
    )


def _report_table(
    rows: list[list[Any]],
    col_widths: list[float],
) -> Table:
    """Standard high-contrast e-ink report table (mandatory NotoSerif FONTNAME)."""
    tbl = Table(rows, colWidths=col_widths, repeatRows=1, hAlign="LEFT")
    tbl.setStyle(TableStyle([
        ("FONTNAME", (0, 0), (-1, -1), FONT),
        ("BACKGROUND", (0, 0), (-1, 0), _BAND),
        ("LINEBELOW", (0, 0), (-1, 0), 0.7, _INK),
        ("LINEBELOW", (0, 1), (-1, -1), 0.3, _RULE),
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("TOPPADDING", (0, 0), (-1, -1), 3),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 3),
        ("LEFTPADDING", (0, 0), (-1, -1), 4),
        ("RIGHTPADDING", (0, 0), (-1, -1), 4),
    ]))
    return tbl


def _fmt_hours_fr(hours: Any) -> str:
    try:
        val = float(hours or 0.0)
    except (TypeError, ValueError):
        val = 0.0
    return f"{val:.1f} h".replace(".", ",")


def render_cabinet_tableau_bord_pdf(
    *,
    upcoming_hearings: list[dict[str, Any]],
    urgent_tasks: list[dict[str, Any]],
    urgent_steps: list[dict[str, Any]],
    prescription_alerts: list[dict[str, Any]],
    generated_at: Optional[datetime] = None,
) -> bytes:
    """Render ``01 - Tableau de bord et échéances.pdf`` for firm-wide review."""
    st = _styles()
    usable_w = LETTER[0] - 32 * mm
    elements: list[Any] = [
        Paragraph("Tableau de bord et échéances du cabinet", st["title"])
    ]
    sub_parts = [
        f"{len(prescription_alerts)} alerte(s) prescription",
        f"{len(upcoming_hearings)} audience(s) / rencontre(s)",
        f"{len(urgent_steps)} étape(s) protocole",
        f"{len(urgent_tasks)} tâche(s) urgente(s)",
    ]
    if generated_at is not None:
        sub_parts.append(f"Mis à jour : {_fmt_instant_mtl(generated_at)}")
    elements.append(Paragraph(_esc(" | ".join(sub_parts)), st["subtitle"]))
    elements.append(HRFlowable(width="100%", thickness=0.6, color=_RULE))
    elements.append(Spacer(1, 4))

    # 1. Alertes de prescription
    elements.append(Paragraph("Alertes de prescription", st["h2"]))
    if not prescription_alerts:
        elements.append(Paragraph("Aucune alerte de prescription dans les 90 prochains jours.", st["muted"]))
    else:
        rows = [[
            Paragraph("<b>Dossier</b>", st["cell_bold"]),
            Paragraph("<b>Intitulé</b>", st["cell_bold"]),
            Paragraph("<b>Statut</b>", st["cell_bold"]),
            Paragraph("<b>Échéance</b>", st["cell_bold"]),
            Paragraph("<b>Jours</b>", st["cell_bold_right"]),
        ]]
        for p in prescription_alerts:
            status_lbl = _PRESCRIPTION_STATUS_LABELS.get(
                str(p.get("status") or ""), str(p.get("status") or "À vérifier")
            )
            days_val = p.get("days_remaining")
            days_lbl = "—" if days_val is None else str(days_val)
            rows.append([
                Paragraph(_esc(p.get("file_number") or "—"), st["cell_bold"]),
                Paragraph(_esc(p.get("title") or "—"), st["cell"]),
                Paragraph(_esc(status_lbl), st["cell"]),
                Paragraph(_esc(_fmt_date(p.get("date_effective")) or "—"), st["cell"]),
                Paragraph(_esc(days_lbl), st["cell_right"]),
            ])
        elements.append(_report_table(
            rows,
            [usable_w * 0.14, usable_w * 0.42, usable_w * 0.20, usable_w * 0.15, usable_w * 0.09],
        ))

    # 2. Audiences et rencontres (60 jours)
    elements.append(Paragraph("Audiences et rencontres à venir (60 jours)", st["h2"]))
    if not upcoming_hearings:
        elements.append(Paragraph("Aucune audience ni rencontre prévue au cours des 60 prochains jours.", st["muted"]))
    else:
        rows = [[
            Paragraph("<b>Date et heure</b>", st["cell_bold"]),
            Paragraph("<b>Dossier</b>", st["cell_bold"]),
            Paragraph("<b>Événement</b>", st["cell_bold"]),
            Paragraph("<b>Lieu / Modalité</b>", st["cell_bold"]),
        ]]
        for h in upcoming_hearings:
            when = _fmt_instant_mtl(h.get("start_datetime"))
            fn = str(h.get("dossier_file_number") or "").strip() or "Général"
            htype = _HEARING_TYPE_LABELS.get(str(h.get("hearing_type") or ""), "")
            htitle = str(h.get("title") or "").strip() or htype or "Événement"
            loc_parts = [
                str(h.get("modalite") or "").strip(),
                str(h.get("location") or "").strip(),
            ]
            loc = " · ".join(p for p in loc_parts if p) or "—"
            rows.append([
                Paragraph(_esc(when), st["cell"]),
                Paragraph(_esc(fn), st["cell_bold"]),
                Paragraph(_esc(htitle), st["cell"]),
                Paragraph(_esc(loc), st["cell"]),
            ])
        elements.append(_report_table(
            rows,
            [usable_w * 0.20, usable_w * 0.15, usable_w * 0.40, usable_w * 0.25],
        ))

    # 3. Échéances du protocole (21 jours et en retard)
    elements.append(Paragraph("Échéances de protocole (21 jours et en retard)", st["h2"]))
    if not urgent_steps:
        elements.append(Paragraph("Aucune étape de protocole urgente.", st["muted"]))
    else:
        rows = [[
            Paragraph("<b>Échéance</b>", st["cell_bold"]),
            Paragraph("<b>Dossier</b>", st["cell_bold"]),
            Paragraph("<b>Étape</b>", st["cell_bold"]),
            Paragraph("<b>Statut</b>", st["cell_bold"]),
        ]]
        for s in urgent_steps:
            due = _fmt_date(s.get("deadline_date")) or "—"
            if s.get("overdue"):
                due = f"{due} (retard)"
            cpc = str(s.get("cpc_reference") or "").strip()
            stitle = str(s.get("title") or "").strip()
            label = f"{stitle} ({cpc})" if cpc else stitle
            stat_lbl = _STEP_STATUS_LABELS.get(str(s.get("status") or ""), str(s.get("status") or ""))
            rows.append([
                Paragraph(_esc(due), st["cell"]),
                Paragraph(_esc(s.get("dossier_file_number") or "—"), st["cell_bold"]),
                Paragraph(_esc(label), st["cell"]),
                Paragraph(_esc(stat_lbl), st["cell"]),
            ])
        elements.append(_report_table(
            rows,
            [usable_w * 0.20, usable_w * 0.14, usable_w * 0.50, usable_w * 0.16],
        ))

    # 4. Tâches urgentes ou en retard (14 jours)
    elements.append(Paragraph("Tâches urgentes ou en retard (14 jours)", st["h2"]))
    if not urgent_tasks:
        elements.append(Paragraph("Aucune tâche urgente ni en retard.", st["muted"]))
    else:
        rows = [[
            Paragraph("<b>Échéance</b>", st["cell_bold"]),
            Paragraph("<b>Dossier</b>", st["cell_bold"]),
            Paragraph("<b>Tâche</b>", st["cell_bold"]),
            Paragraph("<b>Priorité</b>", st["cell_bold"]),
        ]]
        for t in urgent_tasks:
            due = _fmt_date(t.get("due_date")) or "—"
            if t.get("overdue"):
                due = f"{due} (retard)"
            fn = str(t.get("dossier_number") or "").strip() or "Général"
            prio = _TASK_PRIORITY_LABELS.get(str(t.get("priority") or ""), "Normale")
            rows.append([
                Paragraph(_esc(due), st["cell"]),
                Paragraph(_esc(fn), st["cell_bold"]),
                Paragraph(_esc(t.get("title") or "Tâche"), st["cell"]),
                Paragraph(_esc(prio), st["cell"]),
            ])
        elements.append(_report_table(
            rows,
            [usable_w * 0.20, usable_w * 0.15, usable_w * 0.52, usable_w * 0.13],
        ))

    return _build_pdf(
        elements,
        doc_title="Tableau de bord et échéances du cabinet",
        footer_left="Athéna · Cabinet",
    )


def render_cabinet_repertoire_dossiers_pdf(
    *,
    dossier_rows: list[dict[str, Any]],
    generated_at: Optional[datetime] = None,
) -> bytes:
    """Render ``02 - Répertoire des dossiers actifs.pdf``."""
    st = _styles()
    usable_w = LETTER[0] - 32 * mm
    elements: list[Any] = [Paragraph("Répertoire des dossiers actifs", st["title"])]
    sub_parts = [f"{len(dossier_rows)} dossier(s) actif(s) ou en attente"]
    if generated_at is not None:
        sub_parts.append(f"Mis à jour : {_fmt_instant_mtl(generated_at)}")
    elements.append(Paragraph(_esc(" | ".join(sub_parts)), st["subtitle"]))
    elements.append(HRFlowable(width="100%", thickness=0.6, color=_RULE))
    elements.append(Spacer(1, 6))

    if not dossier_rows:
        elements.append(Paragraph("Aucun dossier actif ou en attente.", st["muted"]))
    else:
        rows = [[
            Paragraph("<b>Dossier</b>", st["cell_bold"]),
            Paragraph("<b>Client / Intitulé</b>", st["cell_bold"]),
            Paragraph("<b>Adverse / Procureur</b>", st["cell_bold"]),
            Paragraph("<b>Statut &amp; Étape</b>", st["cell_bold"]),
            Paragraph("<b>Prochaine échéance</b>", st["cell_bold"]),
            Paragraph("<b>Prescription</b>", st["cell_bold"]),
        ]]
        for d in dossier_rows:
            fn = str(d.get("file_number") or "—")
            client = str(d.get("client") or "").strip()
            title = str(d.get("title") or "").strip()
            client_cell = f"<b>{_esc(client)}</b><br/>{_esc(title)}" if (client and title) else _esc(client or title or "—")
            adv = str(d.get("opposing") or "").strip() or "—"
            stat = _DOSSIER_STATUS_LABELS.get(str(d.get("status") or ""), str(d.get("status") or ""))
            stage = str(d.get("stage") or "").strip()
            stat_cell = f"{_esc(stat)}<br/>{_esc(stage)}" if stage else _esc(stat or "—")
            next_due = str(d.get("next_deadline") or "").strip() or "—"
            presc_stat = _PRESCRIPTION_STATUS_LABELS.get(
                str(d.get("prescription_status") or ""),
                str(d.get("prescription_status") or "À vérifier"),
            )
            presc_date = _fmt_date(d.get("prescription_date"))
            presc_cell = f"{_esc(presc_stat)}<br/>{_esc(presc_date)}" if presc_date else _esc(presc_stat)
            rows.append([
                Paragraph(_esc(fn), st["cell_bold"]),
                Paragraph(client_cell, st["cell"]),
                Paragraph(_esc(adv), st["cell"]),
                Paragraph(stat_cell, st["cell"]),
                Paragraph(_esc(next_due), st["cell"]),
                Paragraph(presc_cell, st["cell"]),
            ])
        elements.append(_report_table(
            rows,
            [
                usable_w * 0.12,
                usable_w * 0.24,
                usable_w * 0.18,
                usable_w * 0.16,
                usable_w * 0.16,
                usable_w * 0.14,
            ],
        ))

    return _build_pdf(
        elements,
        doc_title="Répertoire des dossiers actifs",
        footer_left="Athéna · Cabinet",
    )


def render_cabinet_wip_ar_pdf(
    *,
    wip_rows: list[dict[str, Any]],
    invoice_rows: list[dict[str, Any]],
    total_wip_cents: int,
    total_ar_cents: int,
    generated_at: Optional[datetime] = None,
) -> bytes:
    """Render ``03 - Travaux en cours et comptes à recevoir.pdf``."""
    st = _styles()
    usable_w = LETTER[0] - 32 * mm
    elements: list[Any] = [
        Paragraph("Travaux en cours et comptes à recevoir", st["title"])
    ]
    sub_parts = [
        f"Non facturé : {format_cents_fr(int(total_wip_cents))}",
        f"À recevoir : {format_cents_fr(int(total_ar_cents))}",
    ]
    if generated_at is not None:
        sub_parts.append(f"Mis à jour : {_fmt_instant_mtl(generated_at)}")
    elements.append(Paragraph(_esc(" | ".join(sub_parts)), st["subtitle"]))
    elements.append(HRFlowable(width="100%", thickness=0.6, color=_RULE))
    elements.append(Spacer(1, 4))

    # 1. Travaux et déboursés non facturés par dossier
    elements.append(Paragraph("Travaux et déboursés non facturés", st["h2"]))
    if not wip_rows:
        elements.append(Paragraph("Aucun travail ni déboursé non facturé.", st["muted"]))
    else:
        rows = [[
            Paragraph("<b>Dossier</b>", st["cell_bold"]),
            Paragraph("<b>Client / Intitulé</b>", st["cell_bold"]),
            Paragraph("<b>Heures</b>", st["cell_bold_right"]),
            Paragraph("<b>Temps</b>", st["cell_bold_right"]),
            Paragraph("<b>Déboursés</b>", st["cell_bold_right"]),
            Paragraph("<b>Total</b>", st["cell_bold_right"]),
        ]]
        for r in wip_rows:
            rows.append([
                Paragraph(_esc(r.get("file_number") or "—"), st["cell_bold"]),
                Paragraph(_esc(r.get("label") or "—"), st["cell"]),
                Paragraph(_esc(_fmt_hours_fr(r.get("hours"))), st["cell_right"]),
                Paragraph(_esc(format_cents_fr(int(r.get("time_cents") or 0))), st["cell_right"]),
                Paragraph(_esc(format_cents_fr(int(r.get("expense_cents") or 0))), st["cell_right"]),
                Paragraph(f"<b>{_esc(format_cents_fr(int(r.get('total_cents') or 0)))}</b>", st["cell_right"]),
            ])
        elements.append(_report_table(
            rows,
            [
                usable_w * 0.13,
                usable_w * 0.37,
                usable_w * 0.10,
                usable_w * 0.13,
                usable_w * 0.13,
                usable_w * 0.14,
            ],
        ))

    # 2. Comptes à recevoir (factures envoyées et en retard)
    elements.append(Paragraph("Comptes à recevoir (factures envoyées et en retard)", st["h2"]))
    if not invoice_rows:
        elements.append(Paragraph("Aucune facture envoyée ou en retard.", st["muted"]))
    else:
        rows = [[
            Paragraph("<b>Facture</b>", st["cell_bold"]),
            Paragraph("<b>Dossier / Client</b>", st["cell_bold"]),
            Paragraph("<b>Émise / Échéance</b>", st["cell_bold"]),
            Paragraph("<b>Statut</b>", st["cell_bold"]),
            Paragraph("<b>Solde dû</b>", st["cell_bold_right"]),
        ]]
        for inv in invoice_rows:
            num = str(inv.get("invoice_number") or "—")
            fn = str(inv.get("dossier_file_number") or "").strip()
            client = str(inv.get("client_name") or "").strip()
            who = f"{fn} — {client}" if (fn and client) else (fn or client or "—")
            issued = _fmt_date(inv.get("date")) or "—"
            due = _fmt_date(inv.get("due_date")) or "—"
            days_late = int(inv.get("days_overdue") or 0)
            stat = "En retard" if inv.get("overdue") else "Envoyée"
            if days_late > 0:
                stat = f"{stat} ({days_late} j)"
            rows.append([
                Paragraph(_esc(num), st["cell_bold"]),
                Paragraph(_esc(who), st["cell"]),
                Paragraph(_esc(f"{issued} / {due}"), st["cell"]),
                Paragraph(_esc(stat), st["cell"]),
                Paragraph(f"<b>{_esc(format_cents_fr(int(inv.get('balance_cents') or 0)))}</b>", st["cell_right"]),
            ])
        elements.append(_report_table(
            rows,
            [
                usable_w * 0.15,
                usable_w * 0.35,
                usable_w * 0.21,
                usable_w * 0.15,
                usable_w * 0.14,
            ],
        ))

    return _build_pdf(
        elements,
        doc_title="Travaux en cours et comptes à recevoir",
        footer_left="Athéna · Cabinet",
    )
