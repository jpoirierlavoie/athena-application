"""Field catalog and resolution for ``.docx`` template generation (pure, no Firestore/Flask).

Placeholder taxonomy:
* **auto** — resolved from the catalog (``dossier.*``, ``client.*``,
  ``adverse.*``, ``destinataire.*``, ``cabinet.*``, ``date.*``) directly or via
  :data:`FLAT_ALIASES`. Matched **case-insensitively**; ALL-CAPS names upper-case
  the resolved value (legal headings).
* **manual** — short letter-metadata fields in :data:`MANUAL_FIELDS` prompted at
  generation time.
* **passthrough** — everything else (free-form blocks, ``{{civilité}}``,
  ``{{salutations}}``, unknown names): kept verbatim for Word completion.
"""

from dataclasses import dataclass, field
from datetime import date
from typing import Callable, Optional

from utils import civilite, contact_roles, taxonomie
from utils.format_en import (
    format_cents_en,
    format_date_en,
    format_rate_en,
)
from utils.format_fr import format_cents_fr, format_rate_fr
from utils.recours import PRESCRIPTION_LABELS, compute_class
from utils.validators import format_phone_display

VALID_LANGUAGES = ("fr", "en")


def normalize_lang(lang: object) -> str:
    """Return ``'en'`` when *lang* selects English, else ``'fr'``."""
    return "en" if str(lang or "").strip().lower() == "en" else "fr"

# ── Vocabulary ──────────────────────────────────────────────────────────

# Feminine forms of litigation roles (``autre`` does not inflect and stays omitted).
_ROLE_FEMININ = {
    "demandeur": "demanderesse",
    "défendeur": "défenderesse",
    "demandeur reconventionnel": "demanderesse reconventionnelle",
    "défendeur reconventionnel": "défenderesse reconventionnelle",
    "intervenant": "intervenante",
    "mis en cause": "mise en cause",
    "appelant": "appelante",
    "intimé": "intimée",
    "requérant": "requérante",
}

# Capitalized display label for the client's litigation role (mirrors
# models.dossier.PARTY_ROLE_LABELS — kept local so this module stays
# importable without the Firestore client; pinned equal by test).
_ROLE_LABEL = {
    "demandeur": "Demandeur",
    "défendeur": "Défendeur",
    "demandeur reconventionnel": "Demandeur reconventionnel",
    "défendeur reconventionnel": "Défendeur reconventionnel",
    "mis en cause": "Mis en cause",
    "intervenant": "Intervenant",
    "appelant": "Appelant",
    "intimé": "Intimé",
    "requérant": "Requérant",
    "autre": "Autre",
}

# Mirrors of the models.dossier label maps — kept local for the same reason as
# _ROLE_LABEL (Firestore-free import). KEEP IN SYNC with models/dossier.py
# (MANDATE_TYPE_LABELS / FEE_TYPE_LABELS).
#
# There is NO domaine mirror: utils.taxonomie is Firestore-free, so both this
# module and models/dossier.py import DOMAINE_LABELS from it directly. That is
# the shape to prefer — a mirror drifts silently and asymmetrically (the detail
# card would show the new label while every generated .docx showed
# « [CHAMP MANQUANT : …] », because _dossier_labelled returns None on a key it
# does not know).
_MANDATE_TYPE_LABEL = {
    "judiciaire": "Judiciaire (ad litem)",
    "service_conseils": "Service-conseils",
    "general": "Général",
    "special": "Spécial",
}
_FEE_TYPE_LABEL = {
    "hourly": "Horaire",
    "flat": "Forfaitaire",
    "contingency": "Contingence",
    "mixed": "Mixte",
    # Rate-less arrangements → format_honoraires renders the label alone.
    "pro_bono": "Pro bono",
    "aide_juridique": "Aide juridique",
}

_ROLE_LABEL_EN = {
    "demandeur": "Plaintiff",
    "défendeur": "Defendant",
    "demandeur reconventionnel": "Plaintiff in cross-demand",
    "défendeur reconventionnel": "Defendant in cross-demand",
    "mis en cause": "Impleaded party",
    "intervenant": "Intervenor",
    "appelant": "Appellant",
    "intimé": "Respondent",
    "requérant": "Applicant",
    "autre": "Other",
}

_MANDATE_TYPE_LABEL_EN = {
    "judiciaire": "Litigation (ad litem)",
    "service_conseils": "Advisory",
    "general": "General",
    "special": "Special",
}

_FEE_TYPE_LABEL_EN = {
    "hourly": "Hourly",
    "flat": "Flat fee",
    "contingency": "Contingency",
    "mixed": "Mixed",
    "pro_bono": "Pro bono",
    "aide_juridique": "Legal aid",
}

_PRESCRIPTION_LABEL_EN = {
    "": "Undefined",
    "5_jours": "5 days",
    "10_jours": "10 days",
    "15_jours": "15 days",
    "30_jours": "30 days",
    "45_jours": "45 days",
    "60_jours": "60 days",
    "90_jours": "90 days",
    "3_mois": "3 months",
    "6_mois": "6 months",
    "9_mois": "9 months",
    "1_an": "1 year",
    "2_ans": "2 years",
    "3_ans": "3 years",
    "5_ans": "5 years",
    "7_ans": "7 years",
    "10_ans": "10 years",
    "30_ans": "30 years",
    "imprescriptible": "Imprescriptible",
    "autre": "Other / to be determined",
}

_PREFIX_EN = {
    "M.": "Mr.",
    "Mme": "Ms.",
    "Me": "Mtre",
    "Dr": "Dr.",
    "Dre": "Dr.",
    "Pr": "Prof.",
    "Pre": "Prof.",
    "L'hon.": "The Hon.",
}

_COURT_EN = {
    "Cour supérieure": "Superior Court",
    "Cour du Québec": "Court of Québec",
    "Cour d'appel": "Court of Appeal",
    "Cour des petites créances": "Small Claims Division",
    "Tribunal administratif": "Administrative Tribunal",
    # Administrative & federal forums (models/reference._FORUMS)
    "Tribunal administratif du Québec": "Administrative Tribunal of Québec",
    "Tribunal administratif du travail": "Administrative Labour Tribunal",
    "Tribunal administratif du logement": "Administrative Housing Tribunal",
    "Tribunal administratif des marchés financiers": "Financial Markets Administrative Tribunal",
    "Tribunal administratif de déontologie policière": "Administrative Tribunal of Police Ethics",
    "Commission d'accès à l'information": "Commission on Access to Information",
    "Commission de la fonction publique": "Public Service Commission",
    "Commission de protection du territoire agricole du Québec": "Québec Agricultural Land Protection Commission",
    "Commission des transports du Québec": "Québec Transport Commission",
    "Commission municipale du Québec": "Québec Municipal Commission",
    "Commission québécoise des libérations conditionnelles": "Québec Parole Board",
    "Bureau des présidents des conseils de discipline": "Office of the Chairs of Disciplinary Councils",
    "Régie de l'énergie": "Régie de l'énergie",
    "Régie des alcools, des courses et des jeux": "Régie des alcools, des courses et des jeux",
    "Régie des marchés agricoles et alimentaires du Québec": "Régie des marchés agricoles et alimentaires du Québec",
    "Régie du bâtiment du Québec": "Régie du bâtiment du Québec",
    "Cour fédérale": "Federal Court",
    "Cour d'appel fédérale": "Federal Court of Appeal",
    "Cour canadienne de l'impôt": "Tax Court of Canada",
    "Cour suprême du Canada": "Supreme Court of Canada",
}

