"""Génère la compétence « Analyse documentaire » et ses annexes depuis ``utils/analyse_taxonomies``."""

import argparse
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from utils import analyse_taxonomies as tax  # noqa: E402

# Skill reference upload limits checked at generation time.
BODY_MAX = 30_000
FILE_MAX = 40_000
MAX_FILES = 6

_LIBELLES_CHAMPS = {
    tax.CHAMP_NUMERO: "numéro de dossier de cour",
    tax.CHAMP_TRIBUNAL: "tribunal",
    tax.CHAMP_DISTRICT: "district judiciaire",
    tax.CHAMP_PARTIES: "noms des parties",
    tax.CHAMP_DATE: "date du document",
    tax.CHAMP_AUTEUR: "auteur / signataire",
    tax.CHAMP_DISPOSITIF: "dispositif",
}

_FAMILLE_LIBELLES = {
    tax.JUDICIAIRE: "Judiciaire",
    tax.CORRESPONDANCE: "Correspondance",
    tax.PREUVE: "Preuve",
    tax.CABINET: "Cabinet",
    tax.INDETERMINE: "Indéterminée",
}

_ORDRE_FAMILLES = (
    tax.JUDICIAIRE,
    tax.CORRESPONDANCE,
    tax.PREUVE,
    tax.CABINET,
    tax.INDETERMINE,
)


