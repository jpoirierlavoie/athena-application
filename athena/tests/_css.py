"""Stdlib CSS, OKLab/WCAG colour math, and Jinja/Alpine class-list scanners for palette guards.
Uses single-pass scanners without regexes (CWE-1333)."""

import ast
import math
from dataclasses import dataclass, field
from itertools import product
from typing import Iterator


_BACKSLASH = "\\"


def _skip_quoted(text: str, i: int) -> int:
    quote = text[i]
    j = i + 1
    n = len(text)
    while j < n:
        c = text[j]
        if c == _BACKSLASH:
            j += 2
        elif c == quote:
            return j + 1
        else:
            j += 1
    raise ValueError(f"unterminated string at offset {i}")


def strip_comments(css: str) -> str:
    """Replace CSS comments with a single space while skipping quoted strings."""
    out = []
    start = 0
    i = 0
    n = len(css)
    while i < n:
        c = css[i]
        if c == _BACKSLASH:
            i += 2
        elif c in "\"'":
            i = _skip_quoted(css, i)
        elif c == "/" and css.startswith("*", i + 1):
            end = css.find("*/", i + 2)
            if end < 0:
                raise ValueError(f"unclosed comment at offset {i}")
            out.append(css[start:i])
            out.append(" ")
            i = start = end + 2
        else:
            i += 1
    out.append(css[start:])
    return "".join(out)


@dataclass
class Rule:
    """CSS prelude { declarations } block in document order (root block index is -1)."""

    prelude: str
    declarations: list = field(default_factory=list)
    children: list = field(default_factory=list)
    index: int = -1


def parse_css(css: str) -> Rule:
    """Parse CSS into a Rule tree in one pass, skipping strings, escapes, and parens."""
    css = strip_comments(css)
    root = Rule("")
    stack = [root]
    start = 0
    depth = 0
    count = 0
    i = 0
    n = len(css)
    while i < n:
        c = css[i]
        if c == _BACKSLASH:
            i += 2
            continue
        if c in "\"'":
            i = _skip_quoted(css, i)
            continue
        if c == "(":
            depth += 1
        elif c == ")":
            depth = max(0, depth - 1)
        elif c == "{":
            rule = Rule(css[start:i].strip(), index=count)
            count += 1
            stack[-1].children.append(rule)
            stack.append(rule)
            start = i + 1
            depth = 0
        elif c == "}":
            if len(stack) == 1:
                raise ValueError(f"unbalanced '}}' at offset {i}")
            tail = css[start:i].strip()
            if tail:
                stack[-1].declarations.append(tail)
            stack.pop()
            start = i + 1
            depth = 0
        elif c == ";" and depth == 0:
            statement = css[start:i].strip()
            if statement:
                stack[-1].declarations.append(statement)
            start = i + 1
        i += 1
    if len(stack) != 1:
        raise ValueError(f"unclosed '{{' after {stack[-1].prelude!r}")
    tail = css[start:].strip()
    if tail:
        root.declarations.append(tail)
    return root


def walk(rule: Rule, ancestors: tuple = ()) -> Iterator[tuple]:
    """Yield (ancestors, rule) in document order under rule."""
    for child in rule.children:
        yield ancestors, child
        yield from walk(child, ancestors + (child,))


def declaration_map(rule: Rule) -> dict:
    """Return {property: value} for a block's declarations (last declaration wins)."""
    out = {}
    for statement in rule.declarations:
        if statement.startswith("@"):
            continue
        name, sep, value = statement.partition(":")
        if sep:
            out[name.strip()] = value.strip()
    return out


def blank_strings(text: str) -> str:
    """Strip quoted string contents (keeping quotes) so filenames do not scan as colours."""
    out = []
    start = 0
    i = 0
    n = len(text)
    while i < n:
        c = text[i]
        if c == _BACKSLASH:
            i += 2
        elif c in "\"'":
            end = _skip_quoted(text, i)
            out.append(text[start:i + 1])
            out.append(c)
            i = start = end
        else:
            i += 1
    out.append(text[start:])
    return "".join(out)


def squash(text: str) -> str:
    return "".join(text.split())


def unquote(value: str) -> str:
    value = value.strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
        return value[1:-1]
    return value