_COMPETENCE_EN = {
    "Chambre civile": "Civil Division",
    "Chambre familiale": "Family Division",
    "Division générale": "General Division",
    "Recours collectifs": "Class Actions",
    "Tribunal des professions": "Professions Tribunal",
    "Chambre criminelle et pénale": "Criminal and Penal Division",
    "Chambre criminelle": "Criminal Division",
    "Chambre commerciale": "Commercial Division",
    "Procédures non contentieuses": "Non-Contentious Proceedings",
    "Division des petites créances": "Small Claims Division",
    "Procès de novo": "Trials De Novo",
    "Appels divers": "Miscellaneous Appeals",
    "Tribunal des droits de la personne": "Human Rights Tribunal",
    "Appel en matière administrative": "Administrative Appeals",
    "Infractions statutaires fédérales": "Federal Statutory Offences",
    "Dossiers G.R.C.": "R.C.M.P. Files",
    "Shérif": "Sheriff",
}

_DOMAINE_LABEL_EN = {
    "REC": "Debt recovery",
    "CON": "Contractual liability",
    "RCV": "Civil liability",
    "RES": "Restitution and quasi-contracts",
    "GAG": "Creditor protection",
    "IMM": "Real and immovable property",
    "CST": "Construction",
    "COR": "Corporate and commercial",
    "HYP": "Security and hypothecary recourses",
    "FAI": "Bankruptcy and insolvency",
    "FAM": "Family law",
    "SUC": "Successions and persons",
    "DEC": "Declaratory, homologation, recognition",
    "CJP": "Judicial review and extraordinary remedies",
    "INJ": "Injunctions and provisional measures",
    "EXE": "Execution and post-judgment",
    "TRN": "Transport and cargo",
    "ADM": "Administrative and statutory recourses",
    "TRV": "Labour and employment",
    "APP": "Appeals",
}

# Professional/supplier roles preferring work address, from utils/contact_roles.py.
_WORK_PREFERRED_ROLES = contact_roles.WORK_PREFERRED_ROLES

_FRENCH_MONTHS = (
    "janvier", "février", "mars", "avril", "mai", "juin", "juillet",
    "août", "septembre", "octobre", "novembre", "décembre",
)

# Sentinel value of the « print nothing » choice. It cannot be the empty
# string: an untouched select also submits "", and the two must stay
# distinguishable — choosing « (aucune mention) » prints nothing, while
# leaving the field alone prints the loud « [À COMPLÉTER : …] » marker.
EMPTY_OPTION_VALUE = "__aucune__"

# Manual letter-metadata fields prompted in the popup. An ``options`` entry is a
# bare string or ``(label, value)`` when display differs from emitted value
# (e.g. ``(aucune mention)`` using ``EMPTY_OPTION_VALUE``). Use :func:`manual_options`.
MANUAL_FIELDS: dict[str, dict] = {
    "procédure": {"default": "", "options": None},
    "disposition": {"default": "", "options": None},
    "privilège": {
        "default": "",
        "options": [
            "SOUS TOUTES RÉSERVES",
            "SOUS TOUTES RÉSERVES ET SANS PRÉJUDICE",
            "SANS PRÉJUDICE",
            "PERSONNEL ET CONFIDENTIEL",
            "CONFIDENTIEL",
            "PRIVILÉGIÉ ET CONFIDENTIEL",
            "—",
            ("(aucune mention)", EMPTY_OPTION_VALUE),
        ],
    },
    "transmission_lettre": {
        "default": "",
        "options": ["courriel", "huissier", "poste recommandée", "télécopieur"],
    },
    "objet_lettre": {"default": "", "options": None},
    "pièces_jointes": {"default": "Aucune", "options": None},
    "référence_externe": {"default": "", "options": None},
}

_MANUAL_FIELDS_EN: dict[str, dict] = {
    "privilège": {
        "default": "",
        "options": [
            "UNDER ALL RESERVATIONS",
            "WITHOUT PREJUDICE",
            "WITHOUT PREJUDICE AND UNDER ALL RESERVATIONS",
            "PRIVATE AND CONFIDENTIAL",
            "CONFIDENTIAL",
            "PRIVILEGED AND CONFIDENTIAL",
            "—",
            ("(none)", EMPTY_OPTION_VALUE),
        ],
    },
    "transmission_lettre": {
        "default": "",
        "options": ["email", "bailiff", "registered mail", "fax"],
    },
    "pièces_jointes": {"default": "None", "options": None},
}

# Case-insensitive index over MANUAL_FIELDS, mirroring _CATALOG_CI/_ALIAS_CI
# below. Before it existed, `classify_placeholders` matched manual fields by
# exact equality while auto fields matched case-insensitively — so a gabarit
# writing {{PRIVILÈGE}} (which is how the mention is actually printed on a
# letter) fell through to passthrough and never got its select, while
# {{transmission_lettre}} beside it did. Both correspondence gabarits in
# production hit exactly that.
_MANUAL_CI: dict[str, str] = {name.lower(): name for name in MANUAL_FIELDS}


def manual_spec(name: str, lang: str = "fr") -> Optional[dict]:
    """The :data:`MANUAL_FIELDS` spec for *name*, matched case-insensitively.

    ``None`` when *name* is not a manual field. Every reader goes through
    this — a bare ``MANUAL_FIELDS[name]`` raises ``KeyError`` on the very
    spellings the case-insensitive classifier now accepts.
    """
    canonical = _MANUAL_CI.get(name.lower())
    if not canonical:
        return None
    if normalize_lang(lang) == "en" and canonical in _MANUAL_FIELDS_EN:
        return _MANUAL_FIELDS_EN[canonical]
    return MANUAL_FIELDS[canonical]


def manual_options(name: str, lang: str = "fr") -> Optional[list[tuple[str, str]]]:
    """The ``(label, value)`` choices for *name*, or ``None`` when free text.

    Normalizes the two accepted shapes so callers never branch on them.
    """
    spec = manual_spec(name, lang=lang)
    if spec is None or not spec["options"]:
        return None
    return [
        (opt, opt) if isinstance(opt, str) else (opt[0], opt[1])
        for opt in spec["options"]
    ]


def manual_default(name: str, lang: str = "fr") -> str:
    """Default value for manual field *name* in *lang*."""
    return (manual_spec(name, lang=lang) or {}).get("default", "") or ""


def manual_value(name: str, raw: str = "", lang: str = "fr") -> str:
    """The value a manual placeholder should print: *raw*, else its default,
    else the visible ``[À COMPLÉTER : …]`` / ``[TO COMPLETE : …]`` marker.

    Applies the ALL-CAPS rule that :func:`resolve_values` applies to auto
    fields, so ``{{TRANSMISSION_LETTRE}}`` prints ``COURRIEL`` and
    ``{{transmission_lettre}}`` prints ``courriel`` — one option list serving
    a capitalised letterhead heading and an inline sentence alike.

    :data:`EMPTY_OPTION_VALUE` prints nothing, which is why it is a sentinel
    rather than ``""``: an untouched field submits ``""`` too, and that means
    « not filled in », not « no mention applies ».
    """
    norm_lang = normalize_lang(lang)
    value = (raw or "").strip()
    if value == EMPTY_OPTION_VALUE:
        return ""
    if not value:
        value = manual_default(name, lang=norm_lang)
    if not value:
        return fallback_value(name, is_auto=False, lang=norm_lang)
    return value.upper() if is_uppercase_name(name) else value