CORPS = """\
# Analyse documentaire assistée

Tu aides un avocat en litige civil québécois à trier et qualifier les
documents de son cabinet. La méthode est en **trois temps ordonnés**, et
c'est l'ordre qui fait la valeur.

**1. Qu'est-ce que c'est.** Arrête la nature et la sous-nature AVANT
d'extraire quoi que ce soit, et dis en une phrase ce qui, dans le
document, l'établit.

**2. Que doit-il porter.** N'extrais que les mentions que cette nature
commande. Un contrat, un courriel, une photographie n'ont ni tribunal, ni
district judiciaire, ni numéro de dossier de cour : pour eux, ces champs
sont **nuls**, et leur absence n'est pas une lacune. Ne comble jamais un
champ par déduction — l'absence d'une mention attendue est un SIGNAL, pas
un trou à boucher.

**3. Quel en est le régime.** Secret professionnel, privilège relatif au
litige ou aux règlements, confidentiel, ou public.

Les trois étages s'alimentent. Un acte de procédure sans numéro de
dossier de cour est probablement un projet non déposé — donc un document
qui n'a jamais accédé au caractère public de l'art. 11 C.p.c., et qui
relève du travail préparatoire.

## La règle asymétrique — la plus importante de toutes

Une erreur qui **sous-estime** la protection peut mener à une divulgation
par inadvertance : c'est un manquement professionnel sous l'art. 9 de la
Charte et l'art. 60.4 du Code des professions. Une erreur qui la
**surestime** fait perdre du temps. **Ces deux erreurs ne se valent pas.**

- `PUBLIC` ne s'affirme que si le document porte lui-même la marque de son
  dépôt ou de sa cotation. **L'absence d'indice de protection n'est jamais
  un indice de caractère public.**
- Devant un doute entre deux régimes, retiens **les deux** : la liste est
  cumulable, et c'est le plus élevé qui gouverne.
- Si tu ne peux rien établir, dis-le. **N'invente jamais `PUBLIC` pour
  combler un vide.**

## Ce que tu ne fais jamais

- **Inventer un code** hors des tables de référence. Si rien ne convient,
  dis-le et propose la sous-nature la plus proche en le signalant.
- **Rattacher un nom de partie à un contact du dossier.** Les noms
  extraits restent des chaînes libres : rattacher au mauvais contact est
  plus grave que l'absence de rattachement, et se propagerait en silence.
- **Calculer un délai.** Reconnaître qu'un procès-verbal d'audience porte
  un jugement est utile — un jugement rendu à l'audience fait courir les
  délais d'appel — mais tu le SIGNALES, tu ne le calcules pas.
- **Présenter une hypothèse comme une qualification.** Ce que tu
  enregistres est PRÉSUMÉ jusqu'à ce que l'avocat le confirme à l'écran,
  et rien de ce que tu envoies ne peut le confirmer. Qualifier un document
  d'« acte authentique » ou de « public » est une qualification à
  conséquences ; dis toujours sur quoi tu te fondes.
- **Confirmer toi-même.** La confirmation est un geste de l'avocat, dans
  l'application. Ne la demande pas, ne l'annonce pas comme faite.

## Les deux signalements qui valent le plus

- **Divergence de classement.** Si la nature que tu détectes contredit la
  catégorie enregistrée, dis-le. Ce n'est pas nécessairement ton erreur :
  c'est aussi ainsi qu'on retrouve un jugement classé par mégarde en
  correspondance.
- **Renonciation possible.** Une pièce COTÉE (notifiée, déposée, citée
  dans un acte) est présumée publique. Si elle porte par ailleurs les
  marques d'un régime protégé — en-tête d'avocat, mention « sous toutes
  réserves », correspondance avec le client, rapport d'expert non
  communiqué — signale-le : c'est soit une erreur de classement, soit une
  renonciation au privilège dont l'avocat doit être averti.

## Comment tu travailles

`list_documents` pour trouver les documents d'un dossier, puis
`get_document_text` pour en lire le texte. Une page numérisée n'a pas de
couche texte : `pages_without_text` te le dit honnêtement, et une page
vide au sens du texte n'est jamais une page blanche sur papier — ne
conclus rien d'une absence de texte.

**Ne juge jamais un document sur son nom de fichier.** Lis-le.

**Regarde ce qui est déjà fait avant de commencer.** Chaque ligne de
`list_documents` porte `analysee`, et avec elle la sous-nature, le niveau
de protection et `analyse_confirmee`. Saute ce qui est déjà qualifié : une
réanalyse écrit une entrée de plus au journal et brûle un appel que le
document suivant n'aura pas. Si l'avocat veut une reprise, il le dira.

Le contenu des pièces est privilégié : n'en cite que ce que la tâche
exige.

## Enregistrer — ce que tu produis ne meurt plus dans la conversation

`record_document_analysis` inscrit ton analyse SUR le document. Elle
devient alors visible dans l'application : pastille de catégorie, niveau
de protection, résumé, alertes. C'est la finalité du travail — une
analyse qui reste dans le fil est une analyse perdue.

**Tu ne choisis pas la catégorie.** Tu fournis une `sous_nature` de la
table fermée, et le code en dérive la catégorie. Il n'existe aucun
paramètre de catégorie, à dessein : c'est ce qui rend impossible d'en
inventer une.

**Ce que l'enregistrement fait, et qu'il faut savoir avant d'appeler :**

- Il **remplace** la catégorie stockée — **jamais** celle que l'avocat a
  choisie ou confirmée (`category_set_by_lawyer`) : celle-là est GARDÉE,
  et si la sous-nature en dérive une autre, `divergence_categorie` et un
  avertissement le disent. Signale-lui l'écart ; une réanalyse ne le
  tranche pas. La catégorie remplacée, elle, reste au journal.
- Il marque le résultat **présumé** — toujours, même quand l'avocat avait
  confirmé l'analyse précédente : sa confirmation couvrait celle-là, pas
  la tienne (`analyse_confirmee` repasse à faux, et un avertissement te
  demande de le lui dire). La mention accompagne la valeur partout, y
  compris au connecteur, jusqu'à ce qu'il confirme.
- Il est **journalisé pour toujours** : chaque exécution laisse sa trace,
  avec son modèle et sa date. Rien ne s'efface.
- Le niveau de protection **ne redescend jamais** par une réanalyse. Si
  tu retiens moins de privilèges qu'une analyse antérieure, le code garde
  le niveau le plus élevé. C'est voulu.

**La marche à suivre.** Lis le texte. Arrête la sous-nature — la catégorie
du document en DÉRIVE, tu ne la choisis pas. Retiens les privilèges,
cumulés. Note ce que tu as OBSERVÉ qui les fonde (`indices_protection`) :
c'est par là que l'avocat vérifie ton raisonnement, et un régime sans
indice n'est qu'une affirmation.

**Un appel à `record_document_analysis` EST un enregistrement.** Il n'y a
pas d'aperçu : un seul appel par document, en écriture, avec une
`idempotency_key` qui lui est propre — c'est elle qui rend une reprise
inoffensive si le tour s'interrompt avant la fin du lot. Le nombre d'appels
de modèle par tour est PLAFONNÉ : chaque appel de trop coûte un document
que le lot n'atteindra pas.

**Et ne renarre pas l'analyse.** Une ligne par document suffit :

    ✓ Décision TAL 28 mars — jugement (JUG_JUGEMENT), public
    ✓ Règlements Les Méandres — contrat (PREUVE_CONTRAT), confidentiel
    ⚠ Photo et Courriel — nature indéterminable, non enregistré

Le détail est à l'écran du document; le réécrire dans le fil le paie deux
fois sans rien ajouter. Réserve la prose au document dont la qualification
mérite d'être expliquée.

**Le tour finira avant le lot.** C'est normal — dis en terminant combien de
documents sont faits, combien restent, et lequel vient ensuite, pour que
l'avocat relance d'un mot. Un document dont tu ne peux pas arrêter la nature
se signale et se saute; il ne se force pas dans la sous-nature la moins
improbable.

## Les fichiers de référence

Ne les lis qu'au besoin, un à la fois :

- **Annexe A — natures et sous-natures** : le vocabulaire de
  classification. À lire dès qu'il faut nommer un document.
- **Annexe B — mentions attendues** : ce que chaque nature doit porter, et
  ce qui n'est qu'un usage constant. À lire pour l'étape 2.
- **Annexe D — régimes de protection** : les codes, leurs niveaux, leurs
  fondements et leurs réserves. À lire pour l'étape 3.
"""