def attribute_values(selector: str, attribute: str) -> list:
    """Return values assigned to [attribute=...] in a selector (None for bare presence)."""
    out = []
    needle = "[" + attribute
    i = selector.find(needle)
    while i >= 0:
        j = i + len(needle)
        end = selector.find("]", j)
        if end < 0:
            raise ValueError(f"unclosed attribute selector in {selector!r}")
        rest = selector[j:end].strip()
        if not rest:
            out.append(None)
        elif rest.startswith("="):
            out.append(unquote(rest[1:]))
        i = selector.find(needle, end)
    return out


def var_references(text: str, prefix: str = "--") -> list:
    out = []
    i = text.find("var(")
    while i >= 0:
        j = i + 4
        while j < len(text) and text[j].isspace():
            j += 1
        k = j
        while k < len(text) and text[k] not in ",) \t\r\n":
            k += 1
        name = text[j:k]
        if name.startswith(prefix):
            out.append(name)
        i = text.find("var(", k)
    return out


def _is_identifier_char(c: str) -> bool:
    return c.isalnum() or c in "-_"


def property_var_references(text: str, prefix: str = "--") -> list:
    """Yield (property, var_name) for var(...) references matching prefix in one pass."""
    out = []
    current = ""
    i = 0
    n = len(text)
    while i < n:
        if text.startswith("var(", i) and not (
                i and _is_identifier_char(text[i - 1])):
            j = i + 4
            while j < n and text[j].isspace():
                j += 1
            k = j
            while k < n and text[k] not in ",) \t\r\n":
                k += 1
            if text[j:k].startswith(prefix):
                out.append((current, text[j:k]))
            i = k
        elif _is_identifier_char(text[i]):
            j = i + 1
            while j < n and _is_identifier_char(text[j]):
                j += 1
            k = j
            while k < n and text[k].isspace():
                k += 1
            if k < n and text[k] == ":":
                current = text[i:j].lower()
            i = j
        else:
            i += 1
    return out


def unescape_identifier(text: str) -> str:
    """Resolve CSS backslash escapes in an identifier."""
    out = []
    i = 0
    while i < len(text):
        c = text[i]
        if c == _BACKSLASH and i + 1 < len(text):
            out.append(text[i + 1])
            i += 2
        else:
            out.append(c)
            i += 1
    return "".join(out)


def class_names_in_selector(selector: str) -> list:
    out = []
    i = 0
    n = len(selector)
    while i < n:
        c = selector[i]
        if c == _BACKSLASH:
            i += 2
            continue
        if c in "\"'":
            i = _skip_quoted(selector, i)
            continue
        if c == ".":
            j = i + 1
            while j < n:
                d = selector[j]
                if d == _BACKSLASH:
                    j += 2
                elif d.isalnum() or d in "-_" or ord(d) > 127:
                    j += 1
                else:
                    break
            if j > i + 1:
                out.append(unescape_identifier(selector[i + 1:j]))
            i = j
            continue
        i += 1
    return out


# Linear sRGB is clipped to [0, 1] before WCAG luminance; dark tokens stay
# inside sRGB gamut so contrast stays uniform across sRGB and P3 displays.

_SRGB_TO_LMS = (
    (0.4122214708, 0.5363325363, 0.0514459929),
    (0.2119034982, 0.6806995451, 0.1073969566),
    (0.0883024619, 0.2817188376, 0.6299787005),
)
_LMS_TO_OKLAB = (
    (0.2104542553, 0.7936177850, -0.0040720468),
    (1.9779984951, -2.4285922050, 0.4505937099),
    (0.0259040371, 0.7827717662, -0.8086757660),
)
_OKLAB_TO_LMS = (
    (1.0, 0.3963377774, 0.2158037573),
    (1.0, -0.1055613458, -0.0638541728),
    (1.0, -0.0894841775, -1.2914855480),
)
_LMS_TO_SRGB = (
    (4.0767416621, -3.3077115913, 0.2309699292),
    (-1.2684380046, 2.6097574011, -0.3413193965),
    (-0.0041960863, -0.7034186147, 1.7076147010),
)


def _mul(matrix, vector) -> tuple:
    return tuple(sum(m * v for m, v in zip(row, vector)) for row in matrix)


def _cbrt(x: float) -> float:
    return math.copysign(abs(x) ** (1.0 / 3.0), x)