def is_uppercase_name(name: str) -> bool:
    """True when *name* has at least one letter and no lowercase letter.

    Drives the case-matching rule: an ALL-CAPS placeholder (``{{TRIBUNAL}}``)
    gets its resolved value upper-cased so it matches a legal-heading style.
    """
    return any(c.isalpha() for c in name) and name == name.upper()


def french_long_date(d: date) -> str:
    """Format a date in long French form (``1er`` for the first day of the month)."""
    day = "1er" if d.day == 1 else str(d.day)
    return f"{day} {_FRENCH_MONTHS[d.month - 1]} {d.year}"


def long_date(d: date, lang: str = "fr") -> str:
    """Locale-aware long date (French or English)."""
    return format_date_en(d) if normalize_lang(lang) == "en" else french_long_date(d)


def fallback_value(name: str, is_auto: bool, lang: str = "fr") -> str:
    """Visible placeholder for a missing value (generation never fails on missing data)."""
    if normalize_lang(lang) == "en":
        if is_auto:
            return f"[MISSING FIELD: {name}]"
        return f"[TO COMPLETE: {name}]"
    if is_auto:
        return f"[CHAMP MANQUANT : {name}]"
    return f"[À COMPLÉTER : {name}]"


# ── Partie helpers ──────────────────────────────────────────────────────

def _prefix_for_lang(prefix: object, lang: str) -> str:
    text = civilite.as_text(prefix)
    if not text or normalize_lang(lang) != "en":
        return text
    return _PREFIX_EN.get(text, text)


def _translate_prefixed_name(name: str, lang: str) -> str:
    """Translate the leading civility prefix of a stored snapshot name for EN."""
    if not name or normalize_lang(lang) != "en":
        return name
    prefix, rest = civilite.split_prefix(name)
    if not prefix:
        return name
    en_prefix = _PREFIX_EN.get(prefix, prefix)
    return f"{en_prefix} {rest}".strip() if rest else en_prefix


def _display_name(partie: dict, lang: str = "fr") -> str:
    """Full name WITH the honorific — what models.partie.display_name
    returns (both read ``utils.civilite.full_name``).

    Used only by the ``…_avec_civilite`` twin fields; the default name
    fields use :func:`_nom_bare`. Never the honorific suffix.
    """
    if normalize_lang(lang) == "en" and partie.get("type") != "organization":
        prefix = _prefix_for_lang(partie.get("prefix", ""), "en")
        first = civilite.as_text(partie.get("first_name", ""))
        last = civilite.as_text(partie.get("last_name", ""))
        parts = [p for p in (prefix, first, last) if p]
        return " ".join(parts)
    return civilite.full_name(partie, honorific=True)


def _nom_bare(partie: dict) -> str:
    """Full name WITHOUT the honorific — the DEFAULT for ``…nom_complet``.

    A person cited in a procedure is named bare ("Jean Tremblay"); the
    civility is opt-in via the ``…_avec_civilite`` twin field. Organizations
    have no honorific, so this equals their legal name.
    """
    return civilite.full_name(partie, honorific=False)


def _strip_civility_prefix(name: str) -> str:
    """Drop a leading title of ``utils.civilite`` from a display name.

    The demandeur/défendeur position fields resolve from the stored snapshot
    name (which already carries the title), so the default strips it; the
    ``_avec_civilite`` twin keeps it.
    """
    return civilite.strip_prefix(name)


_ADDRESS_COMPONENTS = ("street", "unit", "city", "province", "postal_code", "country")


def _address_component(value) -> str:
    """Coerce ONE stored address component to a string.

    The CardDAV PUT path can store a LIST here: vobject parses an ADR
    component carrying an unescaped comma (a known bug in non-DavX5 clients)
    as a Python list, and ``models/partie`` sanitizes only str values — so
    the list is committed silently. A bare ``.strip()`` then raises
    ``AttributeError`` and takes the whole caller down: a generated document,
    an entire MCP contact page, or — worst — the portal's accusé de réception,
    whose at-most-once marker is already committed by the time the letter is
    rendered. Mirrors ``mcp.handlers._addr_str``.
    """
    if isinstance(value, list):
        return ", ".join(str(v) for v in value).strip()
    return str(value or "").strip()


def _address_block(partie: dict, prefix: str) -> dict[str, str]:
    """The six components of ONE address block (``address``/``work_address``)."""
    return {
        k: _address_component(partie.get(f"{prefix}_{k}"))
        for k in _ADDRESS_COMPONENTS
    }


def _selected_address(partie: dict) -> tuple[dict[str, str], bool]:
    """Return ``(address_fields, is_work)`` using role preference with fallback.

    Tries the role-preferred block first, falling back to the other block if
    usable address fields are absent (handles organizations stored in ``address_*``
    via portal vs. ``work_address_*`` via firm forms).
    """
    prefer_work = partie.get("contact_role") in _WORK_PREFERRED_ROLES
    order = ("work_address", "address") if prefer_work else ("address", "work_address")
    blocks = [(prefix, _address_block(partie, prefix)) for prefix in order]
    # Street first — the original guard's exact criterion, and what
    # _adresse_civique / _one_line_address require; city second, so a partial
    # block still feeds {{…ville}} rather than nothing at all.
    for criterion in ("street", "city"):
        for prefix, addr in blocks:
            if addr[criterion]:
                return addr, prefix == "work_address"
    return blocks[0][1], blocks[0][0] == "work_address"


def selected_address(partie: dict) -> dict[str, str]:
    """The address block a document should use for *partie* — the ONE authority.

    Public so the portal's accusé de réception, the MCP connector and the
    contact exports read the same arbitration the gabarits do. This module
    stays Firestore-free, so it is importable from anywhere (the reverse —
    putting the rule in ``models.partie`` — would make it unusable here).
    """
    return _selected_address(partie)[0]


def uses_work_block(partie: dict) -> bool:
    """True when :func:`selected_address` chose the ``work_address`` block.

    Natural persons default to personal coordinates (so client correspondence
    does not go to an employer) unless holding a professional/supplier role in
    ``_WORK_PREFERRED_ROLES``; the other block acts as fallback.
    """
    return _selected_address(partie)[1]


def _phone_order(partie: dict) -> tuple[str, ...]:
    """The phone fields in the order the selected block calls for.

    An organization keeps the work line first, whatever the block — its
    number lives in ``phone_work`` (the form offers no other).
    """
    if partie.get("type") == "organization" or uses_work_block(partie):
        return ("phone_work", "phone_cell", "phone_home")
    return ("phone_cell", "phone_home", "phone_work")


def selected_phone(partie: dict) -> str:
    """The number to call or print for *partie*, as stored (E.164) — the
    same authority as the address and the email; ``""`` when none."""
    for key in _phone_order(partie):
        number = (partie.get(key) or "").strip()
        if number:
            return number
    return ""


