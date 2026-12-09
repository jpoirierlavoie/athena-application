"""Construit l'archive du greffon « athena » depuis ``plugin/athena/`` et ``mcp.*``.

Pur et local (refuse ``ENV=production`` pour ne pas interroger Secret Manager).
"""

from __future__ import annotations

import argparse
import hashlib
import html
import io
import json
import os
import re
import sys
import zipfile
from pathlib import Path
from typing import Iterable, Optional

ATHENA = Path(__file__).resolve().parent.parent
RACINE = ATHENA.parent
SOURCE = RACINE / "plugin" / "athena"
DIST = RACINE / "dist"

sys.path.insert(0, str(ATHENA))

NOM = "athena"
VERSION = "2.0.5"

SKILL = "skills/athena/SKILL.md"
INDEX = "skills/athena/references/index-outils.md"
REFERENCES = tuple(
    f"skills/athena/references/{nom}.md"
    for nom in (
        "dossiers-et-contacts",
        "agenda-et-protocole",
        "notes-et-documents",
        "facturation-et-budget",
        "comptabilite-et-etats",
        "reprise-historique",
    )
)
COMPTABILITE = "skills/athena/references/comptabilite-et-etats.md"
REPRISE = "skills/athena/references/reprise-historique.md"
PLUGIN_JSON = ".claude-plugin/plugin.json"
MCP_JSON = ".mcp.json"
README = "README.md"

SOURCES: tuple[str, ...] = (PLUGIN_JSON, MCP_JSON, README, SKILL, *REFERENCES)
GENERES: tuple[str, ...] = (INDEX,)

# Must designate the connector by name ("Athena") rather than URL.
MCP_JSON_ATTENDU = b'{\n  "mcpServers": {\n    "Athena": {}\n  }\n}\n'

BUDGETS: dict[str, int] = {
    PLUGIN_JSON: 512,
    README: 3_072,
    SKILL: 10_240,
    **{chemin: 12_288 for chemin in REFERENCES},
    INDEX: 8_192,
}
SKILL_MAX_WORDS = 1_000
LEAF_MAX_WORDS = 1_500
LIGNES_MAX = 100
DESCRIPTION_MAX = 850

SAFETY_KERNEL_START = "<!-- SAFETY-KERNEL:START -->"
SAFETY_KERNEL_END = "<!-- SAFETY-KERNEL:END -->"

# Write-governing kernel must appear before this byte offset in SKILL.md.
FIN_DU_NOYAU = "## L'application en une minute"
FIN_DU_NOYAU_MAX = 4_096

_GABARIT = re.compile(r"^\{\{GEN:([a-z_]+)\}\}$")
_RECETTE_ID = re.compile(r"^#{2,3} ((?:Doc|[RFDNA])\d+)\b")
_CHAMP = re.compile(r"^- \*\*([^*]+)\*\*")
_SPAN = re.compile(r"`([^`\n]+)`")
_IDENT = re.compile(r"([a-z][a-z0-9_]*)(?=\(|$)")

# Dummy env vars so config.Config evaluates offline outside production.
_ENV_HORS_LIGNE: tuple[tuple[str, str], ...] = (
    ("SECRET_KEY", "exporteur-hors-ligne"),
    ("FIREBASE_PROJECT_ID", "exporteur-hors-ligne"),
    ("FIREBASE_STORAGE_BUCKET", "exporteur-hors-ligne"),
    ("AUTHORIZED_USER_EMAIL", "exporteur@hors-ligne.invalid"),
)

# Fixed zip timestamp for deterministic builds.
_ZIP_DATE = (1980, 1, 1, 0, 0, 0)


class ErreurDeConstruction(Exception):
    """Build validation error naming the offending file."""


_REGISTRE: Optional[tuple] = None