def oklch_to_oklab(lightness: float, chroma: float, hue: float) -> tuple:
    h = math.radians(hue)
    return (lightness, chroma * math.cos(h), chroma * math.sin(h))


def oklab_to_linear_srgb(lab) -> tuple:
    lms = tuple(v ** 3 for v in _mul(_OKLAB_TO_LMS, lab))
    return _mul(_LMS_TO_SRGB, lms)


def linear_srgb_to_oklab(rgb) -> tuple:
    lms = tuple(_cbrt(v) for v in _mul(_SRGB_TO_LMS, rgb))
    return _mul(_LMS_TO_OKLAB, lms)


def srgb_to_linear(v: float) -> float:
    return v / 12.92 if v <= 0.04045 else ((v + 0.055) / 1.055) ** 2.4


def linear_to_srgb(v: float) -> float:
    return v * 12.92 if v <= 0.0031308 else 1.055 * v ** (1 / 2.4) - 0.055


def _clip(v: float) -> float:
    return min(1.0, max(0.0, v))


def hex_to_oklab(text: str) -> tuple:
    """Convert opaque #hex (#rgb/#rgba/#rrggbb/#rrggbbaa) to OKLab; alpha < 1 raises."""
    digits = text.strip().lstrip("#")
    if len(digits) in (3, 4):
        digits = "".join(d * 2 for d in digits)
    if len(digits) not in (6, 8) or any(
            d not in "0123456789abcdefABCDEF" for d in digits):
        raise ValueError(f"not a hex colour: {text!r}")
    if len(digits) == 8 and digits[6:].lower() != "ff":
        raise ValueError(f"translucent colour: {text!r}")
    channels = [int(digits[k:k + 2], 16) / 255 for k in (0, 2, 4)]
    return linear_srgb_to_oklab([srgb_to_linear(c) for c in channels])


def oklab_to_hex(lab) -> str:
    """Convert OKLab to #rrggbb (clipped to [0, 1] linear sRGB)."""
    rgb = oklab_to_linear_srgb(lab)
    return "#" + "".join(
        f"{round(linear_to_srgb(_clip(c)) * 255):02x}" for c in rgb)


def hex_channels(text: str) -> tuple:
    digits = text.strip().lstrip("#")
    if len(digits) in (3, 4):
        digits = "".join(d * 2 for d in digits)
    if len(digits) not in (6, 8):
        raise ValueError(f"not a hex colour: {text!r}")
    return tuple(int(digits[k:k + 2], 16) for k in (0, 2, 4))


def _css_number(token: str, percent_scale: float) -> float:
    token = token.strip().lower()
    if token == "none":
        return 0.0
    if token.endswith("%"):
        return float(token[:-1]) / 100 * percent_scale
    if token.endswith("deg"):
        return float(token[:-3])
    return float(token)


_NAMED = {"white": "#fff", "black": "#000"}


def parse_color(text: str) -> tuple:
    """Parse opaque hex, oklch(), oklab(), white, or black to OKLab."""
    value = text.strip().lower()
    if value in _NAMED:
        value = _NAMED[value]
    if value.startswith("#"):
        return hex_to_oklab(value)
    for name in ("oklch(", "oklab("):
        if value.startswith(name) and value.endswith(")"):
            body, _, alpha = value[len(name):-1].partition("/")
            if alpha.strip() and _css_number(alpha, 1.0) < 1.0:
                raise ValueError(f"translucent colour: {text!r}")
            parts = body.replace(",", " ").split()
            if len(parts) != 3:
                raise ValueError(f"not a colour: {text!r}")
            lightness = _css_number(parts[0], 1.0)
            if name == "oklch(":
                return oklch_to_oklab(lightness, _css_number(parts[1], 0.4),
                                      _css_number(parts[2], 1.0))
            return (lightness, _css_number(parts[1], 0.4),
                    _css_number(parts[2], 0.4))
    raise ValueError(f"not a colour this helper reads: {text!r}")


def relative_luminance(lab) -> float:
    """WCAG 2 relative luminance of OKLab clipped to sRGB [0, 1]."""
    r, g, b = (_clip(c) for c in oklab_to_linear_srgb(lab))
    return 0.2126 * r + 0.7152 * g + 0.0722 * b


