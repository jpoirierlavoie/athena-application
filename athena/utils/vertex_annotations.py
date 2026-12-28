"""Regional Vertex AI contextual OCR for composited annotated PDF pages.

Pure ``utils/`` module (imports neither Flask nor ``models/``). Uses App Engine
IAM credentials (``google.auth.default``) against the Montréal regional Vertex
AI endpoint (``northamerica-northeast1``) so privileged legal PDF pages remain
within Google Cloud's enterprise DPA with zero model training.
"""

from __future__ import annotations

import base64
from typing import Optional

import google.auth
from google.auth.transport import requests as auth_requests
import requests

__all__ = [
    "DEFAULT_VERTEX_LOCATION",
    "DEFAULT_VERTEX_MODEL",
    "MAX_PAGE_PDF_BYTES",
    "VertexAnnotationError",
    "transcribe_annotated_pdf_page",
]

DEFAULT_VERTEX_LOCATION = "northamerica-northeast1"
DEFAULT_VERTEX_MODEL = "gemini-2.5-flash"
MAX_PAGE_PDF_BYTES = 15 * 1024 * 1024
_CLOUD_PLATFORM_SCOPE = "https://www.googleapis.com/auth/cloud-platform"

_PROMPT_FR = (
    "Tu es l'assistant juridique de Me Jason Poirier Lavoie (litige civil au Québec). "
    "Cette page PDF contient du texte imprimé en noir et des annotations manuscrites "
    "ajoutées au stylet en BLEU FONCÉ (ainsi que d'éventuels surlignages jaunes).\n"
    "Pour chaque annotation manuscrite, encerclement, flèche, soulignement, biffure ou "
    "surlignage visible sur cette page :\n"
    "- **Élément visé :** identifie brièvement le passage imprimé, la ligne de tableau, "
    "le numéro de dossier, le numéro de facture, la tâche ou le montant visé.\n"
    "  - **Annotation manuscrite :** transcris fidèlement en français la note manuscrite "
    "ou le signe tracé sans rien inventer (écris [illisible] si un mot est illisible).\n"
    "Réponds uniquement en Markdown structuré (listes à puces, sans titre de page, sans "
    "balises HTML et sans préambule)."
)


class VertexAnnotationError(Exception):
    """Fail-closed Vertex AI error carrying only a machine reason and HTTP status."""

    def __init__(self, reason: str, *, status_code: Optional[int] = None) -> None:
        super().__init__(reason)
        self.reason = str(reason or "vertex_error")[:64]
        self.status_code = status_code


def _strip_outer_fences(text: str) -> str:
    cleaned = text.strip()
    if cleaned.startswith("```"):
        lines = cleaned.splitlines()
        if len(lines) >= 2 and lines[-1].strip() == "```":
            cleaned = "\n".join(lines[1:-1]).strip()
    return cleaned


def _endpoint_url(project_id: str, location: str, model: str) -> str:
    host = (
        "aiplatform.googleapis.com"
        if location == "global"
        else f"{location}-aiplatform.googleapis.com"
    )
    return (
        f"https://{host}/v1/projects/{project_id}/locations/{location}"
        f"/publishers/google/models/{model}:generateContent"
    )


def transcribe_annotated_pdf_page(
    page_pdf_bytes: bytes,
    *,
    project_id: str,
    page_number: int,
    document_label: str = "",
    location: str = DEFAULT_VERTEX_LOCATION,
    model: str = DEFAULT_VERTEX_MODEL,
    timeout: float = 25.0,
) -> str:
    """Transcribe dark-blue handwritten annotations + printed context on one PDF page."""
    pid = str(project_id or "").strip()
    if not pid:
        raise VertexAnnotationError("missing_project_id")
    if (
        not page_pdf_bytes
        or not page_pdf_bytes.startswith(b"%PDF")
        or len(page_pdf_bytes) > MAX_PAGE_PDF_BYTES
    ):
        raise VertexAnnotationError("invalid_page_pdf")

    try:
        creds, _ = google.auth.default(scopes=[_CLOUD_PLATFORM_SCOPE])
        creds.refresh(auth_requests.Request())
        token = str(getattr(creds, "token", "") or "").strip()
    except Exception:
        raise VertexAnnotationError("vertex_auth_failed") from None
    if not token:
        raise VertexAnnotationError("vertex_auth_failed")

    prompt = _PROMPT_FR
    if document_label:
        prompt = f"Document : {document_label} (page {int(page_number)}).\n\n{prompt}"

    payload = {
        "contents": [
            {
                "role": "user",
                "parts": [
                    {
                        "inlineData": {
                            "mimeType": "application/pdf",
                            "data": base64.b64encode(page_pdf_bytes).decode("ascii"),
                        }
                    },
                    {"text": prompt},
                ],
            }
        ],
        "generationConfig": {
            "temperature": 0.1,
            "maxOutputTokens": 2048,
        },
    }

    url = _endpoint_url(pid, str(location or DEFAULT_VERTEX_LOCATION).strip(), model)
    try:
        resp = requests.post(
            url,
            headers={
                "Authorization": f"Bearer {token}",
                "Content-Type": "application/json",
            },
            json=payload,
            timeout=float(timeout),
        )
    except requests.Timeout:
        raise VertexAnnotationError("vertex_timeout") from None
    except requests.RequestException:
        raise VertexAnnotationError("vertex_network_error") from None

    if resp.status_code != 200:
        raise VertexAnnotationError(
            f"vertex_http_{resp.status_code}",
            status_code=int(resp.status_code),
        )

    try:
        body = resp.json()
    except ValueError:
        raise VertexAnnotationError("vertex_invalid_json", status_code=200) from None

    candidates = body.get("candidates") if isinstance(body, dict) else None
    if not isinstance(candidates, list) or not candidates:
        raise VertexAnnotationError("empty_transcript", status_code=200)

    parts = ((candidates[0] or {}).get("content") or {}).get("parts") or []
    chunks = [
        str(p.get("text") or "")
        for p in parts
        if isinstance(p, dict) and p.get("text")
    ]
    transcript = _strip_outer_fences("\n".join(chunks))
    if not transcript:
        raise VertexAnnotationError("empty_transcript", status_code=200)
    return transcript