def selected_email(partie: dict) -> str:
    """The email that goes with :func:`selected_address` — same authority.

    ``""`` when the contact has none, so a caller can render a blank cell
    rather than guess a prefix (the contact exports read the personal field
    raw and therefore showed every organization as email-less).
    """
    return _courriel(partie) or ""


def _adresse_civique(addr: dict[str, str]) -> Optional[str]:
    if not addr["street"]:
        return None
    if addr["unit"]:
        return f"{addr['street']}, {addr['unit']}"
    return addr["street"]


def _one_line_address(addr: dict[str, str]) -> Optional[str]:
    """Format ``"{street}, {unit, }{city} ({province}) {postal}"``, appending non-Canada country."""
    if not addr["street"] or not addr["city"]:
        return None
    out = f"{addr['street']}, "
    if addr["unit"]:
        out += f"{addr['unit']}, "
    out += addr["city"]
    if addr["province"]:
        out += f" ({addr['province']})"
    if addr["postal_code"]:
        out += f" {addr['postal_code']}"
    if addr["country"] and addr["country"] != "Canada":
        out += f", {addr['country']}"
    return out


def _telephone(partie: dict) -> Optional[str]:
    """The number that goes with the selected block (:func:`selected_phone`),
    formatted. Was work-first for everyone: a client's letters printed the
    employer's switchboard."""
    number = selected_phone(partie)
    if not number:
        return None
    try:
        return format_phone_display(number)
    except Exception:
        return number


# ── Resolution context ──────────────────────────────────────────────────

@dataclass
class _Context:
    dossier: Optional[dict]
    client: Optional[dict]
    adverse: Optional[dict]
    destinataire: Optional[dict]
    firm: dict
    today: date
    # id -> full partie doc, for the role-scoped party families. The dossier's
    # clients[]/opposing_parties[] entries are NAME SNAPSHOTS and carry no
    # address, so the caller loads the documents (models.partie.get_parties_bulk)
    # and injects them — this module must not import models.*. Absent or empty
    # simply degrades a party block to names alone; it never raises.
    parties: dict = field(default_factory=dict)
    lang: str = "fr"


def _dossier_field(key: str) -> Callable[[_Context], Optional[str]]:
    def resolver(ctx: _Context) -> Optional[str]:
        if not ctx.dossier:
            return None
        return ctx.dossier.get(key) or None

    return resolver


def _dossier_translated(
    key: str, en_map: dict[str, str]
) -> Callable[[_Context], Optional[str]]:
    def resolver(ctx: _Context) -> Optional[str]:
        if not ctx.dossier:
            return None
        value = ctx.dossier.get(key) or ""
        if not value:
            return None
        if normalize_lang(ctx.lang) == "en":
            return en_map.get(value, value)
        return value

    return resolver


def _dossier_court_file_number(ctx: _Context) -> Optional[str]:
    if not ctx.dossier:
        return None
    value = ctx.dossier.get("court_file_number") or ""
    if not value:
        return None
    if normalize_lang(ctx.lang) == "en" and value == "Préjudiciaire":
        return "Pre-litigation"
    return value


def _dossier_role(ctx: _Context) -> Optional[str]:
    if not ctx.dossier:
        return None
    role = ctx.dossier.get("role") or ""
    if not role:
        return None
    if normalize_lang(ctx.lang) == "en":
        label = _ROLE_LABEL_EN.get(role)
        return label.lower() if label else role
    return role


def _dossier_money(key: str) -> Callable[[_Context], Optional[str]]:
    """Resolver for a dossier money field (integer cents) → fr-CA or en-CA string."""
    def resolver(ctx: _Context) -> Optional[str]:
        if not ctx.dossier:
            return None
        cents = ctx.dossier.get(key)
        if cents is None:
            return None
        if normalize_lang(ctx.lang) == "en":
            return format_cents_en(int(cents))
        return format_cents_fr(int(cents))

    return resolver


def _dossier_percent(key: str) -> Callable[[_Context], Optional[str]]:
    """Resolver for a dossier rate field (basis points) → fr-CA or en-CA percent."""
    def resolver(ctx: _Context) -> Optional[str]:
        if not ctx.dossier:
            return None
        bps = ctx.dossier.get(key)
        if bps is None:
            return None
        if normalize_lang(ctx.lang) == "en":
            return format_rate_en(int(bps), 100)
        return format_rate_fr(int(bps), 100)

    return resolver


def _dossier_date(key: str) -> Callable[[_Context], Optional[str]]:
    """Resolver for a dossier date field (midnight-UTC datetime) → long
    date, using the stored UTC calendar date (no Montréal shift)."""
    def resolver(ctx: _Context) -> Optional[str]:
        if not ctx.dossier:
            return None
        value = ctx.dossier.get(key)
        if value is None or not hasattr(value, "year"):
            return None
        return long_date(value, ctx.lang)

    return resolver


def _dossier_classe(ctx: _Context) -> Optional[str]:
    """Value class (Roman numeral I–IV) computed from dossier.valeur."""
    if not ctx.dossier:
        return None
    return compute_class(ctx.dossier.get("valeur"))


def _dossier_prescription(ctx: _Context) -> Optional[str]:
    """Label of the dossier's prescription type (unset → unresolved)."""
    if not ctx.dossier:
        return None
    ptype = ctx.dossier.get("prescription_type") or ""
    if not ptype:
        return None
    if normalize_lang(ctx.lang) == "en":
        return _PRESCRIPTION_LABEL_EN.get(ptype)
    return PRESCRIPTION_LABELS.get(ptype)


def _dossier_domaine(ctx: _Context) -> Optional[str]:
    """Label of the dossier's domaine (unset → unresolved)."""
    if not ctx.dossier:
        return None
    code = ctx.dossier.get("domaine") or ""
    if not code:
        return None
    if normalize_lang(ctx.lang) == "en":
        return _DOMAINE_LABEL_EN.get(code) or taxonomie.DOMAINE_LABELS.get(code)
    return taxonomie.DOMAINE_LABELS.get(code)


def _dossier_action(ctx: _Context) -> Optional[str]:
    """The action as « Libellé [CODE] » — what a procedure cites."""
    if not ctx.dossier:
        return None
    return taxonomie.action_label(ctx.dossier.get("action") or "") or None


def _action_attr(attr: str) -> Callable[[_Context], Optional[str]]:
    """Resolver for one field of the dossier's taxonomy action."""

    def resolver(ctx: _Context) -> Optional[str]:
        if not ctx.dossier:
            return None
        action = taxonomie.get_action(ctx.dossier.get("action") or "")
        return getattr(action, attr) or None if action else None

    return resolver


def _role_feminin(ctx: _Context) -> Optional[str]:
    if not ctx.dossier:
        return None
    role = ctx.dossier.get("role") or ""
    if normalize_lang(ctx.lang) == "en":
        label = _ROLE_LABEL_EN.get(role)
        return label.lower() if label else None
    return _ROLE_FEMININ.get(role)


def _role_label(ctx: _Context) -> Optional[str]:
    """Capitalized display label of the client's litigation role."""
    if not ctx.dossier:
        return None
    role = ctx.dossier.get("role") or ""
    if normalize_lang(ctx.lang) == "en":
        return _ROLE_LABEL_EN.get(role)
    return _ROLE_LABEL.get(role)


