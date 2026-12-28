"""Unit tests for e-ink Noto Serif PDF renderers (utils/supernote_pdf.py)."""

from __future__ import annotations

import io
import os
import sys
from datetime import datetime, timezone

from pypdf import PdfReader

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from utils.supernote_pdf import (  # noqa: E402
    render_courriel_pdf,
    render_dossier_apercu_pdf,
    render_note_pdf,
)


def _extract_pdf_text(pdf_bytes: bytes) -> str:
    assert pdf_bytes.startswith(b"%PDF-")
    assert b"Helvetica" not in pdf_bytes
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
