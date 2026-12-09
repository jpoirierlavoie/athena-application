"""Read-only gabarit slot/field resolution and validation.

Split from ``services.gabarits`` (which re-exports this module) so MCP read
tools like ``list_templates`` can import field resolution without reaching
any writer (pinned by ``tests/test_mcp_disclosure.py``). Every refusal raises
:class:`GenerationRefused` with a machine-stable ``reason``, French ``message``,
and ``field``.
"""

from __future__ import annotations

from dataclasses import dataclass, field as dc_field
from datetime import date
from typing import Collection, Mapping, Optional

from models.dossier import get_dossier
from models.partie import get_partie, get_parties_bulk
from utils.cabinet import cabinet_dict
from utils.deadlines import today_mtl
from utils.template_fields import (
    CATALOG,
    classify_placeholders,
    fallback_value,
    manual_default,
    manual_options,
    manual_value,
    normalize_lang,
    resolve_values,
)

# Per-kind ceilings enforced by refusal (value_too_long), never truncated;
# AUTO_MAX_CHARS matches dossier.sommaire (5000).
MANUAL_MAX_CHARS = 2000
AUTO_MAX_CHARS = 5000
MULTILINE_MAX_CHARS = 20000

FIELD_PREFIX = "champ__"

DOSSIER_NOT_FOUND = (
    "Le dossier sélectionné est introuvable. Fermez la fenêtre et réessayez."
)

_SLOT_LABELS = {
    "client": "Le client choisi",
    "adverse": "La partie adverse choisie",
    "destinataire": "Le destinataire choisi",
}


class GenerationRefused(Exception):
    """Refusal raised before any write (except ``save_uncertain`` when write outcome is unknown)."""

    def __init__(self, reason: str, message: str, field: str = "") -> None:
        super().__init__(message)
        self.reason = reason
        self.message = message
        self.field = field


# ── 1. Slots ─────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class SlotResolution:
    """The dossier and the party slots a generation fills from."""

    dossier: Optional[dict] = None
    dossier_id: str = ""
    client: Optional[dict] = None
    client_id: str = ""
    adverse: Optional[dict] = None
    adverse_id: str = ""
    destinataire: Optional[dict] = None
    destinataire_id: str = ""
    # The dossier's own entries (name snapshots) — what the popup's selects
    # offer — and every party document, for the role-scoped blocks.
    clients: list = dc_field(default_factory=list)
    opposing_parties: list = dc_field(default_factory=list)
    parties: dict = dc_field(default_factory=dict)


def _first_id(entries: Optional[list]) -> str:
    if entries:
        return entries[0].get("id", "") or ""
    return ""


def _entry_ids(entries: Optional[list]) -> list[str]:
    return [e.get("id") for e in (entries or []) if e.get("id")]


def dossier_parties(dossier: Optional[dict]) -> dict:
    """Bulk-load party docs for *dossier*'s role-scoped blocks (fail-open ``{}``)."""
    if not dossier:
        return {}
    ids = _entry_ids(dossier.get("clients")) + _entry_ids(
        dossier.get("opposing_parties"))
    return get_parties_bulk(ids) if ids else {}


def _refuse_slot(slot: str, reason: str, *, detail: str) -> GenerationRefused:
    return GenerationRefused(
        reason, f"{_SLOT_LABELS[slot]} {detail}", field=f"{slot}_id")


