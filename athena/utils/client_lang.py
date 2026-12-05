"""Shared client language normalization and dossier-level resolution (FR / EN).

Pure stdlib only — importable by both the main service and the isolated
client portal without importing ``models``, ``flask``, or ``config``.
"""

from __future__ import annotations

from typing import Iterable, Optional

VALID_CLIENT_LANGUAGES: tuple[str, ...] = ("fr", "en")

CLIENT_LANGUAGE_REQUIRED = (
    "Veuillez choisir la langue du client (français ou anglais)."
)


def normalize_client_language(raw: object) -> str:
    """Normalize a stored or submitted language tag to ``'fr'``, ``'en'``, or ``''``.

    Accepts exact ISO codes as well as regional CardDAV BCP-47 tags such as
    ``fr-CA`` or ``en_US``. Blank, ``'es'``, and unknown codes return ``''``
    so the lawyer must make an explicit FR/EN decision.
    """
    if not isinstance(raw, str):
        return ""
    val = raw.strip().lower()
    if not val:
        return ""
    if val == "fr" or val.startswith(("fr-", "fr_")):
        return "fr"
    if val == "en" or val.startswith(("en-", "en_")):
        return "en"
    return ""


def resolve_parties_client_language(
    parties: Iterable[Optional[dict]],
) -> str:
    """Resolve a single unambiguous FR/EN language across a dossier's clients.

    Returns ``'fr'`` or ``'en'`` only when at least one party is present and
    all supplied parties share that same normalized FR/EN language. Returns
    ``''`` when empty, any supplied party is ``None``/unreadable, any party
    lacks an FR/EN preference (including blank or ``'es'``), or co-clients
    have mixed preferences.
    """
    langs: set[str] = set()
    has_party = False
    for partie in parties:
        if not isinstance(partie, dict):
            return ""
        has_party = True
        norm = normalize_client_language(partie.get("language"))
        if not norm:
            return ""
        langs.add(norm)
    if not has_party or len(langs) != 1:
        return ""
    return next(iter(langs))


__all__ = [
    "CLIENT_LANGUAGE_REQUIRED",
    "VALID_CLIENT_LANGUAGES",
    "normalize_client_language",
    "resolve_parties_client_language",
]