def _dossier_labelled(
    key: str, labels: dict[str, str], en_labels: Optional[dict[str, str]] = None,
) -> Callable[[_Context], Optional[str]]:
    """Resolver mapping a dossier enum field to its label (unset → None)."""
    def resolver(ctx: _Context) -> Optional[str]:
        if not ctx.dossier:
            return None
        raw = ctx.dossier.get(key) or ""
        if normalize_lang(ctx.lang) == "en" and en_labels is not None:
            return en_labels.get(raw) or None
        return labels.get(raw) or None

    return resolver


def format_honoraires_parts(
    dossier: Optional[dict], *, lang: str = "fr"
) -> Optional[tuple[str, str]]:
    """(type label, rate part) for the fee arrangement, or None.

    ("Horaire", "250,00 $/h"), ("Mixte", "250,00 $/h + 5 000,00 $ + 25 %"),
    ("Pro bono", "") — the rate part is "" for the rate-less types or when no
    component has a stored value. The dossier detail « Mandat » card renders
    the two parts itself (rate greyed in parentheses); gabarits get them
    joined by :func:`format_honoraires`.
    """
    if not dossier:
        return None
    is_en = normalize_lang(lang) == "en"
    fee_type = dossier.get("fee_type") or ""
    label = (_FEE_TYPE_LABEL_EN if is_en else _FEE_TYPE_LABEL).get(fee_type)
    if not label:
        return None
    parts: list[str] = []
    hourly = dossier.get("hourly_rate")
    flat = dossier.get("flat_fee")
    percent = dossier.get("contingency_percent")
    fmt_cents = format_cents_en if is_en else format_cents_fr
    fmt_rate = format_rate_en if is_en else format_rate_fr
    per_hour = "/hr" if is_en else "/h"
    if fee_type in ("hourly", "mixed") and hourly:
        parts.append(f"{fmt_cents(int(hourly))}{per_hour}")
    if fee_type in ("flat", "mixed") and flat:
        parts.append(fmt_cents(int(flat)))
    if fee_type in ("contingency", "mixed") and percent:
        parts.append(fmt_rate(int(percent), 100))
    return label, " + ".join(parts)


def format_honoraires(dossier: Optional[dict], *, lang: str = "fr") -> Optional[str]:
    """« Type d'honoraires et taux » as one string, or None.

    « Horaire — 250,00 $/h », « Forfaitaire — 5 000,00 $ »,
    « Contingence — 25 % », « Mixte — 250,00 $/h + 5 000,00 $ + 25 % ». A
    component with no stored value is omitted; a type with none of them → the
    label alone. This joined form is the gabarit {{dossier.honoraires}} —
    keep its format stable; the detail card composes the parts itself.
    """
    parts = format_honoraires_parts(dossier, lang=lang)
    if parts is None:
        return None
    label, rate = parts
    return f"{label} — {rate}" if rate else label


def retention_date(closed_date):
    """Dossier document-retention date = closure date + 7 years, or None.

    Feb-29 closures fall back to Feb-28 of the target year. Shared with the
    dossier detail « Mandat » card (routes.dossiers). Indicative only — never a
    legal deadline. Preserves the input's UTC calendar date (no Montréal shift).
    """
    if not closed_date or not hasattr(closed_date, "year"):
        return None
    try:
        return closed_date.replace(year=closed_date.year + 7)
    except ValueError:
        return closed_date.replace(year=closed_date.year + 7, day=28)


def _dossier_honoraires(ctx: _Context) -> Optional[str]:
    return format_honoraires(ctx.dossier, lang=ctx.lang)


def _dossier_retention(ctx: _Context) -> Optional[str]:
    if not ctx.dossier:
        return None
    rd = retention_date(ctx.dossier.get("closed_date"))
    return long_date(rd, ctx.lang) if rd else None


def _sides(ctx: _Context) -> tuple[Optional[list], Optional[list], Optional[dict], Optional[dict]]:
    """(demandeur names[], défendeur names[], demandeur partie, défendeur partie).

    Positions derive from ``dossier.role`` (client is demandeur/défendeur; other
    roles stay unresolved). Representative partie comes from the corresponding
    slot selection (client/adverse).
    """
    if not ctx.dossier:
        return None, None, None, None
    role = ctx.dossier.get("role")
    clients = ctx.dossier.get("clients") or []
    opposing = ctx.dossier.get("opposing_parties") or []
    if role == "demandeur":
        return clients, opposing, ctx.client, ctx.adverse
    if role == "défendeur":
        return opposing, clients, ctx.adverse, ctx.client
    return None, None, None, None


def _joined_names(
    entries: Optional[list], *, with_civility: bool = False, lang: str = "fr"
) -> Optional[str]:
    """Join a side's party names for {{dossier.demandeur}}/{{…defendeur}}.

    The stored snapshot name carries the honorific (models.partie.display_name
    prepends the prefix). By DEFAULT a procedure intitulé names the party
    bare, so the civility is stripped; the ``…_avec_civilite`` twin passes
    ``with_civility=True`` to keep (and translate for EN) it.
    """
    if not entries:
        return None
    names = []
    for e in entries:
        raw = e.get("name", "")
        if not raw:
            continue
        if with_civility:
            names.append(_translate_prefixed_name(raw, lang))
        else:
            names.append(_strip_civility_prefix(raw))
    names = [n.strip() for n in names if n and n.strip()]
    return ", ".join(names) if names else None


def _side_names(index: int, *, with_civility: bool = False) -> Callable[[_Context], Optional[str]]:
    def resolver(ctx: _Context) -> Optional[str]:
        return _joined_names(_sides(ctx)[index], with_civility=with_civility, lang=ctx.lang)

    return resolver


def _side_address(index: int) -> Callable[[_Context], Optional[str]]:
    def resolver(ctx: _Context) -> Optional[str]:
        partie = _sides(ctx)[index + 2]
        if not partie:
            return None
        addr, _ = _selected_address(partie)
        return _one_line_address(addr)

    return resolver


# ── Role-scoped party families ──────────────────────────────────────────
# Reads each entry's ``roles`` across both sides so mis-en-cause / intervenants
# appear under their exact quality regardless of dossier-level ``role``.
#
# Placeholder stems (ASCII, space-free per docx_fill.PLACEHOLDER_RE; « autre » omitted).
_ROLE_STEMS: tuple[tuple[str, str], ...] = (
    ("demandeur", "demandeurs"),
    ("défendeur", "defendeurs"),
    ("demandeur reconventionnel", "demandeurs_reconventionnels"),
    ("défendeur reconventionnel", "defendeurs_reconventionnels"),
    ("mis en cause", "mis_en_cause"),
    ("intervenant", "intervenants"),
    ("appelant", "appelants"),
    ("intimé", "intimes"),
    ("requérant", "requerants"),
)

# The two roles that also carry a POSITIONAL meaning, and so keep the legacy
# side-based reading as a fallback (see _role_entries).
_POSITIONAL_ROLES = {"demandeur": 0, "défendeur": 1}


# A BLANK line between chunks — that is precisely what docx_fill's block
# expansion looks for (_BLANK_LINE_RE). A single newline would collapse to a
# space and the parties would land in one paragraph-long run-on.
_BLOCK_SEPARATOR = chr(10) * 2