def _registre():
    global _REGISTRE
    if _REGISTRE is None:
        if os.environ.get("ENV") == "production":
            raise ErreurDeConstruction(
                "ENV=production : la configuration irait chercher ses secrets "
                "au Secret Manager. Construire hors production."
            )
        for nom, valeur in _ENV_HORS_LIGNE:
            os.environ.setdefault(nom, valeur)
        from mcp import disclosure, tools  # noqa: E402 — après l'environnement
        _REGISTRE = (tools, disclosure)
    return _REGISTRE


def outils_comptables() -> list[str]:
    """Accounting family tools preceded by their ``etag_readers``."""
    tools, disclosure = _registre()
    famille = next((f for f in disclosure.FAMILIES if f.key == "accounting"),
                   None)
    if famille is None or not famille.tools:
        raise ErreurDeConstruction(
            "le registre n'a plus de famille « accounting » : revoir "
            f"{COMPTABILITE} et outils_comptables()")
    lectures: list[str] = []
    for nom in famille.tools:
        for lecteur in tools.TOOLS[nom].get("etag_readers", ()):
            if lecteur not in tools.TOOLS or lecteur in tools.WRITE_TOOLS:
                raise ErreurDeConstruction(
                    f"{nom} tire son etag de « {lecteur} », qui n'est pas "
                    "un outil de lecture du registre")
            if lecteur not in lectures:
                lectures.append(lecteur)
    if not lectures:
        raise ErreurDeConstruction(
            "la famille ACCOUNTING ne nomme plus la lecture dont ses "
            "écritures tirent leur etag (etag_readers)")
    return lectures + list(famille.tools)


def empreinte_registre() -> str:
    """12-hex SHA-256 fingerprint over all tool names and input schemas."""
    tools, _ = _registre()
    corps = [[nom, tools.TOOLS[nom]["input_schema"]] for nom in sorted(tools.TOOLS)]
    brut = json.dumps(corps, sort_keys=True, ensure_ascii=False,
                      separators=(",", ":"))
    return hashlib.sha256(brut.encode("utf-8")).hexdigest()[:12]


def ligne_version() -> str:
    return f"Compétence {VERSION} — registre {empreinte_registre()}"


def _texte_sans_balisage(fragment: str) -> str:
    texte = html.unescape(re.sub(r"<[^>]+>", "", fragment))
    texte = texte.replace("\xa0", " ")
    return re.sub(r" {2,}", " ", texte).strip()


# Off-kernel disclosure promises rendered for Claude (truncated at first em-dash + suffix).
SEULE_APPLICATION = {
    "document": (True, ""),
    "template_version": (True, " : chaque version se rétablit dans l'application"),
    "link": (True, ""),
    "active_template": (True, " : l'avocat seul, dans l'application"),
    "register_setup": (True, ""),
    "register_transfer": (True, ""),
}
HORS_SEULE_APPLICATION = (
    "invoice_sources", "uncancel", "register_delete", "trust_withdrawal",
    "fee_invoice", "fee_payee", "account_number",
)


def bloc_seule_application() -> list[str]:
    """App-only capability bullets derived from disclosure.NEVERS."""
    _, disclosure = _registre()
    hors_noyau = {n.key: n for n in disclosure.NEVERS if not n.in_core}
    connues = set(SEULE_APPLICATION) | set(HORS_SEULE_APPLICATION)
    if set(hors_noyau) != connues:
        raise ErreurDeConstruction(
            "promesses hors noyau à classer dans SEULE_APPLICATION ou "
            "HORS_SEULE_APPLICATION : "
            + ", ".join(sorted(set(hors_noyau) ^ connues)))
    lignes = []
    for cle, (coupe, suite) in SEULE_APPLICATION.items():
        texte = _texte_sans_balisage(hors_noyau[cle].fr).replace("Athéna", "Athena")
        if coupe:
            texte = texte.split(" — ", 1)[0]
        lignes.append(f"- {texte}{suite}")
    return lignes


def _ligne_charger(noms: Iterable[str]) -> str:
    liste = ", ".join(f"`{n}`" for n in noms)
    return f"- **Charger** : {liste}"


def bloc_outils_comptables() -> list[str]:
    return [_ligne_charger(outils_comptables())]