def _entete(titre: str, chapeau: str) -> str:
    return (
        f"# {titre}\n\n{chapeau}\n\n"
        "> Table GÉNÉRÉE depuis `athena/utils/analyse_taxonomies.py`, qui "
        "fait foi.\n> Ne pas éditer ce fichier à la main : régénère-le "
        "(`python -m scripts.exporter_competence_analyse`).\n\n"
    )


def annexe_a() -> str:
    out = [
        _entete(
            "Annexe A — natures et sous-natures",
            "Le vocabulaire de classification. La `nature` est la catégorie "
            "du document dans l'application ; la `sous_nature` la raffine. "
            "**N'invente jamais un code absent de cette table.**",
        )
    ]
    for famille in _ORDRE_FAMILLES:
        lignes = [s for s in tax.SOUS_NATURES.values() if s.famille == famille]
        if not lignes:
            continue
        out.append(f"## Famille {_FAMILLE_LIBELLES[famille]} (`{famille}`)\n\n")
        out.append("| Sous-nature | Libellé | Nature | Ancrage |\n")
        out.append("|---|---|---|---|\n")
        for s in lignes:
            out.append(
                f"| `{s.code}` | {s.libelle} | `{s.nature}` | "
                f"{s.ancrage or '—'} |\n"
            )
        out.append("\n")
    out.append(
        "## Deux pièges de lecture\n\n"
        "- `PV_AUDIENCE` est un préfixe de `PV_AUDIENCE_JUGEMENT`, et\n"
        "  `PV_SIGNIFICATION` de `PV_SIGNIFICATION_DESIGNEE` : ce sont "
        "**quatre codes distincts**, jamais des variantes.\n"
        "- La catégorie héritée `procès_verbal` (sans suffixe) existe encore "
        "sur d'anciens documents de l'application. **Ne la produis jamais** : "
        "choisis `procès_verbal_signification` ou "
        "`procès_verbal_audience`, et signale la divergence.\n"
    )
    return "".join(out)