def contrast(lab1, lab2) -> float:
    y1, y2 = sorted((relative_luminance(lab1), relative_luminance(lab2)),
                    reverse=True)
    return (y1 + 0.05) / (y2 + 0.05)


def delta_e_ok(lab1, lab2) -> float:
    return math.dist(lab1, lab2)


def in_srgb_gamut(lab, tolerance: float = 1e-3) -> bool:
    """True if all linear sRGB channels lie in [0, 1] within tolerance."""
    return all(-tolerance <= c <= 1 + tolerance
               for c in oklab_to_linear_srgb(lab))


COLOR_FUNCTIONS = ("rgb(", "rgba(", "hsl(", "hsla(", "hwb(", "lab(",
                   "lch(", "oklab(", "oklch(", "color(")


def color_literals(text: str, functions=COLOR_FUNCTIONS) -> list:
    """Return hex and colour-function literals in text (named keywords handled separately)."""
    lowered = text.lower()
    found = []
    i = lowered.find("#")
    while i >= 0:
        j = i + 1
        while j < len(lowered) and lowered[j] in "0123456789abcdef":
            j += 1
        boundary = j >= len(lowered) or not (
            lowered[j].isalnum() or lowered[j] in "_-")
        if j - i - 1 in (3, 4, 6, 8) and boundary:
            found.append(text[i:j])
        i = lowered.find("#", j)
    for name in functions:
        i = lowered.find(name)
        while i >= 0:
            before = lowered[i - 1] if i else " "
            if not (before.isalnum() or before in "-_"):
                found.append(text[i:i + len(name)])
            i = lowered.find(name, i + len(name))
    return found


# CSS Color 4 named colours excluding transparent and currentcolor.
NAMED_COLORS = frozenset((
    "aliceblue antiquewhite aqua aquamarine azure beige bisque black "
    "blanchedalmond blue blueviolet brown burlywood cadetblue chartreuse "
    "chocolate coral cornflowerblue cornsilk crimson cyan darkblue "
    "darkcyan darkgoldenrod darkgray darkgreen darkgrey darkkhaki "
    "darkmagenta darkolivegreen darkorange darkorchid darkred darksalmon "
    "darkseagreen darkslateblue darkslategray darkslategrey darkturquoise "
    "darkviolet deeppink deepskyblue dimgray dimgrey dodgerblue firebrick "
    "floralwhite forestgreen fuchsia gainsboro ghostwhite gold goldenrod "
    "gray green greenyellow grey honeydew hotpink indianred indigo ivory "
    "khaki lavender lavenderblush lawngreen lemonchiffon lightblue "
    "lightcoral lightcyan lightgoldenrodyellow lightgray lightgreen "
    "lightgrey lightpink lightsalmon lightseagreen lightskyblue "
    "lightslategray lightslategrey lightsteelblue lightyellow lime "
    "limegreen linen magenta maroon mediumaquamarine mediumblue "
    "mediumorchid mediumpurple mediumseagreen mediumslateblue "
    "mediumspringgreen mediumturquoise mediumvioletred midnightblue "
    "mintcream mistyrose moccasin navajowhite navy oldlace olive "
    "olivedrab orange orangered orchid palegoldenrod palegreen "
    "paleturquoise palevioletred papayawhip peachpuff peru pink plum "
    "powderblue purple rebeccapurple red rosybrown royalblue saddlebrown "
    "salmon sandybrown seagreen seashell sienna silver skyblue slateblue "
    "slategray slategrey snow springgreen steelblue tan teal thistle "
    "tomato turquoise violet wheat white whitesmoke yellow yellowgreen"
).split())


def named_colors(text: str) -> list:
    """Return CSS named colour keywords appearing as whole identifiers."""
    found = []
    i = 0
    n = len(text)
    while i < n:
        if _is_identifier_char(text[i]):
            j = i + 1
            while j < n and _is_identifier_char(text[j]):
                j += 1
            if text[i:j].lower() in NAMED_COLORS:
                found.append(text[i:j])
            i = j
        else:
            i += 1
    return found



