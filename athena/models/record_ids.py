"""Whether a caller's id can name ONE top-level record.

Kept dependency-free to avoid circular imports between ``models.document``
and ``models.dossier``; re-exported as ``document.is_addressable_id``.
"""

# Firestore ceiling on a document id.
_FIRESTORE_ID_MAX_BYTES = 1500


def is_addressable_id(value: object) -> bool:
    """True when *value* is a valid single top-level Firestore document id.

    Rejects slashes (preventing paths into subcollections like ``analyses``),
    ``.`` / ``..``, ``__.*__`` reserved ids, and ids over 1 500 UTF-8 bytes so
    unaddressable caller ids fail as absence rather than store RPC errors.
    """
    if not isinstance(value, str) or not value or "/" in value:
        return False
    if value in (".", ".."):
        return False
    if len(value) >= 4 and value.startswith("__") and value.endswith("__"):
        return False
    try:
        encoded = value.encode("utf-8")   # a lone surrogate is not UTF-8
    except UnicodeEncodeError:
        return False
    return len(encoded) <= _FIRESTORE_ID_MAX_BYTES
