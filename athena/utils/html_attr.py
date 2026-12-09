"""``jsattr`` Jinja filter: format a value as a JS string literal in a double-quoted HTML attribute.

Used in Alpine ``x-data`` blocks where ``'unsafe-eval'`` is enabled and raw
apostrophes or hostile text would otherwise break out of the JS string. Encodes
via ``json.dumps`` then ``markupsafe.escape`` so the browser decodes entities into
the exact JSON string before Alpine evaluates it, returning ``Markup`` to avoid
double-escaping. Pure (`json` + `markupsafe`); tests assert against this exact
function rather than stub filters.
"""

from __future__ import annotations

import json

from markupsafe import Markup, escape


def jsattr(value: object) -> Markup:
    """*value* (as ``str``) as a JS string literal, escaped for a
    double-quoted HTML attribute."""
    return escape(json.dumps(str(value), ensure_ascii=False))
