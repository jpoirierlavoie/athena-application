"""Unit tests for e-ink Noto Serif PDF renderers (utils/supernote_pdf.py)."""

from __future__ import annotations

import io
import os
import sys
from datetime import datetime, timezone

from pypdf import PdfReader

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from utils.supernote_pdf import (  # noqa: E402
    render_cabinet_repertoire_dossiers_pdf,
    render_cabinet_tableau_bord_pdf,
    render_cabinet_wip_ar_pdf,
    render_courriel_pdf,
    render_dossier_apercu_pdf,
    render_note_pdf,
)


def _extract_pdf_text(pdf_bytes: bytes) -> str:
    assert pdf_bytes.startswith(b"%PDF-")
    assert b"Helvetica" not in pdf_bytes
    assert b"Courier" not in pdf_bytes
    reader = PdfReader(io.BytesIO(pdf_bytes))
    return "\n".join((page.extract_text() or "") for page in reader.pages)


def test_render_dossier_apercu_pdf_full_tasks_escaping_and_no_billing():
    dossier = {
        "file_number": "2026-014",
        "title": "Tremblay <A&B> c. Construction Nord",
        "status": "actif",
        "mandate_type": "judiciaire",
        "tribunal": "Cour supérieure",
        "district_judiciaire": "Montréal",
        "court_file_number": "500-17-123456-261",
        "clients": [
            {"id": "p1", "name": "Tremblay <A&B> Inc.", "roles": ["demandeur"], "avocat_name": ""},
        ],
        "opposing_parties": [
            {"id": "p2", "name": "Construction Nord Ltée", "roles": ["défendeur"], "avocat_name": "Me Gagnon"},
        ],
        "droit_action_date": datetime(2024, 5, 1, 0, 0, tzinfo=timezone.utc),
        "prescription_notes": "Vérifier interruption potentielle art. 2892 C.c.Q.",
        "sommaire": "Recours en vice caché sur fondation.",
        # Sensitive fields that MUST NEVER appear in the briefcase PDF:
        "hourly_rate": 35000,
        "trust_balance": 1250000,
    }
    prescription = {
        "status": "courante",
        "date_effective": datetime(2027, 5, 3, 0, 0, tzinfo=timezone.utc),
    }
    instance_protocol = {
        "protocol_type": "cs_ordinaire",
        "steps": [
            {
                "order": 1,
                "title": "Défense orale ou écrite",
                "cpc_reference": "art. 170 C.p.c.",
                "deadline_date": datetime(2026, 6, 15, 0, 0, tzinfo=timezone.utc),
                "status": "en_cours",
            },
        ],
    }
    long_title = (
        "Préparer l'interrogatoire préalable approfondi du représentant de "
        "Construction Nord sur les fissures de fondation"
    )
    open_tasks = [
        {
            "title": long_title,
            "status": "en_cours",
            "priority": "haute",
            "due_date": datetime(2026, 12, 31, 0, 0, tzinfo=timezone.utc),
            "description": "Revoir pièce P-4 <rapport d'ingénieur> & photos\nPréparer questions sur drainage.",
        },
    ]
    upcoming_hearings = [
        {
            "title": "Conférence de gestion",
            "hearing_type": "conférence_de_gestion",
            "modalite": "visioconférence",
            "location": "Salle 2.08",
            "start_datetime": datetime(2027, 1, 12, 14, 30, tzinfo=timezone.utc),
        },
    ]

    pdf_bytes = render_dossier_apercu_pdf(
        dossier,
        prescription=prescription,
        instance_protocol=instance_protocol,
        open_tasks=open_tasks,
        upcoming_hearings=upcoming_hearings,
        generated_at=datetime(2026, 12, 27, 21, 0, tzinfo=timezone.utc),
    )
    text = _extract_pdf_text(pdf_bytes)

    assert "2026-014" in text
    assert "Tremblay <A&B> Inc." in text
    assert "Me Gagnon" in text
    assert "500-17-123456-261" in text
    assert "2027-05-03" in text
    assert "Défense orale ou écrite" in text
    assert "Conférence de gestion" in text
    # Full untruncated task title + multi-line description are both rendered!
    assert "fissures de fondation" in text
    assert "Revoir pièce P-4 <rapport d'ingénieur> & photos" in text
    assert "Préparer questions sur drainage." in text
    # No billing or trust figures leaked
    assert "1250000" not in text
    assert "35000" not in text


