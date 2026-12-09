"""Ensure Alpine directives never open with statement keywords (var, for, return, etc.),
which Alpine 3 fails to compile as expressions."""

import pathlib
import re

import pytest

_ATHENA = pathlib.Path(__file__).resolve().parent.parent.parent
_ROOTS = (_ATHENA / "templates", _ATHENA / "client" / "templates")
_JINJA_COMMENT = re.compile(r"\{#.*?#\}", re.S)
_DIRECTIVE = re.compile(
    r"""(?<![\w:-])(x-[\w:.-]+|@[A-Za-z][\w.:-]*|:[A-Za-z][\w.:-]*)"""
    r"""\s*=\s*(["'])(.*?)\2""",
    re.S)
_STATEMENT = re.compile(
    r"\s*(var|for|while|do|try|switch|return|throw|with|break|continue)\b")


def statement_led_directives(text: str) -> list[str]:
    """Return statement-led Alpine directive expressions (ignoring Jinja comments)."""
    text = _JINJA_COMMENT.sub("", text)
    return [f"{m.group(1)}={m.group(3)[:60]!r}" for m in _DIRECTIVE.finditer(text)
            if _STATEMENT.match(m.group(3))]


@pytest.mark.parametrize("snippet, caught", [
    ('<div x-init="var a = 1">', True),
    ("<div @click='return x'>", True),
    ('<select x-on:change.debounce="\n  for (;;) {}">', True),
    ('<div :class="var x">', True),
    ('<div x-init="let a = 1">', False),
    ('<div x-init="const a = 1; var b = 2">', False),
    ('<div @click="if (x) { y() }">', False),
    # Only an opening statement fails; later statements in the expression compile.
    ('<div @click="doThing(); var z = 1">', False),
    ('{# @click="var x" #}<div>', False),
    ('<div @click="variable = 1">', False),
    ('<svg xmlns:xlink="var">', False),
])
def test_the_sweep_catches_a_statement_led_expression(snippet, caught):
    assert bool(statement_led_directives(snippet)) is caught


def test_no_template_opens_an_alpine_expression_with_a_statement():
    found = []
    scanned = 0
    for root in _ROOTS:
        for path in sorted(root.rglob("*.html")):
            scanned += 1
            for hit in statement_led_directives(path.read_text(encoding="utf-8")):
                found.append(f"{path.relative_to(_ATHENA).as_posix()}: {hit}")
    assert scanned > 50
    assert found == []