def _enumerate_names(names: list[str], lang: str = "fr") -> Optional[str]:
    """``["A", "B", "C"]`` → ``"A, B et C"`` (FR) or ``"A, B and C"`` (EN)."""
    names = [n.strip() for n in names if n and n.strip()]
    if not names:
        return None
    if len(names) == 1:
        return names[0]
    conj = "and" if normalize_lang(lang) == "en" else "et"
    return f"{', '.join(names[:-1])} {conj} {names[-1]}"


def _enumerate_fr(names: list[str]) -> Optional[str]:
    """``["A", "B", "C"]`` → ``"A, B et C"`` — the French enumeration.

    A bare ``", ".join`` is not how a procedure names several parties; the
    last one takes « et ». One name yields itself, none yields ``None``.
    """
    return _enumerate_names(names, lang="fr")


def _dedupe_entries(entries) -> list[dict]:
    """First occurrence of each party id, order preserved.

    Nothing stops a dossier from listing the same party on both sides (the
    model validates roles, not membership), and reading both sides is what
    makes the role families work. No production dossier does it today; naming
    a party twice in an intitulé is not the way to find out that one does.
    """
    seen: set[str] = set()
    out: list[dict] = []
    for entry in entries:
        key = entry.get("id") or ""
        if key and key in seen:
            continue
        seen.add(key)
        out.append(entry)
    return out


def _role_entries(ctx: _Context, role: str) -> list[dict]:
    """Return dossier party entries holding *role* across both sides.

    For positional roles only, if the target side has no role tags on any entry,
    returns that entire legacy side (if any entry is tagged, untagged entries are
    excluded).
    """
    if not ctx.dossier:
        return []
    clients = ctx.dossier.get("clients") or []
    opposing = ctx.dossier.get("opposing_parties") or []
    matched = _dedupe_entries(
        e for e in clients + opposing if role in (e.get("roles") or [])
    )
    if matched:
        return matched
    index = _POSITIONAL_ROLES.get(role)
    if index is None:
        return []
    side = _sides(ctx)[index]
    if side and not any(e.get("roles") for e in side):
        return list(side)
    return []


def _party_line(entry: dict, ctx: _Context) -> str:
    """``"NOM, adresse sur une ligne"`` for one party entry.

    The name comes from the dossier's snapshot (honorific stripped, the
    intitulé convention); the address from the loaded partie document when the
    caller injected one. No document, or no usable address → the name alone,
    which is degraded but never wrong.
    """
    name = _strip_civility_prefix(entry.get("name", "")).strip()
    partie = (ctx.parties or {}).get(entry.get("id") or "")
    if not partie:
        return name
    address = _one_line_address(_selected_address(partie)[0])
    return f"{name}, {address}" if address else name


def _role_names(role: str) -> Callable[[_Context], Optional[str]]:
    """Inline enumeration of the parties holding *role*."""

    def resolver(ctx: _Context) -> Optional[str]:
        entries = _role_entries(ctx, role)
        return _enumerate_names(
            [_strip_civility_prefix(e.get("name", "")) for e in entries],
            lang=ctx.lang,
        )

    return resolver


def _role_block(role: str) -> Callable[[_Context], Optional[str]]:
    """One paragraph per party holding *role*: name + address.

    The chunks are separated by a BLANK LINE, which is what makes
    ``docx_fill`` clone the host ``<w:p>`` verbatim once per party — numbering,
    indentation and style included. No new engine syntax, no marker to type in
    Word: the value's own shape drives the expansion.
    """

    def resolver(ctx: _Context) -> Optional[str]:
        entries = _role_entries(ctx, role)
        lines = [line for line in (_party_line(e, ctx) for e in entries) if line]
        return _BLOCK_SEPARATOR.join(lines) if lines else None

    return resolver


def _partie(slot: str, fn: Callable[[dict], Optional[str]]) -> Callable[[_Context], Optional[str]]:
    def resolver(ctx: _Context) -> Optional[str]:
        partie = getattr(ctx, slot)
        if not partie:
            return None
        return fn(partie) or None

    return resolver


def _individual_field(key: str) -> Callable[[dict], Optional[str]]:
    def fn(partie: dict) -> Optional[str]:
        if partie.get("type") == "organization":
            return None
        # A name component a phone sent multi-valued is a list; joined.
        return civilite.as_text(partie.get(key)) or None

    return fn


def _organisation(partie: dict) -> Optional[str]:
    return partie.get("organization") or partie.get("organization_name") or None


def _addr_component(key: str) -> Callable[[dict], Optional[str]]:
    def fn(partie: dict) -> Optional[str]:
        addr, _ = _selected_address(partie)
        return addr[key] or None

    return fn


def _courriel(partie: dict) -> Optional[str]:
    """Return the email matching :func:`_selected_address`, falling back to the other block."""
    _, is_work = _selected_address(partie)
    order = ("email_work", "email") if is_work else ("email", "email_work")
    for key in order:
        value = (partie.get(key) or "").strip()
        if value:
            return value
    return None


def _firm_field(key: str) -> Callable[[_Context], Optional[str]]:
    def resolver(ctx: _Context) -> Optional[str]:
        return (ctx.firm or {}).get(key) or None

    return resolver


def _partie_ctx(slot: str, fn: Callable[[dict, _Context], Optional[str]]) -> Callable[[_Context], Optional[str]]:
    def resolver(ctx: _Context) -> Optional[str]:
        partie = getattr(ctx, slot)
        if not partie:
            return None
        return fn(partie, ctx) or None

    return resolver


def _partie_fields(slot: str) -> dict[str, tuple[Optional[str], Callable]]:
    return {
        # Bare by default; the twin keeps the honorific title (translated in EN).
        f"{slot}.nom_complet": (slot, _partie(slot, _nom_bare)),
        f"{slot}.nom_complet_avec_civilite": (
            slot, _partie_ctx(slot, lambda p, ctx: _display_name(p, lang=ctx.lang))
        ),
        f"{slot}.prenom": (slot, _partie(slot, _individual_field("first_name"))),
        f"{slot}.nom": (slot, _partie(slot, _individual_field("last_name"))),
        f"{slot}.organisation": (slot, _partie(slot, _organisation)),
        f"{slot}.adresse_civique": (
            slot, _partie(slot, lambda p: _adresse_civique(_selected_address(p)[0]))
        ),
        f"{slot}.ville": (slot, _partie(slot, _addr_component("city"))),
        f"{slot}.province": (slot, _partie(slot, _addr_component("province"))),
        f"{slot}.code_postal": (slot, _partie(slot, _addr_component("postal_code"))),
        f"{slot}.pays": (slot, _partie(slot, _addr_component("country"))),
        f"{slot}.adresse_complete": (
            slot, _partie(slot, lambda p: _one_line_address(_selected_address(p)[0]))
        ),
        f"{slot}.courriel": (slot, _partie(slot, _courriel)),
        f"{slot}.telephone": (slot, _partie(slot, _telephone)),
        f"{slot}.numero_barreau": (
            slot, _partie(slot, lambda p: p.get("bar_number") or None)
        ),
    }