def _parcourir(proprietes: dict, parent: str = ""):
    for nom, schema in proprietes.items():
        yield parent, nom, schema
        if not isinstance(schema, dict):
            continue
        if isinstance(schema.get("properties"), dict):
            yield from _parcourir(schema["properties"],
                                  f"{parent}.{nom}" if parent else nom)
        items = schema.get("items")
        if isinstance(items, dict) and isinstance(items.get("properties"), dict):
            yield from _parcourir(items["properties"],
                                  f"{parent}.{nom}" if parent else nom)


def _plafonds_par_propriete() -> dict[str, list[tuple[str, str, int]]]:
    tools, _ = _registre()
    table: dict[str, list[tuple[str, str, int]]] = {}
    for outil in tools.TOOLS:
        props = tools.TOOLS[outil]["input_schema"].get("properties", {})
        for parent, nom, schema in _parcourir(props):
            if isinstance(schema, dict) and isinstance(schema.get("maxLength"), int):
                table.setdefault(nom, []).append((outil, parent, schema["maxLength"]))
    return table


def _occurrence(outil: str, parent: str) -> str:
    return f"`{outil}` ({parent})" if parent else f"`{outil}`"


def bloc_limites(outils_recette: Iterable[str]) -> list[str]:
    """List homonymous fields whose ``maxLength`` varies across tools."""
    retenus = set(outils_recette)
    lignes = []
    for nom, occurrences in sorted(_plafonds_par_propriete().items()):
        if len({v for _, _, v in occurrences}) < 2:
            continue
        dans = [o for o in occurrences if o[0] in retenus]
        if not dans:
            continue
        plus_grand = max(v for _, _, v in dans)
        hors = [o for o in occurrences
                if o[0] not in retenus and o[2] != plus_grand]
        parts = []
        for valeur in sorted({v for _, _, v in dans}, reverse=True):
            qui = ", ".join(_occurrence(o, p) for o, p, v in dans if v == valeur)
            parts.append(f"{valeur} {qui}")
        if hors:
            valeurs = sorted({v for _, _, v in hors})
            fourchette = (str(valeurs[0]) if len(valeurs) == 1
                          else f"{valeurs[0]} à {valeurs[-1]}")
            if len(hors) <= 2:
                qui = ", ".join(_occurrence(o, p) for o, p, _ in hors)
                parts.append(f"ailleurs {fourchette} ({qui})")
            else:
                parts.append(f"ailleurs {fourchette}")
        lignes.append(f"- `{nom}` : " + " ; ".join(parts))
    return lignes


def _jeton_outil(nom: str) -> str:
    tools, _ = _registre()
    schema = tools.TOOLS[nom]["input_schema"]
    props = schema.get("properties", {})
    requis = [r for r in schema.get("required", []) if r != "idempotency_key"]
    jeton = f"`{nom}({', '.join(requis)})`" if requis else f"`{nom}`"
    marques = []
    if nom in tools.EDIT_TOOLS:
        marques.append("R")
    if (nom in tools.WRITE_TOOLS
            and tools.idempotency_policy(nom) == tools.IDEMPOTENCY_REQUIRED):
        marques.append("C")
    plafond = props.get("limit", {}).get("maximum") if isinstance(
        props.get("limit"), dict) else None
    if isinstance(plafond, int):
        marques.append(f"≤{plafond}")
    pagination = [mot for cle, mot in (("cursor", "curseur"),
                                        ("offset", "offset"),
                                        ("page_range", "pages"))
                  if cle in props]
    if pagination:
        marques.append("/".join(pagination))
    return f"{jeton} {' '.join(marques)}".rstrip()