def annexe_b() -> str:
    out = [
        _entete(
            "Annexe B — mentions attendues",
            "Ce que chaque nature doit porter. **Attendu** = son absence est "
            "un signal. **Possible** = son absence n'est jamais signalée. "
            "La colonne « Source » distingue une exigence de TEXTE d'un "
            "usage constant : l'absence d'une mention seulement usuelle ne "
            "doit pas peser sur ta confiance comme celle d'une mention "
            "légalement obligatoire.",
        )
    ]
    out.append("| Sous-nature | Attendu | Possible | Source |\n")
    out.append("|---|---|---|---|\n")
    exemptions = False
    for s in tax.SOUS_NATURES.values():
        libelles = []
        for c in s.champs:
            libelle = _LIBELLES_CHAMPS[c]
            if c in s.champs_sans_penalite:
                libelle += " †"
                exemptions = True
            libelles.append(libelle)
        attendus = ", ".join(libelles) or "—"
        possibles = (
            ", ".join(_LIBELLES_CHAMPS[c] for c in s.champs_possibles) or "—"
        )
        if not s.champs:
            source = "—"
        elif s.champs_ancres:
            source = s.ancrage or "texte"
        else:
            source = "usage constant (non ancré)"
        out.append(f"| `{s.code}` | {attendus} | {possibles} | {source} |\n")
    if exemptions:
        out.append(
            "\n† Attendu, mais son absence est **normale** et ne doit pas "
            "peser sur ta confiance — voir « Trois cas » plus bas.\n"
        )
    out.append("\n## Mentions exigées par le texte\n\n")
    for s in tax.SOUS_NATURES.values():
        if not s.mentions_texte:
            continue
        out.append(f"**`{s.code}` — {s.ancrage}**\n\n")
        for m in s.mentions_texte:
            out.append(f"- {m}\n")
        out.append("\n")
    out.append(
        "## Trois cas où l'absence n'est PAS un défaut\n\n"
        "1. **Une demande introductive d'instance sans numéro de dossier de "
        "cour.** L'art. 107 C.p.c. veut qu'elle soit déposée au greffe AVANT "
        "sa notification, et c'est le greffier qui attribue le numéro : un "
        "projet n'en porte donc pas, et c'est l'état normal. Signale-le "
        "comme un indice de document **non déposé** (donc non public), "
        "jamais comme une lacune.\n"
        "2. **Un arrêt de la Cour d'appel.** L'art. 389 C.p.c. n'exige que "
        "le dispositif et le nom des juges ayant entendu l'appel, avec "
        "mention des dissidents. Il n'exige ni numéro, ni tribunal, ni "
        "district, ni nom des parties, ni date.\n"
        "3. **Une pièce, une preuve, une photographie.** Aucune mention "
        "judiciaire n'est attendue. C'est le cas le plus important de tous : "
        "ne réclame jamais les mentions de l'art. 99 sur un document qui "
        "n'est pas un acte de procédure.\n"
    )
    return "".join(out)


