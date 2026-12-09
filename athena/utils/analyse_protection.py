"""Dérivations déterministes de l'analyse documentaire (pure : ``typing`` seul).

Le modèle observe ; le code qualifie. Principe cardinal : échouer vers le haut
(mieux vaut un faux positif qu'une divulgation sous art. 9 Charte / art. 60.4
Code des professions). Retient le régime le plus protecteur plausible, échoue
fermé (``niveau_protection([])`` rend ``None``, jamais ``0`` / ``PUBLIC``), ne
déclasse jamais automatiquement et laisse la décision finale à l'avocat.
"""

from __future__ import annotations

from typing import Any, Optional

from utils.analyse_taxonomies import (
    DOMAINES_ACCES_RESTREINT,
    JURIDICTIONS_ACCES_RESTREINT,
    PRIVILEGES,
    SOUS_NATURES,
    matrice_champs,
)

# Les motifs sont des jetons ASCII machine-stables : ils sont
# journalisables (une taxonomie fermée ne révèle rien du document),
# contrairement aux « indices de protection », qui décrivent le document et
# ne quittent jamais Firestore.
MOTIF_PROJET_NON_DEPOSE = "projet_non_depose"
MOTIF_ACCES_RESTREINT_DOMAINE = "acces_restreint_domaine"
MOTIF_ACCES_RESTREINT_NUMERO = "acces_restreint_numero"
MOTIF_DOMAINE_INDETERMINE = "domaine_indetermine"
MOTIF_DEFAUT_RESIDUEL = "defaut_residuel"
# Le défaut PUBLIC d'une nature réputée publique a été ÉCARTÉ parce qu'un
# régime protégé a été observé sur ce document précis. Nommé du côté de ce
# qui s'est passé (la présomption cède), pas du côté de la nature.
MOTIF_PRESOMPTION_PUBLIQUE_ECARTEE = "presomption_publique_ecartee"


def _present(valeur: Any) -> bool:
    """UNE définition de « présent », écrite une fois.

    Une chaîne blanche est absente — «&nbsp;» n'est pas un numéro de
    dossier de cour. Une liste vide est absente.
    """
    if valeur is None:
        return False
    if isinstance(valeur, str):
        return bool(valeur.strip())
    if isinstance(valeur, (list, tuple, set, dict)):
        return bool(valeur)
    return True


# ── Champs attendus ─────────────────────────────────────────────────────


def champs_attendus_absents(
    sous_nature: str,
    extrait: dict,
    *,
    contient_dispositif: Optional[bool] = None,
) -> tuple[str, ...]:
    """Les « ✓ » de l'annexe B que l'extraction ne porte pas.

    Les « ○ » ne sont JAMAIS signalés — c'est toute la raison d'être des
    deux symboles. Rend un tuple **dans l'ordre de la matrice** (jamais un
    ensemble) : cet ordre est ce que l'interface affiche et ce qu'un test
    épingle.
    """
    attendus, _possibles, _ancres = matrice_champs(
        sous_nature, contient_dispositif=contient_dispositif
    )
    return tuple(c for c in attendus if not _present(extrait.get(c)))


def champs_penalisants(
    sous_nature: str,
    absents: tuple[str, ...],
    *,
    contient_dispositif: Optional[bool] = None,
) -> tuple[str, ...]:
    """Filtre les champs absents devant peser sur la confiance.

    Une sous-nature non ancrée (usage non exigé par un texte) et
    ``champs_sans_penalite`` (ex. numéro de cour absent d'une demande
    introductive non encore déposée, art. 107 C.p.c.) sont exclus.
    """
    _attendus, _possibles, ancres = matrice_champs(
        sous_nature, contient_dispositif=contient_dispositif
    )
    if not ancres:
        return ()
    entry = SOUS_NATURES.get(sous_nature)
    exemptes = set(entry.champs_sans_penalite) if entry else set()
    return tuple(c for c in absents if c not in exemptes)


# ── Le niveau de protection ─────────────────────────────────────────────


def niveau_protection(privileges) -> Optional[int]:
    """Retourne le niveau maximal parmi les codes reconnus, ou ``None`` si vide.

    ``PUBLIC`` (niveau 0) exige un code explicite — jamais atteint par défaut.
    """
    niveaux = [
        PRIVILEGES[c].niveau for c in (privileges or []) if c in PRIVILEGES
    ]
    return max(niveaux) if niveaux else None


# ── Le régime retenu ────────────────────────────────────────────────────


def _acces_restreint(
    *,
    domaine_dossier: str,
    numeros: tuple[str, ...],
) -> Optional[str]:
    """Détecte si le document relève d'un accès restreint (art. 16 C.p.c.).

    Vérifie d'abord le domaine, puis le segment de juridiction du numéro de
    cour (un dossier hérité « familial » sans domaine ``FAM`` classifié reste
    protégé via le numéro extrait).
    """
    if domaine_dossier in DOMAINES_ACCES_RESTREINT:
        return MOTIF_ACCES_RESTREINT_DOMAINE
    for numero in numeros:
        segment = _segment_juridiction(numero)
        if segment and segment in JURIDICTIONS_ACCES_RESTREINT:
            return MOTIF_ACCES_RESTREINT_NUMERO
    return None