def index_outils() -> str:
    tools, disclosure = _registre()
    lectures = [n for n in tools.TOOLS if n not in tools.WRITE_TOOLS]
    lignes = [
        "# Index des outils",
        "",
        f"{ligne_version()}. Généré depuis le registre : ne pas modifier.",
        ("À lire seulement quand aucune recette ne convient ; la description "
         "de l'outil, lue avant son premier appel, fait foi."),
        ("Entre parenthèses : les entrées requises. R : remplace une valeur "
         "stockée (`destructiveHint`). C : `idempotency_key` exigée. ≤N : "
         "plafond de `limit`. Pagination : curseur (`cursor`), offset "
         "(`offset`), pages (`page_range`)."),
        "",
        "## Lecture",
        "",
    ]
    lignes += [f"- {_jeton_outil(n)}" for n in lectures]
    lignes += ["", "## Écriture, par famille", ""]
    for famille in (f for f in disclosure.FAMILIES if f.tools):
        membres = " · ".join(_jeton_outil(n) for n in famille.tools)
        lignes.append(f"- **{famille.label}** : {membres}")
    return "\n".join(lignes) + "\n"


def _lire_texte(chemin: Path) -> str:
    """Read UTF-8 without BOM and normalize line endings to LF for deterministic zips."""
    brut = chemin.read_bytes()
    if brut.startswith(b"\xef\xbb\xbf"):
        brut = brut[3:]
    texte = brut.decode("utf-8").replace("\r\n", "\n").replace("\r", "\n")
    return texte.rstrip("\n") + "\n"


def _blocs_recettes(lignes: list[str]) -> list[tuple[int, int]]:
    blocs = []
    for i, ligne in enumerate(lignes):
        if ligne in ("{{GEN:charger}}", "{{GEN:outils_comptables}}"):
            debut = next((j for j in range(i - 1, -1, -1)
                          if lignes[j].startswith("#")), None)
            if debut is None:
                raise ErreurDeConstruction(
                    f"{ligne} hors d'une recette (aucun titre au-dessus)")
            fin = next((j for j in range(i + 1, len(lignes))
                        if lignes[j].startswith("#")), len(lignes))
            blocs.append((debut, fin))
    return blocs


def _outils_appeles(lignes: list[str]) -> list[str]:
    """Tools named on Déclencheur / Appels lines (never Arrêt / À éviter)."""
    tools, _ = _registre()
    vus: list[str] = []
    for ligne in lignes:
        champ = _CHAMP.match(ligne)
        if not champ or champ.group(1) not in ("Déclencheur", "Appels"):
            continue
        for span in _SPAN.findall(ligne):
            m = _IDENT.match(span)
            if m and m.group(1) in tools.TOOLS and m.group(1) not in vus:
                vus.append(m.group(1))
    return vus


def remplir(chemin: str, texte: str) -> str:
    """Expand ``{{GEN:…}}`` placeholders in a Markdown file."""
    lignes = texte.split("\n")
    for i, ligne in enumerate(lignes):
        if "{{GEN:" in ligne and not _GABARIT.match(ligne):
            raise ErreurDeConstruction(
                f"{chemin}:{i + 1} : un gabarit doit être seul sur sa ligne")

    blocs = _blocs_recettes(lignes)
    propres: dict[int, list[str]] = {}
    ids: dict[str, int] = {}
    for debut, fin in blocs:
        propres[debut] = _outils_appeles(lignes[debut:fin])
        m = _RECETTE_ID.match(lignes[debut])
        if m:
            ids[m.group(1)] = debut
    charger: dict[int, list[str]] = {}
    for debut, fin in blocs:
        noms = list(propres[debut])
        appels = " ".join(l for l in lignes[debut:fin]
                          if l.startswith(("- **Déclencheur**", "- **Appels**")))
        for rid, autre in ids.items():
            cite = re.search(rf"(?<![\w-]){re.escape(rid)}(?![\w-])", appels)
            if autre != debut and cite:
                noms += [n for n in propres[autre] if n not in noms]
        charger[debut] = noms

    sortie: list[str] = []
    debut_courant = None
    for i, ligne in enumerate(lignes):
        if ligne.startswith("#"):
            debut_courant = i
        m = _GABARIT.match(ligne)
        if not m:
            sortie.append(ligne)
            continue
        cle = m.group(1)
        if cle == "version":
            sortie.append(ligne_version())
        elif cle == "charger":
            noms = charger[debut_courant]
            if not noms:
                raise ErreurDeConstruction(
                    f"{chemin}:{i + 1} : la recette « {lignes[debut_courant]} » "
                    "ne nomme aucun outil sur ses lignes Déclencheur et Appels")
            sortie.append(_ligne_charger(noms))
        elif cle == "outils_comptables":
            sortie += bloc_outils_comptables()
        elif cle == "seule_application":
            sortie += bloc_seule_application()
        elif cle == "limites_reprise":
            outils = [n for d in charger.values() for n in d]
            limites = bloc_limites(outils)
            if not limites:
                raise ErreurDeConstruction(
                    f"{chemin}:{i + 1} : aucune limite divergente à citer")
            sortie += limites
        else:
            raise ErreurDeConstruction(
                f"{chemin}:{i + 1} : gabarit inconnu {{{{GEN:{cle}}}}}")
    return "\n".join(sortie)