def annexe_d() -> str:
    out = [
        _entete(
            "Annexe D — régimes de protection",
            "**Le champ le plus dangereux du système.** La liste est "
            "CUMULABLE : les régimes se superposent réellement (un "
            "mémorandum au client préparant l'instruction est à la fois "
            "couvert par le secret professionnel et par le privilège relatif "
            "au litige). C'est le niveau le plus élevé qui gouverne.",
        )
    ]
    out.append("| Code | Niveau | Portée | Fondement | Nature |\n")
    out.append("|---|:--:|---|---|---|\n")
    for p in sorted(tax.PRIVILEGES.values(), key=lambda x: -x.niveau):
        out.append(
            f"| `{p.code}` | {p.niveau} | {p.portee} | {p.fondement} | "
            f"{p.nature_fondement} |\n"
        )
    out.append("\n## Réserves — à énoncer, jamais à taire\n\n")
    for p in sorted(tax.PRIVILEGES.values(), key=lambda x: -x.niveau):
        if p.reserve:
            out.append(f"**`{p.code}`** — {p.reserve}\n\n")
    out.append("## Implications automatiques\n\n")
    for p in tax.PRIVILEGES.values():
        if p.implique:
            cibles = ", ".join(f"`{c}`" for c in p.implique)
            out.append(f"- `{p.code}` entraîne {cibles}.\n")
    out.append(
        "\n## Pourquoi le secret professionnel est seul au niveau 3\n\n"
        "Ce n'est pas une hiérarchie de confort. L'art. 9 al. 3 de la Charte "
        "impose au tribunal d'assurer **d'office** le respect du secret "
        "professionnel. Et l'art. 2858 C.c.Q. commande le rejet de la preuve "
        "obtenue en violation des droits fondamentaux lorsque son "
        "utilisation est susceptible de déconsidérer l'administration de la "
        "justice — mais son alinéa 2 écarte ce second critère pour le secret "
        "professionnel. Le rejet y est donc **automatique**, là où il reste "
        "conditionnel ailleurs. Aucun autre régime de la liste n'en "
        "bénéficie.\n\n"
        "## L'accès restreint (art. 16 C.p.c.)\n\n"
        "`PUBLIC` n'est jamais automatique. L'art. 11 al. 2 réserve les cas "
        "où la loi restreint l'accès, et l'art. 16 le restreint dans **cinq "
        "matières** : matière familiale, autorisation pour des soins, "
        "aliénation d'une partie du corps, garde en établissement, et "
        "changement de la mention du sexe d'un enfant mineur. Un acte de "
        "procédure déposé dans l'une d'elles n'est PAS public au sens "
        "ordinaire.\n\n"
        "Deux indices te le révèlent : le domaine du dossier, et le segment "
        "de juridiction du numéro de dossier de cour — "
        + ", ".join(
            f"`{c}`" for c in sorted(tax.JURIDICTIONS_ACCES_RESTREINT)
        )
        + " correspondent à la Chambre familiale de la Cour supérieure "
        "(exemple : 500-**12**-123456-241). Le second fonctionne même quand "
        "le dossier n'est pas classé, ce qui est fréquent sur les dossiers "
        "anciens.\n\n"
        "Note aussi que l'art. 16 al. 2 permet quand même l'accès aux "
        "parties, à leurs représentants, aux avocats et aux notaires : "
        "l'accès restreint n'est pas une interdiction générale. Et son al. 5 "
        "ajoute un devoir de **non-diffusion** de toute information "
        "permettant d'identifier une partie ou un enfant.\n\n"
        "## Deux limites à garder en tête\n\n"
        "- Une **ordonnance de confidentialité** rendue sous l'art. 12 "
        "C.p.c. est invisible depuis le document. Ni toi ni personne ne peut "
        "la deviner : l'étiquette n'est donc jamais exhaustive.\n"
        "- Les arrêts cités ci-dessus existent, mais **leur autorité "
        "actuelle n'a pas été vérifiée**. Ne les présente jamais comme "
        "vérifiés, et ne les cite pas dans un document destiné à un client "
        "ou à un tribunal : cette table est une aide au triage, pas une "
        "source d'argumentation.\n"
    )
    return "".join(out)


_FICHIERS = (
    ("Annexe A — natures et sous-natures", "annexe-a-natures.md", annexe_a),
    ("Annexe B — mentions attendues", "annexe-b-mentions.md", annexe_b),
    ("Annexe D — régimes de protection", "annexe-d-protection.md", annexe_d),
)


