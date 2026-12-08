"""Pure stdlib filename, MIME extension, and dossier-prefix helpers.

Shared across ``models/document``, ``services/courrier``, and
``services/miroir_onedrive`` without introducing cross-layer import cycles.
"""

from __future__ import annotations

import mimetypes
import os
import re

__all__ = [
    "EXTENSION_MIME_TYPES",
    "DOWNLOAD_EXTENSIONS",
    "DOSSIER_PREFIX_RE",
    "zip_component",
    "zip_entry_basename",
    "extraire_prefixe_dossier",
]

# Expected MIME type for each allowed extension (used to detect a
# mismatch between the sniffed content and the client-supplied name).
EXTENSION_MIME_TYPES = {
    # Documents & texte
    ".pdf": "application/pdf",
    ".doc": "application/msword",
    ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    ".xls": "application/vnd.ms-excel",
    ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    ".ppt": "application/vnd.ms-powerpoint",
    ".pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
    ".odt": "application/vnd.oasis.opendocument.text",
    ".ods": "application/vnd.oasis.opendocument.spreadsheet",
    ".odp": "application/vnd.oasis.opendocument.presentation",
    ".rtf": "application/rtf",
    ".txt": "text/plain",
    ".csv": "text/csv",
    ".md": "text/markdown",
    # Courriels
    ".eml": "message/rfc822",
    ".msg": "application/vnd.ms-outlook",
    # Images inertes (SVG/HTML strictement exclus)
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".png": "image/png",
    ".tiff": "image/tiff",
    ".tif": "image/tiff",
    ".heic": "image/heic",
    ".heif": "image/heif",
    ".webp": "image/webp",
    ".gif": "image/gif",
    ".bmp": "image/bmp",
    # Audio & vidéo
    ".mp3": "audio/mpeg",
    ".m4a": "audio/mp4",
    ".wav": "audio/wav",
    ".ogg": "audio/ogg",
    ".flac": "audio/flac",
    ".mp4": "video/mp4",
    ".mov": "video/quicktime",
    ".webm": "video/webm",
    ".mkv": "video/x-matroska",
    ".avi": "video/x-msvideo",
    # Archives inertes (jamais décompressées côté serveur)
    ".zip": "application/zip",
    ".7z": "application/x-7z-compressed",
    ".rar": "application/vnd.rar",
}

# Download-filename extensions, deterministic across platforms —
# mimetypes reads OS registries and may return ".jpe" for JPEG,
# ".mht"/None for rfc822/ms-outlook/heic/mkv depending on the host.
DOWNLOAD_EXTENSIONS = {
    "application/pdf": ".pdf",
    "application/msword": ".doc",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document": ".docx",
    "application/vnd.ms-excel": ".xls",
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet": ".xlsx",
    "application/vnd.ms-powerpoint": ".ppt",
    "application/vnd.openxmlformats-officedocument.presentationml.presentation": ".pptx",
    "application/vnd.oasis.opendocument.text": ".odt",
    "application/vnd.oasis.opendocument.spreadsheet": ".ods",
    "application/vnd.oasis.opendocument.presentation": ".odp",
    "application/rtf": ".rtf",
    "text/plain": ".txt",
    "text/csv": ".csv",
    "text/markdown": ".md",
    "message/rfc822": ".eml",
    "application/vnd.ms-outlook": ".msg",
    "image/jpeg": ".jpg",
    "image/png": ".png",
    "image/tiff": ".tiff",
    "image/heic": ".heic",
    "image/heif": ".heif",
    "image/webp": ".webp",
    "image/gif": ".gif",
    "image/bmp": ".bmp",
    "audio/mpeg": ".mp3",
    "audio/mp4": ".m4a",
    "audio/wav": ".wav",
    "audio/ogg": ".ogg",
    "audio/flac": ".flac",
    "video/mp4": ".mp4",
    "video/quicktime": ".mov",
    "video/webm": ".webm",
    "video/x-matroska": ".mkv",
    "video/x-msvideo": ".avi",
    "application/zip": ".zip",
    "application/x-7z-compressed": ".7z",
    "application/vnd.rar": ".rar",
}

# Caractères que l'extraction Windows refuse — un zip ou un miroir OneDrive
# avec ces caractères échoue à l'ouverture sous Windows.
_WINDOWS_HOSTILES = '<>:"/\\|?*'
_DOS_RESERVES = (
    {"CON", "PRN", "AUX", "NUL"}
    | {f"COM{i}" for i in range(1, 10)}
    | {f"LPT{i}" for i in range(1, 10)}
)

# Linear CWE-1333 regex: explicit ASCII character classes, zero nested quantifiers.
DOSSIER_PREFIX_RE = re.compile(r"\A([0-9]{4}-[0-9]{3})(?:\Z|[\s\-–—_])")


def zip_component(name: str) -> str:
    """Assainit UN segment de chemin (nom de dossier ou de fichier) pour Windows.

    Balayages linéaires, aucun regex (doctrine CWE-1333).
    """
    propre = "".join(
        ch for ch in str(name or "") if ord(ch) >= 32 and ord(ch) != 127
    )
    propre = "".join(
        "-" if ch in _WINDOWS_HOSTILES else ch for ch in propre
    )
    sortie: list[str] = []
    for ch in propre:
        if ch.isspace():
            if sortie and sortie[-1] == " ":
                continue
            sortie.append(" ")
        elif ch == "-" and sortie and sortie[-1] == "-":
            continue
        else:
            sortie.append(ch)
    propre = "".join(sortie).strip().rstrip(". ")
    if propre and propre.split(".", 1)[0].upper() in _DOS_RESERVES:
        propre = "_" + propre
    if not propre:
        return "sans-titre"
    if len(propre) > 150:
        base, ext = os.path.splitext(propre)
        garde = ext if len(ext) <= 10 else ""
        propre = (base[: 150 - len(garde)] + garde) if garde else propre[:150]
    return propre


def zip_entry_basename(doc: dict) -> str:
    """Nom de fichier d'une entrée d'archive ou miroir, avec garantie d'extension."""
    file_type = doc.get("file_type", "")
    nom = zip_component(
        doc.get("display_name") or doc.get("original_filename")
        or doc.get("filename") or "document"
    )
    connues = [e for e, m in EXTENSION_MIME_TYPES.items() if m == file_type]
    if not any(nom.lower().endswith(e) for e in connues):
        nom += (
            DOWNLOAD_EXTENSIONS.get(file_type)
            or (connues[0] if connues else "")
            or (mimetypes.guess_extension(file_type) or "")
        )
    return nom


def extraire_prefixe_dossier(nom: str) -> str:
    """Extract a leading ``AAAA-NNN`` dossier number from a folder display name."""
    match = DOSSIER_PREFIX_RE.match(str(nom or "").strip())
    return match.group(1) if match else ""