def _plugin_json(texte: str) -> str:
    donnees = json.loads(texte)
    if donnees.get("name") != NOM:
        raise ErreurDeConstruction(
            f"{PLUGIN_JSON} : « name » doit valoir « {NOM} »")
    donnees.pop("version", None)
    ordonne = {"name": donnees.pop("name"), "version": VERSION, **donnees}
    return json.dumps(ordonne, indent=2, ensure_ascii=False) + "\n"


def construire(source: Optional[Path] = None) -> dict[str, bytes]:
    """Build deterministic ``{posix_path: bytes}`` from *source* (default ``plugin/athena``)."""
    source = Path(source if source is not None else SOURCE)
    presents = sorted(
        p.relative_to(source).as_posix()
        for p in source.rglob("*") if p.is_file()
    )
    en_trop = [p for p in presents if p not in SOURCES]
    manquants = [p for p in SOURCES if p not in presents]
    if en_trop or manquants:
        raise ErreurDeConstruction(
            f"source {source} : en trop {en_trop or '—'}, manquants "
            f"{manquants or '—'}")

    fichiers: dict[str, bytes] = {}
    for chemin in SOURCES:
        texte = _lire_texte(source / chemin)
        if chemin == PLUGIN_JSON:
            texte = _plugin_json(texte)
        elif chemin.startswith("skills/"):
            # README is never read by the model and may cite raw template syntax.
            texte = remplir(chemin, texte)
        fichiers[chemin] = texte.encode("utf-8")
    fichiers[INDEX] = index_outils().encode("utf-8")
    return dict(sorted(fichiers.items()))


def _corps_sans_entete(texte: str) -> str:
    if texte.startswith("---\n"):
        fin = texte.find("\n---\n", 4)
        if fin != -1:
            return texte[fin + 5:]
    return texte


def _compter_mots(texte: str) -> int:
    sans_comm = re.sub(r"<!--.*?-->", " ", _corps_sans_entete(texte), flags=re.S)
    return len(sans_comm.split())


