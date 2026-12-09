"""Tests du composant de pagination partagé : classes compilées, contrats htmx
(page, hx-include, JSON hx-vals), accessibilité et contrôles grisés inertes."""

import json
import os
import re
import sys
from pathlib import Path

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from pagination import (  # noqa: E402
    JUMP_PAGES,
    PAGE_SIZE,
    cursor_pagination,
    paginate,
)

_GROS_PAGES = 2 * JUMP_PAGES + 4

_RACINE = Path(__file__).resolve().parent.parent.parent
_GABARIT = "components/pagination.html"

_CLASS_RE = re.compile(r'class="([^"]+)"')
_BUTTON_RE = re.compile(r"<button\b.*?</button>", re.S)
_MS_CALL_RE = re.compile(r"""\bms\(\s*['"]([a-z0-9_]+)['"]""")
_ARIA_RE = re.compile(r'aria-label="[^"]+"')
# Match raw disabled attribute, not CSS classes like disabled:opacity-60.
_DISABLED_RE = re.compile(r"\sdisabled(?=[\s>/])")


def _actifs(html):
    return [c for c in _BUTTON_RE.findall(html) if not _DISABLED_RE.search(c)]


def _inertes(html):
    return [c for c in _BUTTON_RE.findall(html) if _DISABLED_RE.search(c)]


def _empreinte(html):
    return tuple(_ARIA_RE.search(b).group(0) for b in _BUTTON_RE.findall(html))


def _env():
    from jinja2 import Environment, FileSystemLoader

    from utils.icons import ms

    # autoescape=True (Bandit B701, CodeQL py/jinja2/autoescape-false).
    e = Environment(loader=FileSystemLoader(str(_RACINE / "templates")),
                    autoescape=True)
    e.globals.update(ms=ms, url_for=lambda *a, **k: "#")
    return e


def test_an_extra_value_cannot_close_the_single_quoted_hx_vals():
    """hx-vals uses single quotes; apostrophes in extra_vals must stay escaped."""
    html = _rendu(_page_ctx(40, 2, extra_vals={"q": "a'b<c"}))
    assert "a&#39;b&lt;c" in html
    assert "a'b<c" not in html


def _rendu(ctx):
    return _env().get_template(_GABARIT).render(pagination=ctx)


def _page_ctx(total, page, **extra):
    _, ctx = paginate(list(range(total)), page)
    ctx.update(url="/liste", target="#rows", **extra)
    return ctx


def _cursor_ctx(page, total, *, next_cursor="c9", trail=None, cursor="c1", **extra):
    return cursor_pagination(
        cursor=cursor,
        trail=["c0"] if trail is None else trail,
        next_cursor=next_cursor,
        url="/liste",
        target="#rows",
        page=page,
        total=total,
        **extra,
    )


