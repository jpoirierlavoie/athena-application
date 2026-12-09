"""Quarantine-bucket storage for the portal (create-only; direct browser PUTs to GCS)."""

import json
import unicodedata
from datetime import datetime, timezone
from functools import lru_cache

from google.cloud import storage

from client.config import PORTAIL_BUCKET, PORTAIL_HOST

_NOM_MAX = 180


@lru_cache(maxsize=1)
def _bucket() -> storage.Bucket:
    return storage.Client().bucket(PORTAIL_BUCKET)


def assainir_nom(nom: str) -> str:
    """Sanitize client filename for the GCS object key (original name stays in envelope)."""
    nom = unicodedata.normalize("NFC", str(nom or ""))
    nom = nom.replace("\\", "_").replace("/", "_")
    nom = "".join(c for c in nom if unicodedata.category(c)[0] != "C")
    nom = nom.strip().strip(".")
    if len(nom) > _NOM_MAX:
        stem, dot, ext = nom.rpartition(".")
        if dot and 0 < len(ext) <= 10:
            nom = stem[: _NOM_MAX - len(ext) - 1] + "." + ext
        else:
            nom = nom[:_NOM_MAX]
    return nom or "document"


def horodatage_utc_compact() -> str:
    """Compact UTC timestamp for batch IDs (``YYYYMMDDTHHMMSS``)."""
    return datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S")


def ouvrir_session_reprenable(objet: str, content_type: str, size: int) -> str:
    """Open a GCS resumable-upload session binding session CORS origin and exact size."""
    blob = _bucket().blob(objet)
    return blob.create_resumable_upload_session(
        content_type=content_type,
        size=size,
        origin=f"https://{PORTAIL_HOST}",
    )


def ecrire_enveloppe(inv_id: str, batch: str, envelope: dict) -> None:
    """Write ``envelope.json`` create-only (``if_generation_match=0``; raises 412 on replay)."""
    blob = _bucket().blob(f"submissions/{inv_id}/{batch}/envelope.json")
    blob.upload_from_string(
        json.dumps(envelope, ensure_ascii=False, default=str),
        content_type="application/json",
        if_generation_match=0,
    )


def ecrire_objet_json(chemin: str, payload: dict) -> None:
    """Write a create-only JSON payload under ``submissions/`` (<= 1 level deep so upload reconciliation ignores it)."""
    if (
        not isinstance(chemin, str)
        or not chemin.startswith("submissions/")
        or ".." in chemin
        or chemin.count("/") > 2
        or chemin.endswith("/envelope.json")
    ):
        raise ValueError("Chemin de quarantaine invalide.")
    blob = _bucket().blob(chemin)
    blob.upload_from_string(
        json.dumps(payload, ensure_ascii=False, default=str),
        content_type="application/json",
        if_generation_match=0,
    )