def test_render_note_pdf_markdown_and_special_chars():
    note = {
        "title": "Théorie de la cause — <Test & Vérif>",
        "content": (
            "# Bloc A — Cadre procédural\n\n"
            "- Point 1 : art. 1458 C.c.Q.\n"
            "- Point 2 : montant < 85 000 $ & intérêts\n\n"
            "---\n\n"
            "```text\nLigne de code <br>\n```\n\n"
            "> Citation doctrinale\n"
        ),
        "dateless": True,
        "updated_at": datetime(2026, 12, 27, 19, 15, tzinfo=timezone.utc),
    }
    pdf_bytes = render_note_pdf(note, file_number="2026-014", category_label="Analyse")
    text = _extract_pdf_text(pdf_bytes)

    assert "Théorie de la cause — <Test & Vérif>" in text
    assert "Bloc A — Cadre procédural" in text
    assert "art. 1458 C.c.Q." in text
    assert "montant < 85 000 $ & intérêts" in text
    assert "Citation doctrinale" in text


def test_render_courriel_pdf_valid_and_malformed_eml():
    raw_eml = (
        b"From: Me Tremblay <tremblay@example.ca>\r\n"
        b"To: Me Poirier <jason@poirierlavoie.ca>\r\n"
        b"Date: Sun, 27 Dec 2026 10:00:00 -0500\r\n"
        b"Subject: =?utf-8?Q?Communication_de_pi=C3=A8ces_P-1_=C3=A0_P-3?=\r\n"
        b"Content-Type: text/plain; charset=utf-8\r\n"
        b"\r\n"
        b"Bonjour confr\xc3\xa8re,\r\n\r\n"
        b"Veuillez trouver ci-joint les pi\xc3\xa8ces demand\xc3\xa9es.\r\n"
    )
    pdf_bytes = render_courriel_pdf(raw_eml, display_name="Pièces", file_number="2026-014")
    text = _extract_pdf_text(pdf_bytes)
    assert "Communication de pièces P-1 à P-3" in text
    assert "tremblay@example.ca" in text
    assert "Veuillez trouver ci-joint" in text

    # Malformed / empty email fails gracefully into a readable fallback PDF
    fallback_pdf = render_courriel_pdf(
        b"", display_name="Courriel vide", file_number="2026-014"
    )
    fallback_text = _extract_pdf_text(fallback_pdf)
    assert "Courriel vide" in fallback_text