def problemes(fichiers: dict[str, bytes]) -> list[str]:
    """Return blocking build validation errors (size/word/line budgets, kernel, links)."""
    erreurs = []
    for chemin, donnees in fichiers.items():
        plafond = BUDGETS.get(chemin)
        if plafond is not None and len(donnees) > plafond:
            erreurs.append(f"{chemin} : {len(donnees)} octets, plafond {plafond}")
        if chemin.endswith(".md"):
            texte = donnees.decode("utf-8")
            if chemin.startswith("skills/") and "{{GEN:" in texte:
                erreurs.append(f"{chemin} : gabarit non rempli")
            if chemin == SKILL:
                mots = _compter_mots(texte)
                if mots > SKILL_MAX_WORDS:
                    erreurs.append(f"{chemin} : {mots} mots, plafond {SKILL_MAX_WORDS}")
            if chemin in REFERENCES:
                mots = _compter_mots(texte)
                if mots > LEAF_MAX_WORDS:
                    erreurs.append(f"{chemin} : {mots} mots, plafond {LEAF_MAX_WORDS}")
                if texte.count("\n") >= LIGNES_MAX:
                    erreurs.append(
                        f"{chemin} : {texte.count(chr(10))} lignes, plafond "
                        f"{LIGNES_MAX - 1}")
                if "../" in texte:
                    erreurs.append(f"{chemin} : lien parent « ../ » interdit")
                cites_md = re.findall(r"[\w./-]+\.md\b", texte)
                if cites_md:
                    erreurs.append(
                        f"{chemin} : lien inter-feuilles interdit ({cites_md})")
    if fichiers.get(MCP_JSON) != MCP_JSON_ATTENDU:
        erreurs.append(f"{MCP_JSON} : ne désigne pas le connecteur « Athena »")
    skill_bytes = fichiers.get(SKILL, b"")
    skill_text = skill_bytes.decode("utf-8", errors="replace")
    if skill_text.startswith("---\n") and "\n---\n" in skill_text[4:]:
        entete = skill_text[4:skill_text.index("\n---\n", 4)]
        cles = dict(line.partition(": ")[0::2] for line in entete.split("\n"))
        if set(cles) != {"name", "description"}:
            erreurs.append(f"{SKILL} : clés d'entête inattendues ({list(cles)})")
        desc = cles.get("description", "").strip('"')
        if not desc or len(desc) > DESCRIPTION_MAX:
            erreurs.append(
                f"{SKILL} : description {len(desc)} car., plafond {DESCRIPTION_MAX}")
        if "<" in desc or ">" in desc:
            erreurs.append(f"{SKILL} : chevrons interdits dans description")
    else:
        erreurs.append(f"{SKILL} : entête YAML manquante")
    if SAFETY_KERNEL_START not in skill_text or SAFETY_KERNEL_END not in skill_text:
        erreurs.append(f"{SKILL} : balises SAFETY-KERNEL manquantes")
    else:
        start_i = skill_text.index(SAFETY_KERNEL_START)
        end_i = skill_text.index(SAFETY_KERNEL_END)
        if not (start_i < end_i):
            erreurs.append(f"{SKILL} : ordre SAFETY-KERNEL invalide")
    position = skill_bytes.find(("\n" + FIN_DU_NOYAU + "\n").encode("utf-8"))
    if position < 0:
        erreurs.append(f"{SKILL} : titre « {FIN_DU_NOYAU} » introuvable")
    else:
        if position + 1 >= FIN_DU_NOYAU_MAX:
            erreurs.append(
                f"{SKILL} : le noyau finit à l'octet {position + 1}, plafond "
                f"{FIN_DU_NOYAU_MAX}")
        if SAFETY_KERNEL_END in skill_text and skill_text.index(SAFETY_KERNEL_END) > len(skill_bytes[:position].decode("utf-8", errors="replace")):
            erreurs.append(f"{SKILL} : SAFETY-KERNEL:END après {FIN_DU_NOYAU}")
    routes_attendues = {p.removeprefix("skills/athena/") for p in (*REFERENCES, INDEX)}
    routes_trouvees = set(re.findall(r"references/[a-z0-9-]+\.md", skill_text))
    if routes_attendues != routes_trouvees:
        erreurs.append(
            f"{SKILL} : routage 1:1 incomplet "
            f"(manque {sorted(routes_attendues - routes_trouvees)}, "
            f"en trop {sorted(routes_trouvees - routes_attendues)})")
    return erreurs


def assembler(fichiers: dict[str, bytes]) -> bytes:
    """Pack *fichiers* into a deterministic ``.plugin`` zip archive."""
    tampon = io.BytesIO()
    with zipfile.ZipFile(tampon, "w", zipfile.ZIP_DEFLATED) as zf:
        for chemin in sorted(fichiers):
            info = zipfile.ZipInfo(chemin, date_time=_ZIP_DATE)
            info.compress_type = zipfile.ZIP_DEFLATED
            info.create_system = 3
            info.external_attr = 0o100644 << 16
            zf.writestr(info, fichiers[chemin], compresslevel=9)
    return tampon.getvalue()