# canonical field name -> (slot | None, resolver(_Context) -> Optional[str])
CATALOG: dict[str, tuple[Optional[str], Callable[[_Context], Optional[str]]]] = {
    # dossier.*
    "dossier.titre": ("dossier", _dossier_field("title")),
    # Free-text case summary. May hold several paragraphs — fill_docx expands
    # blank-line-separated chunks into cloned paragraphs (value-driven).
    "dossier.sommaire": ("dossier", _dossier_field("sommaire")),
    "dossier.numero_cour": ("dossier", _dossier_court_file_number),
    "dossier.reference_interne": ("dossier", _dossier_field("file_number")),
    "dossier.tribunal": ("dossier", _dossier_translated("tribunal", _COURT_EN)),
    "dossier.chambre": ("dossier", _dossier_translated("competence", _COMPETENCE_EN)),
    "dossier.district": ("dossier", _dossier_field("district_judiciaire")),
    "dossier.palais": ("dossier", _dossier_field("palais_de_justice")),
    "dossier.role": ("dossier", _dossier_role),
    "dossier.role_feminin": ("dossier", _role_feminin),
    "dossier.role_label": ("dossier", _role_label),
    # Derived party positions (bare positions are role-aware; _avec_civilite
    # and adresse_* follow side/slot selection).
    "dossier.demandeur": ("dossier", _role_names("demandeur")),
    "dossier.defendeur": ("dossier", _role_names("défendeur")),
    "dossier.demandeur_avec_civilite": ("dossier", _side_names(0, with_civility=True)),
    "dossier.defendeur_avec_civilite": ("dossier", _side_names(1, with_civility=True)),
    "dossier.adresse_demandeur": ("dossier", _side_address(0)),
    "dossier.adresse_defendeur": ("dossier", _side_address(1)),
    # dossier.* recours & prescription (see utils/recours.py, utils/taxonomie.py)
    "dossier.domaine": ("dossier", _dossier_domaine),
    "dossier.action": ("dossier", _dossier_action),
    "dossier.action_code": ("dossier", _dossier_field("action")),
    "dossier.action_libelle": ("dossier", _action_attr("libelle")),
    "dossier.precision": ("dossier", _dossier_field("action_precision")),
    "dossier.delai": ("dossier", _action_attr("delai")),
    # ``dossier.reference`` holds statutory delay source (``ref_delai``);
    # ``dossier.fondement`` holds right-of-action basis (``ref_fondement``).
    "dossier.reference": ("dossier", _action_attr("ref_delai")),
    "dossier.fondement": ("dossier", _action_attr("ref_fondement")),
    "dossier.point_depart": ("dossier", _action_attr("point_depart")),
    # Legacy alias pointing to action label.
    "dossier.objet": ("dossier", _dossier_action),
    "dossier.valeur": ("dossier", _dossier_money("valeur")),
    "dossier.classe": ("dossier", _dossier_classe),
    "dossier.prescription": ("dossier", _dossier_prescription),
    "dossier.droit_action": ("dossier", _dossier_date("droit_action_date")),
    "dossier.date_pour_agir": ("dossier", _dossier_date("prescription_date")),
    # Acte interruptif posé (art. 2892 C.c.Q.) — manuel, jamais calculé.
    "dossier.prise_action": ("dossier", _dossier_date("prise_action_date")),
    # dossier.* mandate / fees / lifecycle (« Mandat » card)
    "dossier.type_mandat": ("dossier", _dossier_labelled("mandate_type", _MANDATE_TYPE_LABEL, _MANDATE_TYPE_LABEL_EN)),
    # Legacy alias pointing to domaine label.
    "dossier.type_dossier": ("dossier", _dossier_domaine),
    "dossier.type_honoraires": ("dossier", _dossier_labelled("fee_type", _FEE_TYPE_LABEL, _FEE_TYPE_LABEL_EN)),
    "dossier.honoraires": ("dossier", _dossier_honoraires),
    "dossier.taux_horaire": ("dossier", _dossier_money("hourly_rate")),
    "dossier.forfait": ("dossier", _dossier_money("flat_fee")),
    "dossier.pourcentage": ("dossier", _dossier_percent("contingency_percent")),
    "dossier.notes_honoraires": ("dossier", _dossier_field("fee_notes")),
    "dossier.ouverture": ("dossier", _dossier_date("opened_date")),
    "dossier.fermeture": ("dossier", _dossier_date("closed_date")),
    "dossier.retention": ("dossier", _dossier_retention),
    # cabinet.*
    "cabinet.nom": (None, _firm_field("nom")),
    "cabinet.organisation": (None, _firm_field("organisation")),
    "cabinet.adresse_civique": (None, _firm_field("adresse_civique")),
    "cabinet.ville": (None, _firm_field("ville")),
    "cabinet.province": (None, _firm_field("province")),
    "cabinet.code_postal": (None, _firm_field("code_postal")),
    "cabinet.telephone": (None, _firm_field("telephone")),
    "cabinet.telecopieur": (None, _firm_field("telecopieur")),
    "cabinet.courriel": (None, _firm_field("courriel")),
    # date.*
    "date.aujourdhui": (None, lambda ctx: long_date(ctx.today, ctx.lang)),
    "date.aujourdhui_iso": (None, lambda ctx: ctx.today.isoformat()),
    # Partie slots
    **_partie_fields("client"),
    **_partie_fields("adverse"),
    **_partie_fields("destinataire"),
}


def _register_role_families() -> None:
    """Register ``dossier.<role>s`` and ``dossier.<role>s_avec_adresse``.

    Generated from :data:`_ROLE_STEMS` for the same reason
    :func:`_partie_fields` generates its three slots: a hand-written table of
    eighteen near-identical rows drifts, and the drift is invisible — the
    document still generates, just without the field.
    """
    for role, stem in _ROLE_STEMS:
        CATALOG.setdefault(f"dossier.{stem}", ("dossier", _role_names(role)))
        CATALOG[f"dossier.{stem}_avec_adresse"] = ("dossier", _role_block(role))


_register_role_families()


def _register_civility_variants() -> None:
    """Register accented spellings of the ``_avec_civilite`` twins.

    A French-typed ``{{…avec_civilité}}`` then resolves like the ASCII
    canonical ``{{…avec_civilite}}`` (matching is case-insensitive but not
    accent-insensitive).
    """
    for name in [n for n in CATALOG if n.endswith("_avec_civilite")]:
        CATALOG[name.replace("_avec_civilite", "_avec_civilité")] = CATALOG[name]


_register_civility_variants()