def resolve_slots(
    dossier_id: str = "",
    client_id: str = "",
    adverse_id: str = "",
    destinataire_id: str = "",
    *,
    lenient: bool = False,
    required_slots: Collection[str] = (),
    refuse_ambiguous: bool = False,
) -> SlotResolution:
    """Resolve dossier and party slots; raises :class:`GenerationRefused` unless ``lenient=True``."""
    dossier_id = (dossier_id or "").strip()
    client_id = (client_id or "").strip()
    adverse_id = (adverse_id or "").strip()
    destinataire_id = (destinataire_id or "").strip()

    dossier = get_dossier(dossier_id) if dossier_id else None
    if dossier is None:
        if dossier_id and not lenient:
            raise GenerationRefused("dossier_not_found", DOSSIER_NOT_FOUND,
                                    field="dossier_id")
        dossier_id = ""

    clients = (dossier or {}).get("clients", [])
    opposing = (dossier or {}).get("opposing_parties", [])
    if dossier:
        client_id = _dossier_slot(
            "client", client_id, clients, lenient=lenient,
            ambiguous=refuse_ambiguous and "client" in required_slots,
        )
        adverse_id = _dossier_slot(
            "adverse", adverse_id, opposing, lenient=lenient,
            ambiguous=refuse_ambiguous and "adverse" in required_slots,
        )
    elif adverse_id and not lenient:
        raise _refuse_slot("adverse", "slot_foreign", detail=(
            "ne peut pas être retenue sans dossier : choisissez d'abord le "
            "dossier. Rien n'a été généré."))
    else:
        # Without a dossier, client is a free contact pick and adverse has no fallback.
        adverse_id = ""

    client = get_partie(client_id) if client_id else None
    if client is None:
        if client_id and not dossier and not lenient:
            raise _refuse_slot("client", "slot_unknown", detail=(
                "est introuvable ou n'a pas pu être lu : rouvrez la fenêtre "
                "et choisissez-le de nouveau. Rien n'a été généré."))
        client_id = ""
    adverse = get_partie(adverse_id) if adverse_id else None
    destinataire = get_partie(destinataire_id) if destinataire_id else None
    if destinataire is None:
        if destinataire_id and not lenient:
            raise _refuse_slot("destinataire", "slot_unknown", detail=(
                "est introuvable ou n'a pas pu être lu : rouvrez la fenêtre "
                "et choisissez-le de nouveau. Rien n'a été généré."))
        destinataire_id = ""

    return SlotResolution(
        dossier=dossier,
        dossier_id=dossier_id,
        client=client,
        client_id=client_id,
        adverse=adverse,
        adverse_id=adverse_id,
        destinataire=destinataire,
        destinataire_id=destinataire_id,
        clients=list(clients),
        opposing_parties=list(opposing),
        parties=dossier_parties(dossier),
    )


def _dossier_slot(
    slot: str,
    chosen: str,
    entries: list,
    *,
    lenient: bool,
    ambiguous: bool,
) -> str:
    """The id a client/adverse slot takes on a dossier (see resolve_slots)."""
    valid = {e.get("id") for e in entries}
    if chosen:
        if chosen in valid:
            return chosen
        if lenient:
            return _first_id(entries)
        raise _refuse_slot(slot, "slot_foreign", detail=(
            "ne figure pas (ou plus) au dossier : rouvrez la fenêtre et "
            "choisissez de nouveau. Rien n'a été généré."))
    if ambiguous and len(_entry_ids(entries)) > 1:
        raise _refuse_slot(slot, "slot_ambiguous", detail=(
            "doit être précisé : le dossier en compte plusieurs. Rien n'a "
            "été généré."))
    return _first_id(entries)


PARTIES_UNREADABLE = (
    "La fiche d'une partie du dossier n'a pas pu être lue : réessayez dans "
    "un instant. Si le refus persiste, une partie inscrite au dossier est "
    "introuvable — le juriste doit vérifier les parties du dossier. Rien "
    "n'a été généré."
)


def require_parties_read(slots: SlotResolution) -> None:
    """Fail-closed check that every dossier-listed party loaded (used by non-interactive callers)."""
    if not slots.dossier:
        return
    listed = _entry_ids(slots.clients) + _entry_ids(slots.opposing_parties)
    loaded = slots.parties or {}
    unread = any(pid not in loaded for pid in listed)
    # A slot the dossier vouches for resolves to its first entry (or the
    # named one): an empty record there is a read that failed, not a choice.
    unread = unread or (
        bool(_first_id(slots.clients)) and slots.client is None
    ) or (
        bool(_first_id(slots.opposing_parties)) and slots.adverse is None
    )
    if unread:
        raise GenerationRefused(
            "parties_unreadable", PARTIES_UNREADABLE, field="dossier_id")


# ── 2. Auto values ───────────────────────────────────────────────────────


def _placeholders_for(template: dict, lang: str = "fr") -> list[str]:
    key = "en_placeholders" if normalize_lang(lang) == "en" else "placeholders"
    return [p for p in (template.get(key) or []) if isinstance(p, str)]


def resolve_auto_values(
    template: dict,
    slots: SlotResolution,
    *,
    firm: Optional[dict] = None,
    today: Optional[date] = None,
    lang: str = "fr",
) -> dict[str, str]:
    """The auto fields of *template* resolved server-side on *slots*.

    Only non-empty resolutions are present (a name absent from the result is
    unresolved). Pure over what *slots* already loaded, plus the firm
    profile — one keyed read of ``settings/cabinet``, fail-open.
    """
    norm_lang = normalize_lang(lang)
    kw = {"lang": "en"} if norm_lang == "en" else {}
    return resolve_values(
        _placeholders_for(template, norm_lang),
        dossier=slots.dossier,
        client=slots.client,
        adverse=slots.adverse,
        destinataire=slots.destinataire,
        firm=firm if firm is not None else cabinet_dict(),
        today=today or today_mtl(),
        parties=slots.parties,
        **kw,
    )