def strip_jinja_comments(text: str) -> str:
    """Strip Jinja {# ... #} comments while preserving newlines for line numbering."""
    out = []
    start = 0
    i = text.find("{#")
    while i >= 0:
        end = text.find("#}", i + 2)
        if end < 0:
            raise ValueError(f"unclosed Jinja comment at offset {i}")
        out.append(text[start:i])
        out.append("\n" * text.count("\n", i, end + 2))
        start = end + 2
        i = text.find("{#", start)
    out.append(text[start:])
    return "".join(out)


def _is_jinja_open(text: str, i: int) -> bool:
    return text.startswith("{{", i) or text.startswith("{%", i)


def jinja_end(text: str, i: int) -> int:
    close = "}}" if text[i + 1] == "{" else "%}"
    j = i + 2
    n = len(text)
    while j < n:
        c = text[j]
        if c in "\"'":
            j = _skip_quoted(text, j)
        elif c == close[0] and text.startswith(close, j):
            return j + 2
        else:
            j += 1
    raise ValueError(f"unclosed Jinja block at offset {i}")


def string_literals(code: str) -> list:
    """Return quoted string literal contents from Jinja, JS, or Python expressions."""
    out = []
    i = 0
    n = len(code)
    while i < n:
        c = code[i]
        if c in "\"'`":
            end = _skip_quoted(code, i)
            body = code[i + 1:end - 1]
            if c == "`":
                body = _blank_template_parts(body)
            out.append(_unescape(body))
            i = end
        else:
            i += 1
    return out


def _blank_template_parts(body: str) -> str:
    out = []
    start = 0
    i = body.find("${")
    while i >= 0:
        end = body.find("}", i)
        if end < 0:
            break
        out.append(body[start:i])
        out.append(" ")
        start = end + 1
        i = body.find("${", start)
    out.append(body[start:])
    return "".join(out)


def _unescape(body: str) -> str:
    out = []
    i = 0
    while i < len(body):
        if body[i] == _BACKSLASH and i + 1 < len(body):
            out.append(body[i + 1])
            i += 2
        else:
            out.append(body[i])
            i += 1
    return "".join(out)


def identifiers(code: str) -> set:
    names = set()
    i = 0
    n = len(code)
    while i < n:
        c = code[i]
        if c in "\"'`":
            i = _skip_quoted(code, i)
        elif c.isalpha() or c == "_":
            j = i + 1
            while j < n and (code[j].isalnum() or code[j] == "_"):
                j += 1
            names.add(code[i:j])
            i = j
        elif c.isdigit():
            j = i + 1
            while j < n and (code[j].isalnum() or code[j] in "._"):
                j += 1
            i = j
        else:
            i += 1
    return names


@dataclass
class Tag:
    """HTML start tag with lower-cased name, ordered (attr, value) pairs, and 1-based line."""

    name: str
    attrs: list
    line: int

    def values(self, *names) -> list:
        return [v for k, v in self.attrs if k in names and v is not None]


@dataclass
class Markup:
    """Parsed start tags, outside-tag Jinja blocks, and raw <script>/<style> bodies."""

    tags: list
    jinja: list
    raw: dict


def _quoted_value_end(text: str, j: int, quote: str) -> int:
    q = text.find(quote, j)
    while True:
        if q < 0:
            raise ValueError(f"unterminated attribute value at offset {j}")
        b = text.find("{", j, q)
        while b >= 0 and not _is_jinja_open(text, b):
            b = text.find("{", b + 1, q)
        if b < 0:
            return q
        j = jinja_end(text, b)
        if j > q:
            q = text.find(quote, j)


def _parse_tag(text: str, p: int, line: int) -> tuple:
    n = len(text)
    k = p + 1
    while k < n and (text[k].isalnum() or text[k] in "-:"):
        k += 1
    name = text[p + 1:k].lower()
    attrs = []
    while True:
        while k < n and text[k].isspace():
            k += 1
        if k >= n:
            raise ValueError(f"unterminated <{name}> tag at line {line}")
        c = text[k]
        if c == ">":
            return Tag(name, attrs, line), k + 1
        if text.startswith("/>", k):
            return Tag(name, attrs, line), k + 2
        if _is_jinja_open(text, k):
            k = jinja_end(text, k)
            continue
        s = k
        while k < n:
            d = text[k]
            if d.isspace() or d in "=>" or text.startswith("/>", k) \
                    or (d == "{" and _is_jinja_open(text, k)):
                break
            k += 1
        attr = text[s:k].lower()
        if not attr:
            k += 1
            continue
        t = k
        while t < n and text[t].isspace():
            t += 1
        if t >= n or text[t] != "=":
            attrs.append((attr, None))
            continue
        t += 1
        while t < n and text[t].isspace():
            t += 1
        if t < n and text[t] in "\"'":
            end = _quoted_value_end(text, t + 1, text[t])
            attrs.append((attr, text[t + 1:end]))
            k = end + 1
        else:
            j = t
            while j < n and not text[j].isspace() and text[j] != ">":
                j = jinja_end(text, j) if _is_jinja_open(text, j) else j + 1
            attrs.append((attr, text[t:j]))
            k = j


