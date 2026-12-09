"""Compétence « Analyse documentaire » : présence de sous_nature, privilèges, indices_protection et dépliage."""

import importlib.util
import os

_SCRIPT = os.path.join(
    os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))),
    "scripts", "exporter_competence_analyse.py",
)


def _module():
    spec = importlib.util.spec_from_file_location("_exp_analyse", _SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _corps() -> str:
    return _module().CORPS


def test_le_corps_nomme_la_sous_nature():
    # Le modèle ne choisit JAMAIS la catégorie : il arrête la sous-nature,
    # et `record_analyse` en dérive la catégorie. Le corps doit le dire,
    # sans quoi le modèle cherchera une catégorie que le schéma n'offre pas.
    corps = _corps()
    assert "sous_nature" in corps
    assert "DÉRIVE" in corps or "dérive" in corps


def test_le_corps_nomme_les_privileges():
    # Le niveau de protection se calcule des privilèges retenus, cumulés.
    corps = _corps()
    assert "privilège" in corps.lower()
    assert "cumul" in corps.lower()


def test_le_corps_exige_les_indices_de_protection():
    # indices_protection est la seule trace du raisonnement et ne dérive de rien.
    assert "indices_protection" in _corps()

def test_le_corps_impose_un_seul_appel_par_document():
    # dry_run n'est plus un paramètre (additionalProperties: False) ; un appel par document.
    corps = _corps()
    assert "dry_run" not in corps
    assert "idempotency_key" in corps
    assert "LOT" in corps or "lot" in corps

# ── Dépliage Markdown ───────────────────────────────────────────────────

_NL = chr(10)


def test_deplier_ne_perd_ni_ne_reordonne_aucun_mot():
    # Préserve chaque ligne et l'ordre dans le corps et les annexes.
    module = _module()
    textes = [module.CORPS] + [rendu() for _, _, rendu in module._FICHIERS]
    for avant in textes:
        assert module.deplier(avant).split() == avant.split()


def test_deplier_garde_les_retours_d_un_bloc_indente():
    # Blocs de code indentés (4 espaces) : chaque retour est significatif.
    module = _module()
    source = _NL.join([
        "Un exemple :",
        "",
        "    premiere ligne",
        "    seconde ligne",
        "",
        "La suite du",
        "texte courant.",
        "",
    ])
    deplie = module.deplier(source)
    assert "    premiere ligne" + _NL + "    seconde ligne" in deplie
    assert "La suite du texte courant." in deplie


def test_deplier_laisse_une_rangee_de_tableau_par_ligne():
    # Rangées de tableau : chaque ligne reste distincte.
    module = _module()
    source = _NL.join(["| a | b |", "| - | - |", "| 1 | 2 |", ""])
    deplie = module.deplier(source)
    assert "| a | b |" in deplie and "| 1 | 2 |" in deplie
    assert "| a | b | | - | - |" not in deplie


def test_deplier_ouvre_une_ligne_par_item_de_liste():
    # Les items de liste restent sur des lignes distinctes.
    module = _module()
    source = _NL.join(
        ["- premier item qui", "  continue ici", "- second item", ""]
    )
    deplie = module.deplier(source)
    assert "- premier item qui continue ici" in deplie
    assert deplie.count("- second item") == 1
    assert "continue ici - second" not in deplie


def test_deplier_ne_colle_pas_deux_lignes_de_citation():
    # Les lignes de citation (> ) ne se joignent pas en une seule ligne.
    module = _module()
    source = _NL.join(["> Première ligne.", "> Seconde ligne.", ""])
    deplie = module.deplier(source)
    assert "> Première ligne." + _NL + "> Seconde ligne." in deplie
    assert "Première ligne. > Seconde" not in deplie

def test_les_annexes_exportees_gardent_leur_citation_d_en_tete():
    module = _module()
    for _, _, rendu in module._FICHIERS:
        for ligne in module.deplier(rendu()).split(_NL):
            if ligne.startswith(">"):
                assert " > " not in ligne


def test_deplier_conserve_les_titres_et_les_lignes_vides():
    # La ligne vide sépare les paragraphes ; un titre occupe sa propre ligne.
    module = _module()
    source = _NL.join(
        ["## Titre", "Une phrase", "coupée.", "", "Une autre.", ""]
    )
    deplie = module.deplier(source)
    assert deplie.startswith("## Titre" + _NL)
    assert "Une phrase coupée." in deplie
    assert _NL + _NL in deplie


def test_le_corps_exporte_est_deplie():
    # Le fichier exporté lui-même est déplié.
    module = _module()
    corps = module.deplier(module.CORPS)
    longues = [ligne for ligne in corps.split(_NL) if len(ligne) > 90]
    assert longues, "aucune ligne longue : le corps n'a pas été déplié"


def test_le_corps_dit_que_la_categorie_du_juriste_est_gardee():
    # L'analyse conserve la catégorie du juriste et repart toujours présumée.
    corps = " ".join(_module().deplier(_module().CORPS).split())
    assert "Il **remplace** la catégorie stockée. La précédente" not in corps
    assert "si c'est l'avocat qui l'avait posée, un avertissement" not in corps
    assert "celle-là est GARDÉE, et si la sous-nature" in corps
    assert "avec sa confirmation" not in corps
    assert "divergence_categorie" in corps
    assert "confirmée avant cette analyse" not in corps
    assert "sa confirmation couvrait celle-là, pas la tienne" in corps