# ── 3. The fields ────────────────────────────────────────────────────────


def _is_multiline(value: str) -> bool:
    """True when *value* has blank-line blocks requiring a ``<textarea>`` (``<input>`` strips newlines)."""
    return "\n\n" in value.replace("\r\n", "\n")


def field_ceiling(kind: str, *, multiline: bool, resolved: str = "") -> int:
    """Max allowed character length for *kind* (auto fields allow at least their resolved value)."""
    own = len((resolved or "").replace("\r\n", "\n"))
    if kind == "auto":
        base = MULTILINE_MAX_CHARS if multiline else AUTO_MAX_CHARS
        return max(base, own)
    return MULTILINE_MAX_CHARS if multiline else MANUAL_MAX_CHARS


@dataclass(frozen=True)
class InventoryField:
    """One placeholder, as the connector may see it — never its value."""

    name: str
    kind: str                         # "auto" | "manual" | "passthrough"
    resolved: bool                    # auto: the server has a value on the slots
    ceiling: int                      # 0 for passthrough (never submitted)
    options: tuple = ()               # manual selects: (label, value) couples
    default: str = ""                 # manual fields' default, if any
    # auto: the party slot the value comes from (« dossier », « client »,
    # « adverse », « destinataire »), or "" for the firm and today's date —
    # which resolve whatever the slots.
    slot: str = ""


@dataclass(frozen=True)
class Inventory:
    fields: tuple = ()
    slots_required: tuple = ()


def _prompted(template: dict, lang: str = "fr"):
    """Yield ``(name, kind)`` in document order, re-classified live from placeholders."""
    placeholders = _placeholders_for(template, lang)
    classification = classify_placeholders(placeholders)
    auto_set = set(classification.auto)
    manual_set = set(classification.manual)
    for name in placeholders:
        if name in auto_set:
            yield name, "auto"
        elif name in manual_set:
            yield name, "manual"
        else:
            yield name, "passthrough"


def field_inventory(
    template: dict,
    slots: SlotResolution,
    *,
    resolved: Optional[Mapping[str, str]] = None,
    lang: str = "fr",
) -> Inventory:
    """Return placeholder kinds, resolved booleans, ceilings, and required slots (no values)."""
    norm_lang = normalize_lang(lang)
    if resolved is None:
        resolved = resolve_auto_values(template, slots, lang=norm_lang)
    classification = classify_placeholders(_placeholders_for(template, norm_lang))
    fields = []
    for name, kind in _prompted(template, lang=norm_lang):
        if kind == "passthrough":
            fields.append(InventoryField(name, kind, False, 0))
            continue
        if kind == "auto":
            value = resolved.get(name, "")
            canonical = classification.auto.get(name, "")
            fields.append(InventoryField(
                name, kind, bool(value),
                field_ceiling(kind, multiline=_is_multiline(value), resolved=value),
                slot=(CATALOG.get(canonical) or ("",))[0] or "",
            ))
            continue
        fields.append(InventoryField(
            name, kind, False, field_ceiling(kind, multiline=False),
            options=tuple(manual_options(name, lang=norm_lang) or ()),
            default=manual_default(name, lang=norm_lang),
        ))
    return Inventory(fields=tuple(fields),
                     slots_required=tuple(sorted(classification.slots_required)))


def form_fields(
    template: dict, resolved: Mapping[str, str], *, lang: str = "fr"
) -> list[dict]:
    """The popup's field list: one dict per AUTO or MANUAL placeholder, with
    the value to prefill; passthrough placeholders are not form fields."""
    norm_lang = normalize_lang(lang)
    fields = []
    for name, kind in _prompted(template, lang=norm_lang):
        if kind == "passthrough":
            continue
        value = resolved.get(name, "")
        options = None
        if kind == "manual":
            options = manual_options(name, lang=norm_lang)
            if not value:
                value = manual_default(name, lang=norm_lang)
        multiline = _is_multiline(value)
        fields.append({
            "name": name, "kind": kind, "value": value,
            "options": options, "multiline": multiline,
            # The input's maxlength: the browser refuses a user edit past
            # it (the server refuses past the same number).
            "ceiling": field_ceiling(
                kind, multiline=multiline,
                resolved=value if kind == "auto" else ""),
        })
    return fields


