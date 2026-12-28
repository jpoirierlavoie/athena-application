"""Verify jsattr escaping for Alpine x-data and Markup.format equivalence for ms()."""

from __future__ import annotations

import html
import json
import os
import re
import sys
from html.parser import HTMLParser
from pathlib import Path

import pytest
from jinja2 import Environment
from markupsafe import Markup, escape

ATHENA_DIR = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if ATHENA_DIR not in sys.path:
    sys.path.insert(0, ATHENA_DIR)

from utils.html_attr import jsattr  # noqa: E402
from utils.icons import ms  # noqa: E402

HOSTILE = [
    "Succession de L'Heureux",
    'un « " » au milieu',
    "x');alert(1);('",
    '"; alert(1); "',
    "</div><script>alert(1)</script>",
    "&amp; déjà une entité",
    "a\\b",
    "ligne\nsuivante",
    "séparateur de ligne",
    "",
    None,
    42,
]


class _Attrs(HTMLParser):
    """HTMLParser collecting decoded attributes."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.attrs: dict[str, str] = {}

    def handle_starttag(self, tag, attrs):
        self.attrs.update({k: v for k, v in attrs if v is not None})


def _render(value) -> str:
    env = Environment(autoescape=True)
    env.filters["jsattr"] = jsattr
    return env.from_string(
        '<div x-data="{ v: {{ value|jsattr }} }"></div>'
    ).render(value=value)


@pytest.mark.parametrize("value", HOSTILE)
def test_alpine_reads_exactly_the_json_of_the_value(value):
    parser = _Attrs()
    parser.feed(_render(value))
    expression = parser.attrs["x-data"]
    assert expression.startswith("{ v: ") and expression.endswith(" }")
    literal = expression[len("{ v: "):-len(" }")]
    assert json.loads(literal) == str(value)


@pytest.mark.parametrize("value", HOSTILE)
def test_nothing_can_leave_the_attribute(value):
    out = str(jsattr(value))
    assert not set(out) & set("\"'<>")
    assert html.unescape(out) == json.dumps(str(value), ensure_ascii=False)


def test_the_filter_returns_markup_so_autoescape_never_escapes_twice():
    assert isinstance(jsattr("x"), Markup)
    rendered = _render("L'Heureux & fils")
    assert "&amp;amp;" not in rendered and "&amp;#" not in rendered
    assert "&#34;L&#39;Heureux &amp; fils&#34;" in rendered


def test_main_registers_this_filter_and_no_copy():
    source = Path(ATHENA_DIR, "main.py").read_text(encoding="utf-8")
    assert "from utils.html_attr import jsattr" in source
    assert 'filters["jsattr"] = jsattr' in source
    assert "def _jsattr" not in source


def _old_ms(name, size=20, classes="", fill=False):
    """Reference implementation of utils.icons.ms that Markup.format must match byte for byte."""
    cls = f"ms ms-{size}"
    if fill:
        cls += " ms-fill"
    if classes:
        cls += f" {classes}"
    return (f'<span class="{escape(cls)}" aria-hidden="true" '
            f'translate="no">{escape(name)}</span>')


@pytest.mark.parametrize("kwargs", [
    {"name": "delete"},
    {"name": "delete", "size": 16, "classes": "text-red-600"},
    {"name": "bookmark", "fill": True},
    {"name": "settings", "classes": 'a" onmouseover="alert(1)'},
    {"name": "delete", "classes": "<b>&'"},
])
def test_ms_is_byte_identical_to_the_hand_escaped_version(kwargs):
    out = ms(**kwargs)
    assert isinstance(out, Markup)
    assert str(out) == _old_ms(**kwargs)


_JINJA_COMMENT_RE = re.compile(r"\{#.*?#\}", re.S)
_UNESCAPED_TOJSON_ATTR_RE = re.compile(
    r'([a-zA-Z0-9_:@.-]+)\s*=\s*"([^"]*\{\{[^"]*tojson[^"]*)"', re.S
)


class _ScriptBodySpanFinder(HTMLParser):
    """Locate character spans of `<script>` body data using stdlib HTMLParser."""

    def __init__(self, line_starts: list[int]) -> None:
        super().__init__(convert_charrefs=False)
        self._line_starts = line_starts
        self._in_script = False
        self.spans: list[tuple[int, int]] = []

    def handle_starttag(self, tag: str, attrs) -> None:
        if tag.lower() == "script":
            self._in_script = True

    def handle_startendtag(self, tag: str, attrs) -> None:
        if tag.lower() == "script":
            self._in_script = False

    def handle_endtag(self, tag: str) -> None:
        if tag.lower() == "script":
            self._in_script = False

    def handle_data(self, data: str) -> None:
        if self._in_script and data:
            lineno, col = self.getpos()
            start = self._line_starts[lineno - 1] + col
            self.spans.append((start, start + len(data)))


def _blank_script_bodies(source: str) -> str:
    """Remove text inside `<script>...</script>` elements without HTML regexes."""
    line_starts = [0]
    for line in source.splitlines(keepends=True):
        line_starts.append(line_starts[-1] + len(line))
    finder = _ScriptBodySpanFinder(line_starts)
    finder.feed(source)
    finder.close()
    if not finder.spans:
        return source
    out: list[str] = []
    pos = 0
    for start, end in finder.spans:
        if start > pos:
            out.append(source[pos:start])
        pos = max(pos, end)
    out.append(source[pos:])
    return "".join(out)


def _find_unescaped_tojson_attrs(source: str) -> list[str]:
    """Return attribute names whose double-quoted Jinja value uses raw ``tojson``."""
    scrubbed = _blank_script_bodies(source)
    scrubbed = _JINJA_COMMENT_RE.sub("", scrubbed)
    return [
        m.group(1)
        for m in _UNESCAPED_TOJSON_ATTR_RE.finditer(scrubbed)
        if "forceescape" not in m.group(2)
    ]


def test_template_guard_catches_raw_tojson_in_double_quoted_attributes():
    assert _find_unescaped_tojson_attrs(
        '<div x-data="{ lang: {{ x | tojson }} }"></div>'
    ) == ["x-data"]
    assert _find_unescaped_tojson_attrs(
        '<div x-data="{ lang: {{ x | jsattr }} }"></div>'
    ) == []
    assert _find_unescaped_tojson_attrs(
        '<div x-data="{ lang: {{ x | tojson | forceescape }} }"></div>'
    ) == []
    assert _find_unescaped_tojson_attrs(
        "<div data-x='{{ x | tojson }}'></div>"
    ) == []
    assert _find_unescaped_tojson_attrs(
        '<script type="application/json">{{ x | tojson }}</script>'
    ) == []
    assert _find_unescaped_tojson_attrs(
        '<script>var cfg = "{{ x | tojson }}";</script >'
    ) == []

    roots = (
        Path(ATHENA_DIR, "templates"),
        Path(ATHENA_DIR, "client", "templates"),
    )
    offenders: list[tuple[str, list[str]]] = []
    for root in roots:
        for tpl in sorted(root.rglob("*.html")):
            hits = _find_unescaped_tojson_attrs(tpl.read_text(encoding="utf-8"))
            if hits:
                offenders.append((str(tpl.relative_to(ATHENA_DIR)), hits))
    assert offenders == [], (
        "Use |jsattr (or |tojson|forceescape) inside double-quoted HTML "
        f"attributes, never raw |tojson: {offenders}"
    )