def _matrice():
    """Générer toutes les branches du gabarit pour couvrir chaque classe et contrat."""
    gros = _GROS_PAGES * PAGE_SIZE
    petit = 3 * PAGE_SIZE
    cas = []
    for total in (petit, gros):
        pages = -(-total // PAGE_SIZE)
        for page in (1, 2, 3, max(1, pages - 1), pages):
            cas.append(("page/%d/%d" % (total, page), _page_ctx(total, page)))
    for total in (None, petit, gros):
        for page in (1, 2, 3, 40):
            cas.append(("cur/%s/%d" % (total, page), _cursor_ctx(page, total)))
            cas.append(("fin/%s/%d" % (total, page),
                        _cursor_ctx(page, total, next_cursor=None)))
    cas.append(("cur/p1", _cursor_ctx(1, gros, cursor=None, trail=[])))
    cas.append(("cur/extra", _cursor_ctx(5, gros, extra_vals={"tab": "depenses"})))
    return cas


def _classes(html):
    out = set()
    for bloc in _CLASS_RE.findall(html):
        out.update(c for c in bloc.split() if c and not c.startswith("{"))
    return out


def _echappe(c):
    b = chr(92)
    for brut, ech in ((b, b * 2), (":", b + ":"), (".", b + "."), ("/", b + "/"),
                      ("[", b + "["), ("]", b + "]")):
        c = c.replace(brut, ech)
    return c


def test_every_class_in_every_branch_exists_in_the_compiled_artifact():
    """Toutes les classes de chaque branche doivent exister dans l'artefact CSS compilé."""
    css = next(_RACINE.glob("static/vendor/app.*.css")).read_text(encoding="utf-8")
    manquantes = {}
    for nom, ctx in _matrice():
        for c in sorted(_classes(_rendu(ctx))):
            if ("." + _echappe(c)) not in css:
                manquantes.setdefault(c, nom)
    assert not manquantes, "classes absentes de l'artefact : %r" % (manquantes,)


def test_the_bar_uses_exactly_the_six_navigation_glyphs():
    """La barre icon-only utilise exactement les six glyphes de navigation attendus."""
    src = (_RACINE / "templates" / _GABARIT).read_text(encoding="utf-8")
    assert set(_MS_CALL_RE.findall(src)) == {
        "chevron_left", "chevron_right",
        "keyboard_double_arrow_left", "keyboard_double_arrow_right",
        "first_page", "last_page",
    }


def test_every_glyph_the_bar_names_is_governed_by_the_icon_set():
    """Tous les glyphes du gabarit appartiennent à MATERIAL_ICONS."""
    from utils.icons import MATERIAL_ICONS
    src = (_RACINE / "templates" / _GABARIT).read_text(encoding="utf-8")
    assert set(_MS_CALL_RE.findall(src)) <= set(MATERIAL_ICONS)


def test_a_control_carries_the_whole_hx_contract_or_none_of_it():
    """Tout bouton actif porte page et contrat htmx complet ; tout bouton grisé en est dépourvu."""
    for nom, ctx in _matrice():
        for ctrl in _BUTTON_RE.findall(_rendu(ctx)):
            if _DISABLED_RE.search(ctrl):
                assert "hx-" not in ctrl, (nom, ctrl[:160])
            else:
                assert '"page"' in ctrl and "hx-get" in ctrl, (nom, ctrl[:160])


def test_every_control_carries_hx_include_and_extra_vals():
    html = _rendu(_cursor_ctx(JUMP_PAGES + 2, _GROS_PAGES * PAGE_SIZE,
                              extra_vals={"tab": "depenses"}))
    ctrls = _BUTTON_RE.findall(html)
    assert len(ctrls) == 6, ctrls
    assert not _inertes(html), _inertes(html)
    for ctrl in ctrls:
        assert 'hx-include="#filters input, #filters select"' in ctrl
        assert '"tab": "depenses"' in ctrl


def test_leap_controls_clear_the_cursor():
    """Les contrôles de saut vident le curseur pour viser la page absolue."""
    html = _rendu(_cursor_ctx(JUMP_PAGES + 2, _GROS_PAGES * PAGE_SIZE))
    sauts = [c for c in _actifs(html)
             if "page (" in c or "Première page" in c or "de %d pages" % JUMP_PAGES in c]
    assert len(sauts) == 4, sauts
    for ctrl in sauts:
        assert '"cursor": ""' in ctrl and '"trail": ""' in ctrl


def test_the_bar_is_hidden_for_a_single_page():
    assert _rendu(_page_ctx(PAGE_SIZE - 1, 1)).strip() == ""
    assert _rendu(None).strip() == ""


def test_a_missing_total_leaves_only_the_walk_and_the_way_home():
    """Sans total, seuls « Début », « Précédent » et « Suivant » restent disponibles."""
    html = _rendu(_cursor_ctx(7, None))
    assert "Dernière page" not in html
    assert "de %d pages" % JUMP_PAGES not in html
    assert "Page précédente" in html and "Page suivante" in html
    assert "Première page" in html
    assert len(_BUTTON_RE.findall(html)) == 3, _empreinte(html)
    indicateur = " ".join(html.split())
    assert "Page 7 <" in indicateur or "Page 7</span>" in indicateur
    assert " / " not in indicateur, "aucun total ne doit paraître"


def test_the_total_is_shown_when_it_is_known():
    assert "Page 2 / 7" in " ".join(_rendu(_page_ctx(7 * PAGE_SIZE, 2)).split())


def test_every_control_is_a_button_with_an_aria_label():
    """Chaque contrôle est un <button> muni d'un aria-label et d'un title (Rule 9)."""
    for nom, ctx in _matrice():
        html = _rendu(ctx)
        assert "<a " not in html, nom
        for ctrl in _BUTTON_RE.findall(html):
            assert _ARIA_RE.search(ctrl), (nom, ctrl[:120])
            assert 'title="' in ctrl, (nom, ctrl[:120])


@pytest.mark.parametrize("pages", [2, 3, 4, JUMP_PAGES + 1, JUMP_PAGES + 2,
                                   JUMP_PAGES + 3, _GROS_PAGES])
def test_the_button_row_is_identical_across_a_full_walk_of_one_list(pages):
    """L'ordre et le nombre des contrôles restent invariants sur toute la marche."""
    empreintes = {_empreinte(_rendu(_page_ctx(pages * PAGE_SIZE, page)))
                  for page in range(1, pages + 1)}
    assert len(empreintes) == 1, empreintes


def test_a_countless_list_keeps_one_shape_too():
    empreintes = {_empreinte(_rendu(_cursor_ctx(page, None)))
                  for page in (1, 2, 3, 12, 40)}
    assert len(empreintes) == 1, empreintes


@pytest.mark.parametrize("pages", [2, 3, 4, JUMP_PAGES + 1, JUMP_PAGES + 2,
                                   JUMP_PAGES + 3, _GROS_PAGES])
def test_no_list_renders_a_control_that_is_dead_on_every_one_of_its_pages(pages):
    """Aucun contrôle mort sur toute la liste n'est rendu."""
    vus, actifs = set(), set()
    for page in range(1, pages + 1):
        html = _rendu(_page_ctx(pages * PAGE_SIZE, page))
        vus |= set(_empreinte(html))
        actifs |= {_ARIA_RE.search(b).group(0) for b in _actifs(html)}
    assert vus == actifs, (pages, sorted(vus - actifs))


@pytest.mark.parametrize("pages,page", [
    (1, 3), (2, 7), (3, 40), (JUMP_PAGES + 1, JUMP_PAGES + 2),
    (JUMP_PAGES + 2, 1), (JUMP_PAGES + 2, JUMP_PAGES + 2), (_GROS_PAGES, 12),
])
def test_a_control_that_applies_is_never_hidden(pages, page):
    """Tout contrôle applicable reste rendu même si page dépasse un total périmé."""
    ctx = _cursor_ctx(page, pages * PAGE_SIZE)
    html = _rendu(ctx)
    if ctx["show_first"]:
        assert "Première page" in html
    if ctx["show_end"]:
        assert "Dernière page" in html
    if ctx["jump_prev_page"]:
        assert "Reculer de" in html
    if ctx["jump_next_page"]:
        assert "Avancer de" in html


def test_a_disabled_control_carries_no_hx_attribute_and_still_names_itself():
    """Un bouton grisé n'émet aucun attribut hx-* ni classe hover: active."""
    html = _rendu(_page_ctx(7 * PAGE_SIZE, 1))
    morts = _inertes(html)
    assert len(morts) == 2, _empreinte(html)
    for c in morts:
        assert "hx-" not in c, c[:160]
        # Inspect JSON keys rather than substrings (disabled:cursor-not-allowed contains 'cursor').
        assert '"page"' not in c, c[:160]
        assert '"cursor"' not in c, c[:160]
        assert _ARIA_RE.search(c), c[:160]
        assert 'title="' in c, c[:160]
        assert "hover:" not in c, c[:160]
        assert "cursor-pointer" not in c, c[:160]


def test_the_row_is_six_controls_at_the_documented_touch_size():
    """Cible tactile >= 44 px (Rule 9) vérifiée via les classes de taille."""
    html = _rendu(_page_ctx(_GROS_PAGES * PAGE_SIZE, 12))
    ctrls = _BUTTON_RE.findall(html)
    assert len(ctrls) == 6, _empreinte(html)
    for c in ctrls:
        assert "px-3" in c and "py-3" in c, c[:160]
        assert "px-4" not in c and "py-1.5" not in c, c[:160]
    assert "ms-20" in html


def test_the_bar_is_one_row_with_the_counter_below_it():
    """Une rangée w-full suivie du compteur dans l'ordre du DOM."""
    html = _rendu(_page_ctx(_GROS_PAGES * PAGE_SIZE, 12))
    assert html.count("justify-between") == 1, html.count("justify-between")
    assert "w-full" in html and "flex-col" in html
    # No gap utility so 6 controls fit mobile width without clipping.
    assert "justify-center gap-2" not in html
    assert 'role="status"' in html
    assert html.index('role="status"') > html.rindex("</button>")
    assert "<span></span>" not in html


def test_every_hx_vals_payload_is_valid_json_in_every_branch():
    """Chaque attribut hx-vals est du JSON valide dans toutes les branches."""
    for nom, ctx in _matrice():
        for charge in re.findall(r"hx-vals='([^']+)'", _rendu(ctx)):
            valeurs = json.loads(charge)
            assert "page" in valeurs, (nom, charge)
            assert valeurs["page"] != "None", (nom, charge)