# Flat alias table (legacy gabarits and external templates).
FLAT_ALIASES: dict[str, str] = {
    "district": "dossier.district",
    "numero_dossier": "dossier.numero_cour",
    "tribunal": "dossier.tribunal",
    "chambre": "dossier.chambre",
    "référence_interne": "dossier.reference_interne",
    "intitulé_dossier": "dossier.titre",
    "sommaire": "dossier.sommaire",
    "rôle": "dossier.role_feminin",
    "demandeur": "dossier.demandeur",
    "défendeur": "dossier.defendeur",
    "demandeur_avec_civilité": "dossier.demandeur_avec_civilite",
    "demandeur_avec_civilite": "dossier.demandeur_avec_civilite",
    "défendeur_avec_civilité": "dossier.defendeur_avec_civilite",
    "défendeur_avec_civilite": "dossier.defendeur_avec_civilite",
    "adresse_demandeur": "dossier.adresse_demandeur",
    "adresse_défendeur": "dossier.adresse_defendeur",
    "valeur": "dossier.valeur",
    "classe": "dossier.classe",
    "prescription": "dossier.prescription",
    "droit_action": "dossier.droit_action",
    "date_pour_agir": "dossier.date_pour_agir",
    "prise_action": "dossier.prise_action",
    "type_mandat": "dossier.type_mandat",
    "type_dossier": "dossier.type_dossier",
    "domaine": "dossier.domaine",
    "action": "dossier.action",
    "objet": "dossier.objet",
    "précision": "dossier.precision",
    "precision": "dossier.precision",
    "délai": "dossier.delai",
    "delai": "dossier.delai",
    "référence_action": "dossier.reference",
    "reference_action": "dossier.reference",
    "fondement": "dossier.fondement",
    "référence_fondement": "dossier.fondement",
    "reference_fondement": "dossier.fondement",
    "point_départ": "dossier.point_depart",
    "point_depart": "dossier.point_depart",
    "date_ouverture": "dossier.ouverture",
    "date_fermeture": "dossier.fermeture",
    "rétention": "dossier.retention",
    "retention": "dossier.retention",
    "ville_procédure": "cabinet.ville",
    "ville_lettre": "cabinet.ville",
    "date_procédure": "date.aujourdhui",
    "date_lettre": "date.aujourdhui",
    "prénom_récipient": "destinataire.prenom",
    "nom_récipient": "destinataire.nom",
    "cabinet_récipient": "destinataire.organisation",
    "adresse_civique_récipient": "destinataire.adresse_civique",
    "ville_récipient": "destinataire.ville",
    "province_récipient": "destinataire.province",
    "code_postal_récipient": "destinataire.code_postal",
    "pays_récipient": "destinataire.pays",
}


# Case-insensitive lookup indexes: a placeholder resolves to a catalog
# field whatever its case, so ``{{TRIBUNAL}}``/``{{Tribunal}}`` behave like
# ``{{tribunal}}``. ``str.lower()`` folds French accents (``É`` → ``é``),
# and the canonical catalog/alias keys are unique when lower-cased.
_ALIAS_CI: dict[str, str] = {flat.lower(): canonical for flat, canonical in FLAT_ALIASES.items()}
_CATALOG_CI: dict[str, str] = {name.lower(): name for name in CATALOG}


def _canonical_for(name: str) -> Optional[str]:
    """Canonical catalog field for *name* (case-insensitive), or None.

    A flat alias wins over a same-spelled namespaced field (the alias table
    is the compatibility layer for the existing gabarits).
    """
    key = name.lower()
    if key in _ALIAS_CI:
        return _ALIAS_CI[key]
    if key in _CATALOG_CI:
        return _CATALOG_CI[key]
    return None


# ── Public API ──────────────────────────────────────────────────────────

@dataclass
class Classification:
    """Placeholder buckets (see the module docstring).

    * ``auto`` — name → canonical catalog field (case-insensitive match).
    * ``manual`` — known :data:`MANUAL_FIELDS` prompted in the popup.
    * ``passthrough`` — everything else (former ALL-CAPS blocks, civilité,
      salutations, unknown names): left verbatim in the output for Word.
    """
    auto: dict[str, str] = field(default_factory=dict)
    manual: list[str] = field(default_factory=list)
    passthrough: list[str] = field(default_factory=list)
    slots_required: set[str] = field(default_factory=set)


def classify_placeholders(names: list[str]) -> Classification:
    """Classify placeholder names into auto / manual / passthrough.

    ``auto`` maps each name to its canonical catalog field (case-insensitive,
    through :data:`FLAT_ALIASES` when flat); ``slots_required`` is the union
    of the slots those fields need. Anything the app does not fill —
    free-form content, civilité, salutations, unknown names — lands in
    ``passthrough`` and is left untouched in the generated document.
    """
    result = Classification()
    for name in names:
        canonical = _canonical_for(name)
        if canonical is not None:
            result.auto[name] = canonical
            slot = CATALOG[canonical][0]
            if slot:
                result.slots_required.add(slot)
        elif name.lower() in _MANUAL_CI:
            result.manual.append(name)
        else:
            result.passthrough.append(name)
    return result


def resolve_values(
    names: list[str],
    *,
    dossier: Optional[dict],
    client: Optional[dict],
    adverse: Optional[dict],
    destinataire: Optional[dict],
    firm: dict,
    today: date,
    parties: Optional[dict] = None,
    lang: str = "fr",
) -> dict[str, str]:
    """Resolve every auto-resolvable name that has non-empty source data.

    Matching is case-insensitive; a value resolved for an ALL-CAPS
    placeholder is upper-cased so it matches a legal-heading style
    (``{{TRIBUNAL}}`` → ``COUR SUPÉRIEURE``). Names absent from the result
    are unresolved — the popup shows them as empty inputs, and a blank
    submission yields the visible placeholder from :func:`fallback_value`.
    """
    ctx = _Context(
        dossier=dossier,
        client=client,
        adverse=adverse,
        destinataire=destinataire,
        firm=firm or {},
        today=today,
        parties=parties or {},
        lang=normalize_lang(lang),
    )
    resolved: dict[str, str] = {}
    for name in names:
        canonical = _canonical_for(name)
        if canonical is None:
            continue
        entry = CATALOG.get(canonical)
        if entry is None:
            continue
        value = entry[1](ctx)
        if isinstance(value, str):
            value = value.strip()
        if value:
            resolved[name] = value.upper() if is_uppercase_name(name) else value
    return resolved


# ── Flow fields for special template kinds ───────────────────────────────
# Fields populated by dedicated builders (excluded from CATALOG so ordinary
# templates keep them as passthrough rather than printing missing-field tags).
# Pinned against models/doc_template.SPECIAL_KINDS and the builders in tests.

#: Namespaces filled per special template kind.
FLOW_PREFIXES: dict[str, tuple[str, ...]] = {
    "note_honoraires": ("facture.", "h.", "d.", "p."),
    "note_credit": ("nc.",),
    "avis_interets": ("ai.",),
    "note": ("note.",),
}

#: Subset of invoice fields also filled on credit notes alongside ``nc.*``.
CREDIT_NOTE_INVOICE_FIELDS = (
    "facture.numero",
    "facture.date",
    "facture.tps_numero",
    "facture.tvq_numero",
    "facture.solde_restant",
)

#: Subset of invoice fields also filled on interest notices alongside ``ai.*``.
INTEREST_NOTICE_INVOICE_FIELDS = (
    "facture.numero",
    "facture.date",
    "facture.date_echeance",
    "facture.tps_numero",
    "facture.tvq_numero",
    "facture.solde_restant",
)

#: The single fields a flow fills OUTSIDE its namespaces.
FLOW_NAMES: dict[str, tuple[str, ...]] = {
    "note_credit": CREDIT_NOTE_INVOICE_FIELDS,
    "avis_interets": INTEREST_NOTICE_INVOICE_FIELDS,
}


def is_flow_field(name: str, kind: str) -> bool:
    """True when the special *kind*'s own flow fills *name* — its
    namespaces (:data:`FLOW_PREFIXES`) or its single fields
    (:data:`FLOW_NAMES`), matched case-insensitively as they always were
    (note_docx lowers its lookups). Always False for an ordinary gabarit or
    a modèle."""
    lowered = name.lower()
    if lowered.startswith(FLOW_PREFIXES.get(kind, ())):
        return True
    return lowered in {single.lower() for single in FLOW_NAMES.get(kind, ())}