def test_render_note_pdf_full_markdown_tables_lists_links_and_glyph_normalization():
    note = {
        "title": "Théorie de la cause",
        "content": (
            "# Bloc A — Cadre procédural\n\n"
            "*Dossier : 2026-014 | Partie représentée : ☐ Demandeur ☑ Défendeur → Stratégie*\n\n"
            "## Parties et leur qualité\n\n"
            "| Partie | Rôle | Qualité / intérêt (art. 85 C.p.c.) | Solide ? |\n"
            "|--------|------|:-----------------------------------:|---------:|\n"
            "| **Tremblay Inc.** | Demandeur | Propriétaire de l'immeuble | ☐ |\n"
            "| Construction Nord | Défendeur | Entrepreneur général | ☑ |\n\n"
            "### Verrous préliminaires\n\n"
            "- ☐ **Prescription** — délai applicable *(3 ans : art. 2925 C.c.Q.)*\n"
            "    - Sous-point niveau 2 avec `art. 2892`\n"
            "        - Sous-point niveau 3 avec ***gras-italique*** et <del>ancien motif</del>\n"
            "- ☐ Intérêt pour agir\n\n"
            "#### Étapes ordonnées\n\n"
            "1. Première étape\n\n"
            "    Paragraphe de continuation dans l'élément 1.\n\n"
            "2. Deuxième étape : voir [CanLII](https://www.canlii.org/fr/qc/) et "
            "*[Voir l'original manuscrit (PDF)](/documents/12345678-abcd-ef01)*\n\n"
            "> Citation doctrinale sur plusieurs lignes\n"
            "> avec **emphase** et référence.\n\n"
            "```text\n"
            "def exemple():\n"
            "    return '<tag> & valeur'\n"
            "```\n"
        ),
        "dateless": True,
        "updated_at": datetime(2026, 12, 28, 14, 0, tzinfo=timezone.utc),
    }

    pdf_bytes = render_note_pdf(note, file_number="2026-014", category_label="Analyse")
    text = _extract_pdf_text(pdf_bytes)

    # Headings, table cells, lists, inline text, and code all rendered cleanly
    assert "Bloc A — Cadre procédural" in text
    assert "Tremblay Inc." in text
    assert "Entrepreneur général" in text
    assert "Prescription" in text
    assert "art. 2892" in text
    assert "gras-italique" in text
    assert "ancien motif" in text
    assert "Première étape" in text
    assert "Paragraphe de continuation dans l'élément 1." in text
    assert "Citation doctrinale sur plusieurs lignes" in text
    assert "<tag> & valeur" in text

    # Missing NotoSerif symbols normalized cleanly (no raw tofu codepoints)
    assert "☐" not in text
    assert "☑" not in text
    assert "→" not in text
    assert "[ ] Demandeur [x] Défendeur -> Stratégie" in text

    # Raw Markdown syntax is consumed, not printed literally
    assert "**Prescription**" not in text
    assert "**Tremblay Inc.**" not in text
    assert "### " not in text
    assert "|--------|" not in text
    assert "`art. 2892`" not in text

    # External URLs remain readable on e-ink; internal /documents/<uuid> paths are suppressed
    assert "CanLII" in text
    assert "https://www.canlii.org/fr/qc/" in text
    assert "Voir l'original manuscrit (PDF)" in text
    assert "/documents/12345678-abcd-ef01" not in text


def test_render_note_pdf_deep_nesting_and_adversarial_xml_chars():
    deep_quote = ("> " * 35) + "Citation profondément imbriquée avec **gras** & <angle> *isolé"
    note = {
        "title": "Test résilience < & >",
        "content": (
            f"{deep_quote}\n\n"
            "Texte avec astérisque * non fermé, 3 < 5 & 7 > 2, et [lien vide]().\n\n"
            "| A | B |\n"
            "|---|---|\n"
            "| 1 |\n"  # ragged row
        ),
        "dateless": True,
    }
    pdf_bytes = render_note_pdf(note)
    text = _extract_pdf_text(pdf_bytes)
    assert "Citation profondément imbriquée" in text
    assert "3 < 5 & 7 > 2" in text


def test_render_dossier_apercu_pdf_renders_markdown_in_sommaire_and_task_description():
    dossier = {
        "file_number": "2026-099",
        "title": "Dossier Markdown",
        "status": "actif",
        "sommaire": "Recours en **vice caché** :\n\n- ☐ Expertise fondation\n- ☑ Mise en demeure",
        "prescription_notes": "Interrompue par **demande introductive** (art. 2892 C.c.Q.).",
    }
    open_tasks = [
        {
            "title": "Préparer pièces",
            "status": "à_faire",
            "priority": "normale",
            "description": "Vérifier **Pièce P-4** :\n\n- Photos du drain\n- Rapport d'ingénieur",
        },
    ]
    pdf_bytes = render_dossier_apercu_pdf(dossier, open_tasks=open_tasks)
    text = _extract_pdf_text(pdf_bytes)

    assert "vice caché" in text
    assert "[ ] Expertise fondation" in text
    assert "[x] Mise en demeure" in text
    assert "Pièce P-4" in text
    assert "Photos du drain" in text
    assert "**vice caché**" not in text
    assert "**Pièce P-4**" not in text
    assert "☐" not in text
    assert "☑" not in text