def passthrough_fields(template: dict, *, lang: str = "fr") -> list[str]:
    return classify_placeholders(_placeholders_for(template, lang)).passthrough


# ── 4. Submitted values ──────────────────────────────────────────────────


def values_from_submission(
    template: dict,
    submitted: Mapping[str, str],
    *,
    resolved: Optional[Mapping[str, str]] = None,
    lang: str = "fr",
) -> tuple[dict[str, str], int]:
    """Validate and normalize web-submitted field values; omit passthroughs for Word."""
    norm_lang = normalize_lang(lang)
    resolved = resolved or {}
    values: dict[str, str] = {}
    missing = 0
    for name, kind in _prompted(template, lang=norm_lang):
        if kind == "passthrough":
            continue  # leave {{name}} in the output for Word
        raw = submitted.get(name, "") or ""
        measured = raw.replace("\r\n", "\n")
        ceiling = field_ceiling(
            kind, multiline="\n" in measured,
            resolved=resolved.get(name, "") if kind == "auto" else "",
        )
        if len(measured) > ceiling:
            raise GenerationRefused("value_too_long", (
                f"Le champ « {name} » dépasse la longueur permise "
                f"({ceiling} caractères) : raccourcissez-le. Rien n'a été "
                "généré."), field=name)
        if kind == "auto":
            value = raw.strip()
            if not value:
                value = fallback_value(name, is_auto=True, lang=norm_lang)
                missing += 1
        else:
            options = manual_options(name, lang=norm_lang)
            if options and raw.strip() and raw.strip() not in {v for _, v in options}:
                raise GenerationRefused("manual_option_invalid", (
                    f"La valeur du champ « {name} » ne figure pas dans la "
                    "liste proposée. Rouvrez la fenêtre et choisissez une "
                    "option."), field=name)
            value = manual_value(name, raw, lang=norm_lang)
            # Compare against the marker itself rather than sniffing its
            # prefix: a legitimate value could one day begin the same way.
            if value == fallback_value(name, is_auto=False, lang=norm_lang):
                missing += 1
        values[name] = value
    return values, missing


# Connector fill limits (pinned against MCP input schema).
BLOCS_MAX_ITEMS = 12
CHAMPS_MANUELS_MAX_ITEMS = 12
BLOC_MAX_CHARS = 20_000
BLOCS_TOTAL_MAX_CHARS = 60_000
CHAMP_MANUEL_MAX_CHARS = MANUAL_MAX_CHARS

# Characters utils/docx_fill._CONTROL_RE would strip silently; refused on connector input.
_CONTROL_CHARS = frozenset(
    [chr(c) for c in range(32) if chr(c) not in ("\t", "\n", "\r")]
    + [chr(c) for c in range(0xD800, 0xE000)] + ["\ufffe", "\uffff"])
_NOTHING = "Rien n'a été généré."


def markdown_problem(text: str) -> str:
    """Check formatted OOXML for brace re-substitution (``sigils``) or ``unformattable`` nesting."""
    from utils.markdown_docx import markdown_to_ooxml  # lazy — pure module

    try:
        ooxml = markdown_to_ooxml(text)
    except Exception:
        return "unformattable"
    if "{{" in ooxml or "}}" in ooxml:
        return "sigils"
    return ""


def _refuse_markdown(problem: str, where: str, *, field: str) -> GenerationRefused:
    if problem == "unformattable":
        return GenerationRefused("markdown_unformattable", (
            f"{where} ne peut pas être mis en forme (imbrication de listes "
            "ou de citations trop profonde) : simplifiez-le, ou envoyez-le "
            f"sans markdown. {_NOTHING}"), field=field)
    return GenerationRefused("value_refused", (
        f"{where} produirait « {{{{ » ou « }}}} » une fois mis en forme (une "
        "accolade échappée « \\{ » ou une entité « &#123; » donne une "
        "accolade) : l'application le lirait comme un champ à remplir et y "
        f"imprimerait des données du dossier. Retirez-les. {_NOTHING}"),
        field=field)