def _segment_juridiction(numero: str) -> str:
    """Les deux chiffres de juridiction d'un « NNN-NN-NNNNNN-NNN ».

    Volontairement minimal et tolérant : ce module ne refait pas l'analyse
    du numéro de cour (models/reference la fait), il ne lit qu'un segment
    pour un test d'appartenance.
    """
    parts = str(numero or "").strip().split("-")
    if len(parts) >= 2 and parts[1].isdigit() and len(parts[1]) == 2:
        return parts[1]
    return ""


def appliquer_regime(
    *,
    nature: str,
    sous_nature: str,
    privileges,
    champs_absents: tuple[str, ...],
    domaine_dossier: str = "",
    numero_dossier_extrait: str = "",
    numero_dossier_du_dossier: str = "",
) -> tuple[tuple[str, ...], Optional[int], tuple[str, ...]]:
    """(codes retenus, niveau, motifs) — le régime que le CODE arrête.

    L'ordre des étapes est porteur : chacune ne peut que MONTER le niveau,
    sauf la première (l'union), qui part du plus protecteur des deux avis.
    """
    motifs: list[str] = []
    retenus: set[str] = {c for c in (privileges or []) if c in PRIVILEGES}

    entry = SOUS_NATURES.get(sous_nature)
    defauts = set(entry.protection_defaut) if entry else set()

    # 1. Cumul avec la protection par défaut, sauf défaut PUBLIC contredit par
    #    un indice protégé déjà observé (évite contradiction sur pièce cotée).
    if defauts == {"PUBLIC"} and _a_du_protege(retenus):
        motifs.append(MOTIF_PRESOMPTION_PUBLIQUE_ECARTEE)
    else:
        retenus |= defauts

    # 2. Fermer sur les implications (ENQUETE_INTERNE entraîne LITIGE).
    for code in list(retenus):
        retenus |= set(PRIVILEGES[code].implique)

    # 3. Acte de procédure sans numéro de cour (art. 11 C.p.c.) = projet préparatoire (LITIGE).
    if nature == "procédure" and "numero_dossier_cour" in champs_absents:
        retenus.discard("PUBLIC")
        retenus.add("LITIGE")
        motifs.append(MOTIF_PROJET_NON_DEPOSE)

    # 4. Rabattement de l'art. 16 : l'accès restreint retire le caractère
    #    public. Et un domaine INDÉTERMINÉ ne l'autorise pas non plus — on
    #    ne peut pas établir qu'un dossier non classé n'est pas familial.
    numeros = tuple(
        n for n in (numero_dossier_extrait, numero_dossier_du_dossier) if n
    )
    motif_restreint = _acces_restreint(
        domaine_dossier=domaine_dossier, numeros=numeros
    )
    if motif_restreint:
        retenus.discard("PUBLIC")
        retenus.add("CONFIDENTIEL")
        motifs.append(motif_restreint)
    elif "PUBLIC" in retenus and not str(domaine_dossier or "").strip():
        retenus.discard("PUBLIC")
        retenus.add("CONFIDENTIEL")
        motifs.append(MOTIF_DOMAINE_INDETERMINE)

    # 5. Défaut résiduel — JAMAIS `PUBLIC`.
    if not retenus:
        retenus.add("CONFIDENTIEL")
        motifs.append(MOTIF_DEFAUT_RESIDUEL)

    ordonnes = tuple(
        code for code in PRIVILEGES if code in retenus
    )
    return ordonnes, niveau_protection(ordonnes), tuple(motifs)


def _a_du_protege(codes) -> bool:
    return any(
        PRIVILEGES[c].niveau >= 2 for c in codes if c in PRIVILEGES
    )


# ── Les alertes ─────────────────────────────────────────────────────────


def alerte_dispositif_detecte(
    sous_nature: str, contient_dispositif: Optional[bool]
) -> bool:
    """True si le procès-verbal d'audience porte (ou pourrait porter : ``None``) un dispositif.

    Signale uniquement ; ne doit jamais calculer ou déclencher de délai d'appel
    automatiquement (aucun import de ``utils/deadlines`` ni ``models/protocol``).
    """
    if sous_nature == "PV_AUDIENCE_JUGEMENT":
        return True
    if sous_nature == "PV_AUDIENCE":
        return contient_dispositif is not False
    return False


def alerte_renonciation_possible(nature: str, privileges) -> bool:
    """Détecte une pièce cotée (présumée publique) portant des indices de niveau ≥ 2.

    Signale une erreur de classement ou renonciation potentielle sans modifier
    le statut ni analyser de texte libre par regex.
    """
    return nature == "pièce" and _a_du_protege(privileges or [])


def divergence_numero_dossier(
    numero_extrait: str, numero_du_dossier: str
) -> bool:
    """True si les chiffres du numéro extrait contredisent ceux du dossier (signal art. 16 C.p.c.)."""
    a = "".join(ch for ch in str(numero_extrait or "") if ch.isdigit())
    b = "".join(ch for ch in str(numero_du_dossier or "") if ch.isdigit())
    return bool(a) and bool(b) and a != b