def scan_markup(text: str) -> Markup:
    """Parse Jinja/HTML markup into start tags, Jinja blocks, and raw script/style bodies."""
    text = strip_jinja_comments(text)
    tags, jinja = [], []
    raw = {"script": [], "style": []}
    n = len(text)
    i = 0
    line = 1
    counted = 0
    next_lt = text.find("<")
    next_brace = text.find("{")
    while True:
        if 0 <= next_lt < i:
            next_lt = text.find("<", i)
        if 0 <= next_brace < i:
            next_brace = text.find("{", i)
        candidates = [p for p in (next_lt, next_brace) if p >= 0]
        if not candidates:
            break
        p = min(candidates)
        if p == next_brace:
            if _is_jinja_open(text, p):
                end = jinja_end(text, p)
                jinja.append(text[p:end])
                i = end
            else:
                i = p + 1
            continue
        line += text.count("\n", counted, p)
        counted = p
        if text.startswith("<!--", p):
            end = text.find("-->", p + 4)
            i = n if end < 0 else end + 3
            continue
        following = text[p + 1:p + 2]
        if following in ("/", "!"):
            end = text.find(">", p)
            i = n if end < 0 else end + 1
            continue
        if not following.isalpha():
            i = p + 1
            continue
        tag, i = _parse_tag(text, p, line)
        tags.append(tag)
        if tag.name in raw:
            close = text.find("</" + tag.name, i)
            if close < 0:
                raise ValueError(f"unclosed <{tag.name}> at line {line}")
            raw[tag.name].append(text[i:close])
            i = close
    return Markup(tags, jinja, raw)


def jinja_segments(value: str) -> list:
    """Split an attribute value into ('text'|'expr'|'stmt', content) segments."""
    out = []
    start = 0
    i = value.find("{")
    while i >= 0:
        if _is_jinja_open(value, i):
            if i > start:
                out.append(("text", value[start:i]))
            end = jinja_end(value, i)
            kind = "expr" if value[i + 1] == "{" else "stmt"
            out.append((kind, value[i + 2:end - 2].strip("-+ \t\r\n")))
            start = end
            i = value.find("{", start)
        else:
            i = value.find("{", i + 1)
    if start < len(value):
        out.append(("text", value[start:]))
    return out


def jinja_set_values(blocks) -> dict:
    """Map {% set name = ... %} variable names to their string literals."""
    out = {}
    for block in blocks:
        if not block.startswith("{%"):
            continue
        body = block[2:-2].strip("-+ \t\r\n")
        if not body.startswith("set ") and not body.startswith("set\t"):
            continue
        target, sep, expr = body[4:].partition("=")
        name = target.strip()
        if not sep or not name.isidentifier():
            continue
        out.setdefault(name, []).extend(string_literals(expr))
    return out


def _word(code: str, word: str) -> bool:
    return word in identifiers(code)


def expression_alternatives(expr: str, names: dict) -> tuple:
    """Return (alternatives, always) for a Jinja class expression."""
    alternatives = list(string_literals(expr))
    for name in sorted(identifiers(expr) & set(names)):
        alternatives.extend(names[name])
    conditional = _word(expr, "if")
    if conditional and not _word(expr, "else"):
        alternatives.append("")
    if not alternatives:
        return [""], True
    return alternatives, (len(alternatives) == 1 and not conditional)