@dataclass(frozen=True)
class ConnectorValues:
    """What a connector fill hands the engine, and what it can report —
    names and counts, never a value."""

    values: dict = dc_field(default_factory=dict)
    rich_values: dict = dc_field(default_factory=dict)
    auto_resolved: tuple = ()          # auto names the server resolved
    auto_missing: tuple = ()           # → « [CHAMP MANQUANT : …] »
    manual_missing: tuple = ()         # → « [À COMPLÉTER : …] »
    blocs_plain: tuple = ()            # supplied, filled as paragraphs
    blocs_markdown: tuple = ()         # supplied, sent to the rich path
    blocs_open: tuple = ()             # passthrough names nobody supplied


def _names_fr(names) -> str:
    names = [f"« {n} »" for n in names]
    return ", ".join(names) if names else "aucun"


def _text_problem(text: str, ceiling: int) -> str:
    """The reason code a supplied text is refused for, or ``""``."""
    if not text.strip():
        return "blank"
    if len(text.replace("\r\n", "\n")) > ceiling:
        return "too_long"
    if "{{" in text or "}}" in text:
        return "sigils"
    if any(ch in _CONTROL_CHARS for ch in text):
        return "control"
    return ""


def _refuse_text(problem: str, where: str, ceiling: int, *, field: str) -> GenerationRefused:
    if problem == "too_long":
        return GenerationRefused("value_too_long", (
            f"{where} dépasse {ceiling} caractères : découpez-le, ou "
            f"rédigez la suite dans Word. {_NOTHING}"), field=field)
    if problem == "sigils":
        # Subsequent fill passes rescan inserted XML and would re-substitute {{...}}.
        return GenerationRefused("value_refused", (
            f"{where} contient « {{{{ » ou « }}}} » : l'application les "
            "lirait comme un champ à remplir et y imprimerait des données du "
            f"dossier. Retirez-les. {_NOTHING}"), field=field)
    if problem == "control":
        return GenerationRefused("value_refused", (
            f"{where} contient un caractère invisible, que le "
            f"document ne peut pas porter : retirez-le. {_NOTHING}"),
            field=field)
    return GenerationRefused("value_refused", (
        f"{where} est vide : omettez-le plutôt — il restera tel quel pour "
        f"Word. {_NOTHING}"), field=field)