def lire_archive(donnees: bytes) -> dict[str, bytes]:
    with zipfile.ZipFile(io.BytesIO(donnees)) as zf:
        return {nom: zf.read(nom) for nom in sorted(zf.namelist())}


def nom_archive() -> str:
    return f"{NOM}-{VERSION}.plugin"


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description=(
            "Construit le greffon claude.ai « athena » depuis "
            "plugin/athena et le registre des outils."
        )
    )
    parser.add_argument(
        "--sortie",
        default=str(DIST / nom_archive()),
        help=f"Archive à écrire (défaut : dist/{nom_archive()} à la racine).",
    )
    parser.add_argument(
        "--deplie",
        default="",
        help=("Dossier où écrire aussi les fichiers livrés : le miroir "
              "(../../athena-plugin/plugins/athena, l'ancienne copie retirée "
              "d'abord), ou un dossier à relire."),
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help=("N'écrit rien : compare une reconstruction à l'archive "
              "--sortie existante ; code 1 si elles diffèrent."),
    )
    args = parser.parse_args(argv)

    # Avoid cp1252 UnicodeEncodeError on Windows consoles.
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except (AttributeError, ValueError):
        # Wrapped or non-standard stdout keeps its current encoding.
        pass

    try:
        fichiers = construire()
    except ErreurDeConstruction as exc:
        print(f"ERREUR : {exc}")
        return 1

    print(f"Greffon {NOM} {VERSION} — {ligne_version()}\n")
    for chemin, donnees in fichiers.items():
        plafond = BUDGETS.get(chemin)
        lignes = donnees.count(b"\n")
        etat = "" if plafond is None else (
            f"(plafond {plafond}, {'ok' if len(donnees) <= plafond else 'TROP LONG'})")
        print(f"  {chemin:<52} {len(donnees):>6} octets {lignes:>3} lignes {etat}")

    erreurs = problemes(fichiers)
    if erreurs:
        print("\nREFUSÉ — rien n'est écrit :")
        for erreur in erreurs:
            print(f"  • {erreur}")
        return 1

    archive = assembler(fichiers)
    sortie = Path(args.sortie)

    if args.check:
        if not sortie.is_file():
            print(f"\nAucune archive à comparer : {sortie}")
            return 1
        existante = lire_archive(sortie.read_bytes())
        if existante == fichiers:
            print(f"\nÀ jour : {sortie} est identique à une reconstruction.")
            return 0
        differents = sorted(
            set(existante) ^ set(fichiers)
            | {n for n in set(existante) & set(fichiers) if existante[n] != fichiers[n]}
        )
        print(f"\nPÉRIMÉ : {sortie} diffère d'une reconstruction — "
              "reconstruire, déplier dans le miroir et pousser. "
              "Membres en cause :")
        for nom in differents:
            print(f"  • {nom}")
        return 1

    sortie.parent.mkdir(parents=True, exist_ok=True)
    provisoire = sortie.with_name(sortie.name + ".tmp")
    provisoire.write_bytes(archive)
    os.replace(provisoire, sortie)
    print(f"\nArchive : {sortie} ({len(archive)} octets, "
          f"sha256 {hashlib.sha256(archive).hexdigest()[:12]})")

    if args.deplie:
        racine = Path(args.deplie)
        for chemin, donnees in fichiers.items():
            cible = racine / chemin
            cible.parent.mkdir(parents=True, exist_ok=True)
            cible.write_bytes(donnees)
        print(f"Fichiers dépliés : {racine}")

    print(
        "\nPour livrer : déplier dans le miroir athena-plugin (--deplie), y "
        "reporter la\nversion dans .claude-plugin/marketplace.json, valider "
        "et pousser — claude.ai se\nsynchronise sur ce dépôt GitHub. Rien à "
        "téléverser."
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