def _branch_alternatives(segments: list, names: dict, cap: int) -> list:
    """Return all class strings produced across nested Jinja branches, capped at cap."""
    combos = [""]
    i = 0
    while i < len(segments):
        kind, body = segments[i]
        if kind == "text":
            options = [body]
            i += 1
        elif kind == "expr":
            options = expression_alternatives(body, names)[0]
            i += 1
        else:
            keyword = (body.split() or [""])[0]
            if keyword != "if":
                i += 1
                continue
            options, i = _if_chain(segments, i, names, cap)
        combos = [c + " " + o for c, o in product(combos, options)]
        if len(combos) > cap:
            raise ValueError(f"more than {cap} class combinations")
    return combos


def _if_chain(segments: list, i: int, names: dict, cap: int) -> tuple:
    branches = [[]]
    has_else = False
    depth = 0
    i += 1
    while i < len(segments):
        kind, body = segments[i]
        keyword = (body.split() or [""])[0] if kind == "stmt" else ""
        if keyword == "if":
            depth += 1
        elif keyword == "endif":
            if depth == 0:
                break
            depth -= 1
        elif keyword in ("elif", "else") and depth == 0:
            has_else = has_else or keyword == "else"
            branches.append([])
            i += 1
            continue
        branches[-1].append(segments[i])
        i += 1
    else:
        raise ValueError("{% if %} without {% endif %} in a class attribute")
    options = []
    for branch in branches:
        options.extend(_branch_alternatives(branch, names, cap))
    if not has_else:
        options.append("")
    return options, i + 1


def class_value_sets(value: str, names: dict, cap: int = 64) -> tuple:
    """Return (static, dynamic_groups) for a class attribute value."""
    static = []
    groups = []
    segments = jinja_segments(value)
    i = 0
    while i < len(segments):
        kind, body = segments[i]
        if kind == "text":
            static.append(body)
            i += 1
        elif kind == "expr":
            alternatives, always = expression_alternatives(body, names)
            if always:
                static.append(alternatives[0])
            else:
                groups.append(alternatives)
            i += 1
        else:
            keyword = (body.split() or [""])[0]
            if keyword == "if":
                options, i = _if_chain(segments, i, names, cap)
                groups.append(options)
            else:
                i += 1
    return " ".join(static), groups


def alpine_class_literals(value: str, names: dict) -> list:
    """Return class literals from an Alpine :class expression."""
    out = []
    for literal in string_literals(value):
        static, groups = class_value_sets(literal, names)
        out.append(static)
        for group in groups:
            out.extend(static + " " + alt for alt in group)
    return out


def fragment_attribute_values(text: str, attribute: str = "class") -> list:
    """Extract attribute="..." values from Python HTML-fragment strings."""
    out = []
    for quote in "\"'":
        needle = attribute + "=" + quote
        i = text.find(needle)
        while i >= 0:
            before = text[i - 1] if i else " "
            start = i + len(needle)
            end = text.find(quote, start)
            if end < 0:
                end = len(text)
            if not (before.isalnum() or before in "-_:@."):
                out.append(text[start:end])
            i = text.find(needle, end)
    return out


def python_strings(source: str) -> list:
    """Extract string constants from a Python file via ast without importing it."""
    tree = ast.parse(source)
    parts = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.JoinedStr):
            parts.update(id(v) for v in node.values)
    out = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            if id(node) not in parts:
                out.append(node.value)
        elif isinstance(node, ast.JoinedStr):
            out.append("".join(
                v.value if isinstance(v, ast.Constant) else " "
                for v in node.values))
    return out


# Treat non-class ASCII punctuation, French typographic punctuation, and NBSP as separators.
_TOKEN_SEPARATORS = str.maketrans({
    c: " " for c in (
        [chr(k) for k in range(128)
         if not (chr(k).isalnum() or chr(k) in "-:/[]_!#%")]
        + [chr(k) for k in (0xA0, 0xAB, 0xBB, 0x2013, 0x2014, 0x2019,
                            0x201C, 0x201D, 0x2026, 0x202F)]
    )
})


def class_tokens(text: str) -> list:
    """Split text into Tailwind class-like tokens."""
    return text.translate(_TOKEN_SEPARATORS).split()


def split_variants(token: str) -> tuple:
    """Return (variants, utility) for a class token, dropping any leading '!'."""
    parts = token.split(":")
    return tuple(parts[:-1]), parts[-1].strip("!")