def test_render_cabinet_firm_reports_pdf_noto_serif_and_formatting():
    now = datetime(2026, 12, 28, 18, 0, tzinfo=timezone.utc)

    # 1. Tableau de bord et échéances
    tb_pdf = render_cabinet_tableau_bord_pdf(
        upcoming_hearings=[{
            "start_datetime": datetime(2027, 1, 15, 14, 30, tzinfo=timezone.utc),
            "dossier_file_number": "2026-014",
            "title": "Conférence de gestion <CS>",
            "modalite": "visioconférence",
            "location": "Teams",
        }],
        urgent_tasks=[{
            "due_date": datetime(2026, 12, 30, 0, 0, tzinfo=timezone.utc),
            "dossier_number": "2026-014",
            "title": "Signifier mise en demeure",
            "priority": "haute",
            "overdue": False,
        }],
        urgent_steps=[{
            "deadline_date": datetime(2026, 12, 20, 0, 0, tzinfo=timezone.utc),
            "dossier_file_number": "2026-014",
            "title": "Défense écrite",
            "cpc_reference": "art. 170 C.p.c.",
            "status": "en_retard",
            "overdue": True,
        }],
        prescription_alerts=[{
            "file_number": "2026-014",
            "title": "Tremblay <A&B>",
            "status": "courante",
            "date_effective": datetime(2027, 2, 1, 0, 0, tzinfo=timezone.utc),
            "days_remaining": 35,
        }],
        generated_at=now,
    )
    tb_text = _extract_pdf_text(tb_pdf)
    assert "Tableau de bord et échéances du cabinet" in tb_text
    assert "Conférence de gestion <CS>" in tb_text
    assert "Signifier mise en demeure" in tb_text
    assert "Défense écrite (art. 170 C.p.c.)" in tb_text
    assert "Tremblay <A&B>" in tb_text

    # 2. Répertoire des dossiers actifs
    rep_pdf = render_cabinet_repertoire_dossiers_pdf(
        dossier_rows=[{
            "file_number": "2026-014",
            "client": "Tremblay Inc.",
            "title": "Vice caché fondation",
            "opposing": "Nord Ltée / Proc. : Me Gagnon",
            "status": "actif",
            "stage": "Interrogatoires",
            "next_deadline": "2027-01-15 — Conférence",
            "prescription_status": "interrompue",
            "prescription_date": datetime(2027, 5, 1, 0, 0, tzinfo=timezone.utc),
        }],
        generated_at=now,
    )
    rep_text = _extract_pdf_text(rep_pdf)
    assert "Répertoire des dossiers actifs" in rep_text
    assert "Tremblay Inc." in rep_text
    assert "Me Gagnon" in rep_text
    assert "Interrogatoires" in rep_text

    # 3. Travaux en cours et comptes à recevoir
    wip_pdf = render_cabinet_wip_ar_pdf(
        wip_rows=[{
            "file_number": "2026-014",
            "label": "Tremblay Inc. — Vice caché",
            "hours": 12.5,
            "time_cents": 437500,
            "expense_cents": 18550,
            "total_cents": 456050,
        }],
        invoice_rows=[{
            "invoice_number": "2026-019",
            "dossier_file_number": "2026-014",
            "client_name": "Tremblay Inc.",
            "date": datetime(2026, 11, 1, 0, 0, tzinfo=timezone.utc),
            "due_date": datetime(2026, 12, 1, 0, 0, tzinfo=timezone.utc),
            "overdue": True,
            "days_overdue": 27,
            "balance_cents": 325000,
        }],
        total_wip_cents=456050,
        total_ar_cents=325000,
        generated_at=now,
    )
    wip_text = _extract_pdf_text(wip_pdf)
    assert "Travaux en cours et comptes à recevoir" in wip_text
    assert "12,5 h" in wip_text
    assert "2026-019" in wip_text
    assert "En retard (27 j)" in wip_text
    assert "3 250,00 $" in wip_text or "3\xa0250,00 $" in wip_text