def values_for_connector(
    template: dict,
    resolved: Mapping[str, str],
    *,
    blocs: list,
    manuels: list,
    lang: str = "fr",
) -> ConnectorValues:
    """Validate connector-supplied blocs and manual fields and merge with server-resolved auto values."""
    norm_lang = normalize_lang(lang)
    placeholders = _placeholders_for(template, lang=norm_lang)
    classification = classify_placeholders(placeholders)
    auto_names = set(classification.auto)
    manual_names = set(classification.manual)
    passthrough = [n for n in placeholders
                   if n not in auto_names and n not in manual_names]

    if len(blocs) > BLOCS_MAX_ITEMS:
        raise GenerationRefused("too_many_items", (
            f"`blocs` : {BLOCS_MAX_ITEMS} blocs au plus par appel "
            f"({len(blocs)} reçus). {_NOTHING}"), field="blocs")
    if len(manuels) > CHAMPS_MANUELS_MAX_ITEMS:
        raise GenerationRefused("too_many_items", (
            f"`champs_manuels` : {CHAMPS_MANUELS_MAX_ITEMS} champs au plus "
            f"par appel ({len(manuels)} reçus). {_NOTHING}"),
            field="champs_manuels")

    supplied: dict[str, tuple[str, bool]] = {}      # bloc name → (text, md)
    seen_at: dict[str, str] = {}                    # name → where first named
    total = 0
    for position, entry in enumerate(blocs, start=1):
        where = f"Le bloc n° {position}"
        name = str((entry or {}).get("nom") or "")
        if name in auto_names:
            raise GenerationRefused("bloc_unknown", (
                f"{where} désigne « {name} », un champ que l'application "
                f"remplit elle-même depuis le dossier : retirez-le. {_NOTHING}"),
                field=name)
        if name in manual_names:
            raise GenerationRefused("bloc_unknown", (
                f"{where} désigne « {name} », un champ manuel : passez-le "
                f"dans `champs_manuels`. {_NOTHING}"), field=name)
        if name not in passthrough:
            raise GenerationRefused("bloc_unknown", (
                f"{where} ne désigne aucun bloc de ce gabarit. Blocs à "
                f"rédiger : {_names_fr(passthrough)}. Écrivez le nom "
                "exactement comme list_templates (avec template_id) le "
                f"rapporte — la casse compte. {_NOTHING}"), field="blocs")
        if name in seen_at:
            raise GenerationRefused("bloc_conflict", (
                f"{where} et {seen_at[name]} désignent le même bloc "
                f"« {name} » : un bloc se rédige une seule fois. {_NOTHING}"),
                field=name)
        seen_at[name] = where.replace("Le bloc", "le bloc")
        text = (entry or {}).get("contenu")
        text = text if isinstance(text, str) else ""
        problem = _text_problem(text, BLOC_MAX_CHARS)
        if problem:
            raise _refuse_text(problem, where, BLOC_MAX_CHARS, field=name)
        markdown = bool((entry or {}).get("markdown", False))
        if markdown:
            problem = markdown_problem(text)
            if problem:
                raise _refuse_markdown(problem, where, field=name)
        total += len(text.replace("\r\n", "\n"))
        supplied[name] = (text, markdown)
    if total > BLOCS_TOTAL_MAX_CHARS:
        raise GenerationRefused("value_too_long", (
            f"`blocs` : {total} caractères au total, au-delà de "
            f"{BLOCS_TOTAL_MAX_CHARS} par appel. Rédigez le reste dans Word, "
            f"ou générez en deux documents. {_NOTHING}"), field="blocs")

    manual_supplied: dict[str, str] = {}
    for position, entry in enumerate(manuels, start=1):
        where = f"Le champ manuel n° {position}"
        name = str((entry or {}).get("nom") or "")
        if name not in manual_names:
            if name in passthrough:
                detail = (f"désigne « {name} », un bloc : passez-le dans "
                          "`blocs`.")
            elif name in auto_names:
                detail = (f"désigne « {name} », un champ que l'application "
                          "remplit elle-même : retirez-le.")
            else:
                detail = ("ne désigne aucun champ manuel de ce gabarit. "
                          f"Champs manuels : {_names_fr(sorted(manual_names))}.")
            raise GenerationRefused("manual_unknown",
                                    f"{where} {detail} {_NOTHING}",
                                    field="champs_manuels")
        if name in seen_at:
            raise GenerationRefused("bloc_conflict", (
                f"{where} et {seen_at[name]} désignent le même champ "
                f"« {name} » : nommez-le une seule fois. {_NOTHING}"),
                field=name)
        seen_at[name] = where.replace("Le champ", "le champ")
        raw = (entry or {}).get("valeur")
        raw = raw if isinstance(raw, str) else ""
        if raw.strip():
            problem = _text_problem(raw, CHAMP_MANUEL_MAX_CHARS)
            if problem:
                raise _refuse_text(problem, where, CHAMP_MANUEL_MAX_CHARS,
                                   field=name)
        options = manual_options(name, lang=norm_lang)
        if options and raw.strip() and raw.strip() not in {v for _, v in options}:
            raise GenerationRefused("manual_option_invalid", (
                f"La valeur du champ manuel « {name} » ne figure pas dans sa "
                f"liste. Valeurs admises : {_names_fr(v for _, v in options)} "
                f"(list_templates les rapporte). {_NOTHING}"), field=name)
        manual_supplied[name] = raw

    values: dict[str, str] = {}
    rich_values: dict[str, str] = {}
    auto_resolved, auto_missing, manual_missing = [], [], []
    for name in placeholders:
        if name in auto_names:
            value = str(resolved.get(name) or "")
            if value:
                auto_resolved.append(name)
            else:
                value = fallback_value(name, is_auto=True, lang=norm_lang)
                auto_missing.append(name)
            values[name] = value
        elif name in manual_names:
            value = manual_value(name, manual_supplied.get(name, ""), lang=norm_lang)
            if value == fallback_value(name, is_auto=False, lang=norm_lang):
                manual_missing.append(name)
            values[name] = value
        elif name in supplied:
            text, markdown = supplied[name]
            if markdown:
                rich_values[name] = text
            else:
                values[name] = text
        # else: passthrough nobody supplied — left verbatim for Word.
    return ConnectorValues(
        values=values,
        rich_values=rich_values,
        auto_resolved=tuple(auto_resolved),
        auto_missing=tuple(auto_missing),
        manual_missing=tuple(manual_missing),
        blocs_plain=tuple(n for n in passthrough
                          if n in supplied and not supplied[n][1]),
        blocs_markdown=tuple(n for n in passthrough
                             if n in supplied and supplied[n][1]),
        blocs_open=tuple(n for n in passthrough if n not in supplied),
    )
