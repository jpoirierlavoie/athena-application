"""Ensure template banners rendering request text (?erreur=, ?message=) carry
wrap-anywhere so unbroken tokens wrap at 375 px inside flex rows (Rule 9, CWE-1333)."""

import pathlib

ATHENA = pathlib.Path(__file__).resolve().parent.parent.parent
TEMPLATE_ROOTS = (ATHENA / "templates", ATHENA / "client" / "templates")
UTILITY = "wrap-anywhere"

# (template, printed expression) -> non-request-text reason (checked live).
FIXED_SENTENCES = {
    ("templates/settings/affichage.html", "erreur"): (
        "the refusal routes/settings._affichage_page writes itself"),
    ("templates/parties/_mandataire_search_results.html", "message"): (
        "the search route's own sentence (« Sélectionnez d'abord un rôle. »)"),
    ("templates/components/empty_state.html",
     "message|default('Aucun élément.')"): (
        "its one includer, parties/_partie_rows.html, renders under "
        "parties.partie_list, which passes no message: the default prints"),
    ("client/templates/erreur.html", "message or t('err_page_fallback')"): (
        "client/app.py's error handlers and client/routes.py pass it fixed "
        "FR/EN sentences"),
}

_BANNER_NAMES = ("erreur", "message")


def _printed(text: str):
    i = 0
    while True:
        i = text.find("{{", i)
        if i < 0:
            return
        j = text.find("}}", i + 2)
        if j < 0:
            return
        yield i, text[i + 2:j].strip()
        i = j + 2


def _names(expression: str) -> list:
    """Extract dotted identifier names read in a Jinja expression in one pass."""
    names, current, quote, escaped = [], "", "", False
    for ch in expression:
        if quote:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == quote:
                quote = ""
        elif ch.isalnum() or ch in "_.":
            current += ch
            continue
        elif ch in "'\"":
            quote = ch
        if current:
            names.append(current)
            current = ""
    if current:
        names.append(current)
    return names


def _is_request_text(expression: str) -> bool:
    """True when expression reads a banner name or request query in any form."""
    return any(name.split(".", 1)[0] in _BANNER_NAMES
               or name.startswith("request.args")
               for name in _names(expression))


def _sites(roots=TEMPLATE_ROOTS, base=ATHENA) -> list:
    sites = []
    for root in roots:
        for path in sorted(root.rglob("*.html")):
            text = path.read_text(encoding="utf-8")
            rel = path.relative_to(base).as_posix()
            for offset, expression in _printed(text):
                if not _is_request_text(expression):
                    continue
                lt, gt = text.rfind("<", 0, offset), text.rfind(">", 0, offset)
                if lt > gt:
                    continue
                sites.append((rel, expression, text[lt:gt + 1]))
    return sites


def _classes(tag: str) -> list:
    if 'class="' not in tag:
        return []
    return tag.split('class="', 1)[1].split('"', 1)[0].split()


def test_the_sweep_finds_the_banners():
    """Ensure the sweep discovers existing banner sites (non-vacuity floor)."""
    sites = [s for s in _sites() if (s[0], s[1]) not in FIXED_SENTENCES]
    assert len(sites) >= 25, len(sites)
    assert {s[0] for s in sites} >= {
        "templates/tasks/_task_rows.html", "templates/tasks/detail.html",
        "templates/time_expenses/list.html", "templates/invoices/list.html",
        "templates/invoices/detail.html", "templates/trust/detail.html",
        "templates/reception/index.html"}


def _unwrapped(sites: list) -> list:
    unwrapped = []
    for rel, expression, tag in sites:
        if (rel, expression) in FIXED_SENTENCES:
            continue
        # Text sits directly inside its element (closing tags mean wrong element).
        assert not tag.startswith("</"), (rel, expression, tag)
        if UTILITY not in _classes(tag):
            unwrapped.append((rel, expression, tag[:90]))
    return unwrapped


def test_every_element_printing_request_text_wraps_anywhere():
    unwrapped = _unwrapped(_sites())
    assert unwrapped == []


_PLANTED_FORMS = (
    "{{ erreur }}", "{{ erreur|trim }}", "{{- erreur }}", "{{ erreur -}}",
    '{{ message or "" }}', "{{ erreur[:500] }}", '{{ "Erreur : " ~ erreur }}',
    "{{ (message) }}", "{{ request.args.get('message', '') }}",
)


def test_the_sweep_catches_every_form_of_a_planted_unwrapped_banner(
        tmp_path):
    """Ensure planted unwrapped banner forms are caught while plain strings are ignored."""
    root = tmp_path / "templates"
    root.mkdir()
    for i, form in enumerate(_PLANTED_FORMS):
        (root / ("banner%d.html" % i)).write_text(
            '<div role="alert" class="mb-4 text-red-700">%s</div>\n' % form,
            encoding="utf-8")
    (root / "fixed.html").write_text(
        "<p class=\"text-sm\">{{ 'erreur' }} {{ messages }} "
        "{{ erreur_code }}</p>\n", encoding="utf-8")
    flagged = {rel for rel, _expression, _tag in _unwrapped(
        _sites(roots=(root,), base=tmp_path))}
    assert flagged == {"templates/banner%d.html" % i
                       for i in range(len(_PLANTED_FORMS))}


def test_the_fixed_sentence_list_holds_only_live_entries():
    live = {(rel, expression) for rel, expression, _tag in _sites()}
    assert set(FIXED_SENTENCES) <= live, set(FIXED_SENTENCES) - live
