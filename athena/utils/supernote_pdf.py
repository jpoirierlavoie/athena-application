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
from datetime import date, datetime
from pathlib import Path
from typing import Any, Optional
from xml.sax.saxutils import escape

from reportlab.lib import colors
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
from utils.pdf_text import DocumentTextError

__all__ = [
    "FONT",
    "FONT_BOLD",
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
_MUTED = colors.HexColor("#4B5563")
_RULE = colors.HexColor("#D1D5DB")
_BAND = colors.HexColor("#F3F4F6")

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
        "h2": ParagraphStyle(
            "SNH2",
            parent=base["Heading1"],
            fontName=FONT_BOLD,
            fontSize=12,
            leading=15,
            textColor=_INK,
            spaceBefore=11,
            spaceAfter=4,
        ),
        "h3": ParagraphStyle(
            "SNH3",
            parent=base["Heading1"],
            fontName=FONT_BOLD,
            fontSize=10.5,
            leading=14,
            textColor=_INK,
            spaceBefore=7,
            spaceAfter=3,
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
        ),
        "cell_bold": ParagraphStyle(
            "SNCellBold",
            parent=base["Normal"],
            fontName=FONT_BOLD,
            fontSize=8.5,
            leading=11.5,
            textColor=_INK,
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
    cleaned = str(text or "").replace("\r\n", "\n").replace("\r", "\n")
    return escape(cleaned).replace("\n", "<br/>")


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

    elements: list[Any] = [Paragraph(escape(header_text), st["title"])]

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
        elements.append(Paragraph(escape(" | ".join(meta_bits)), st["subtitle"]))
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
    elements.append(Paragraph(escape(p_line), st["body"]))
    if p_notes:
        elements.append(Paragraph(_esc_multiline(p_notes), st["muted"]))

    # Sommaire
    sommaire = str(dossier.get("sommaire") or "").strip()
    if sommaire:
        elements.append(Paragraph("Sommaire du dossier", st["h2"]))
        elements.append(Paragraph(_esc_multiline(sommaire), st["body"]))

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
            block = [Paragraph(f"• <b>{escape(ttitle)}</b>", st["bullet"])]
            if badges:
                block.append(Paragraph(escape(" · ".join(badges)), st["muted"]))
            desc = str(t.get("description") or "").strip()
            if desc:
                block.append(Paragraph(_esc_multiline(desc), st["body"]))
            elements.append(KeepTogether(block))

    return _build_pdf(
        elements,
        doc_title=f"Aperçu — {header_text}",
        footer_left=f"Athéna · {fn}" if fn else "Athéna",
    )


def _markdown_to_flowables(text: str, st: dict[str, ParagraphStyle]) -> list[Any]:
    """Linear, XML-safe Markdown-to-Platypus conversion for e-ink reading."""
    flowables: list[Any] = []
    lines = str(text or "").replace("\r\n", "\n").replace("\r", "\n").split("\n")
    in_code = False
    code_buf: list[str] = []
    para_buf: list[str] = []

    def _flush_para() -> None:
        if not para_buf:
            return
        body = "<br/>".join(escape(line) for line in para_buf)
        flowables.append(Paragraph(body, st["body"]))
        para_buf.clear()

    def _flush_code() -> None:
        if not code_buf:
            return
        body = "<br/>".join(escape(line) for line in code_buf)
        flowables.append(Paragraph(body, st["code"]))
        code_buf.clear()

    for raw in lines:
        stripped = raw.strip()
        if stripped.startswith("```"):
            _flush_para()
            if in_code:
                _flush_code()
                in_code = False
            else:
                in_code = True
            continue
        if in_code:
            code_buf.append(raw)
            continue
        if not stripped:
            _flush_para()
            continue
        if stripped in ("---", "***", "___"):
            _flush_para()
            flowables.append(Spacer(1, 3))
            flowables.append(HRFlowable(width="100%", thickness=0.5, color=_RULE))
            flowables.append(Spacer(1, 5))
            continue
        if stripped.startswith("#"):
            hashes = len(stripped) - len(stripped.lstrip("#"))
            rest = stripped[hashes:].strip()
            if 1 <= hashes <= 6 and rest:
                _flush_para()
                style_key = "h2" if hashes <= 2 else "h3"
                flowables.append(Paragraph(escape(rest), st[style_key]))
                continue
        if stripped.startswith(("- ", "* ", "• ")):
            _flush_para()
            item_text = stripped[2:].strip()
            flowables.append(Paragraph(f"• {escape(item_text)}", st["bullet"]))
            continue
        if stripped.startswith("> "):
            _flush_para()
            flowables.append(Paragraph(escape(stripped[2:].strip()), st["muted"]))
            continue
        para_buf.append(raw.rstrip())

    _flush_para()
    _flush_code()
    return flowables


def render_note_pdf(
    note: dict[str, Any],
    *,
    file_number: str = "",
    category_label: str = "",
) -> bytes:
    """Render an Athena Note (including *Théorie de la cause*) as a ``Noto Serif`` PDF."""
    st = _styles()
    title = str(note.get("title") or "").strip() or "Note"
    elements: list[Any] = [Paragraph(escape(title), st["title"])]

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
        elements.append(Paragraph(escape(" | ".join(meta)), st["subtitle"]))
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
    elements: list[Any] = [Paragraph(escape(subject), st["title"])]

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
            Paragraph(f"<b>{escape(lbl)} :</b> {escape(val)}", st["muted"])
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