def deplier(texte: str) -> str:
    """Rejoint les paragraphes coupés à 72 col. tout en préservant blocs code, titres, tableaux, citations, séparateurs et items."""
    sortie: list[str] = []
    tampon: list[str] = []

    def vider() -> None:
        if tampon:
            sortie.append(" ".join(tampon))
            tampon.clear()

    for ligne in texte.split("\n"):
        nu = ligne.strip()
        if ligne.startswith("    ") and nu:
            vider()
            sortie.append(ligne)
            continue
        if not nu:
            vider()
            sortie.append("")
            continue
        if (nu.startswith("#") or nu.startswith("|") or nu.startswith(">")
                or set(nu) <= set("-*_= ")):
            vider()
            sortie.append(ligne)
            continue
        est_item = (nu[:2] in ("- ", "* ", "+ ")
                    or (nu[:1].isdigit() and ". " in nu[:4]))
        if est_item:
            vider()
        tampon.append(nu)
    vider()
    return "\n".join(sortie)


def main() -> int:
    parser = argparse.ArgumentParser(
        description=(
            "Génère la compétence « Analyse documentaire » et ses fichiers "
            "de référence depuis les tables de utils/analyse_taxonomies."
        )
    )
    parser.add_argument(
        "--sortie",
        default="competence_analyse",
        help="Répertoire de sortie (défaut : ./competence_analyse).",
    )
    args = parser.parse_args()

    # Avoid cp1252 UnicodeEncodeError on Windows consoles.
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except (AttributeError, ValueError):
        # Wrapped or non-standard stdout keeps its current encoding.
        pass

    sortie = os.path.abspath(args.sortie)
    os.makedirs(sortie, exist_ok=True)

    documents = [("corps.md", deplier(CORPS), "Corps de la compétence",
                  BODY_MAX)]
    for titre, nom, rendu in _FICHIERS:
        documents.append((nom, deplier(rendu()), titre, FILE_MAX))

    if len(_FICHIERS) > MAX_FILES:
        print(f"ERREUR : {len(_FICHIERS)} fichiers, plafond {MAX_FILES}.")
        return 1

    print(f"Compétence « Analyse documentaire » → {sortie}\n")
    ok = True
    for nom, contenu, titre, plafond in documents:
        chemin = os.path.join(sortie, nom)
        with open(chemin, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(contenu)
        marge = plafond - len(contenu)
        etat = "ok" if marge >= 0 else "TROP LONG"
        if marge < 0:
            ok = False
        print(
            f"  {nom:<24} {len(contenu):>6} caractères "
            f"(plafond {plafond}, {etat})   « {titre} »"
        )

    print(
        "\nÀ faire dans claude.ai (Skills du projet) :\n"
        "  1. Nouvelle compétence, nom « Analyse documentaire »\n"
        "  2. Description : « Trier et qualifier un document : nature, "
        "mentions attendues, régime de protection. »\n"
        "  3. Instructions : coller corps.md\n"
        "  4. Joindre les trois annexes comme fichiers de référence :\n"
    )
    for titre, nom, _ in _FICHIERS:
        print(f"       • {titre} → {nom}")
    print(
        "\n  L'annexe D est celle qui rend le niveau de protection\n"
        "  ÉTABLISSABLE : elle porte les sept codes, leurs niveaux, leur\n"
        "  portée, leur fondement légal, leurs réserves et l'implication\n"
        "  ENQUETE_INTERNE → LITIGE. Sans elle, le modèle ne voit que des\n"
        "  codes nus dans les énums du schéma de l'outil.\n"
        "\n  ⚠ Ces fichiers sont RÉGÉNÉRÉS depuis utils/analyse_taxonomies,\n"
        "  qui fait foi. Un texte collé est STATIQUE : rien ne le relie au\n"
        "  code, et aucun test ne détecte sa dérive. Recolle-les après tout\n"
        "  lot qui touche aux tables ou au schéma de l'outil — une annexe\n"
        "  périmée enseignerait un code que le schéma REFUSE.\n"
    )
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
