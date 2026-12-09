"""Ensure templates never search under this.$el (querySelector/All); Alpine 3 binds $el
to the event element rather than the component root, so use $refs or $root."""

import pathlib
import re

from tests.ops.test_template_inline_scripts import _without_jinja_comments

ATHENA = pathlib.Path(__file__).resolve().parent.parent.parent
_TEMPLATE_ROOTS = (ATHENA / "templates", ATHENA / "client" / "templates")
_TRAP = re.compile(r"this\.\$el\.querySelector")   # matches querySelectorAll too


def trap_lines(text: str) -> list[int]:
    """Return 1-based line numbers searching under this.$el (ignoring Jinja comments)."""
    code, _comments = _without_jinja_comments(text)
    return [n for n, line in enumerate(code.splitlines(), 1)
            if _TRAP.search(line)]


def test_no_component_method_searches_under_this_el():
    offenders = []
    for root in _TEMPLATE_ROOTS:
        for path in sorted(root.rglob("*.html")):
            for n in trap_lines(path.read_text(encoding="utf-8")):
                offenders.append(f"{path.relative_to(ATHENA).as_posix()}:{n}")
    assert not offenders, offenders


def test_the_sweep_catches_the_line_that_broke_the_receipts():
    planted = ("champ(nom) { var el = this.$el.querySelector('[name=' + "
               "JSON.stringify(nom) + ']'); return el ? el.value : ''; },")
    assert trap_lines(planted) == [1]
    assert trap_lines("x\nvar all = this.$el.querySelectorAll('input');") == [2]
    assert trap_lines("'X-CSRFToken': this.$refs.csrf.value") == []
    assert trap_lines("const el = this.$root.querySelector('[name=\"x\"]');") == []
    assert trap_lines("{# jamais this.$el.querySelector #}\nok") == []
