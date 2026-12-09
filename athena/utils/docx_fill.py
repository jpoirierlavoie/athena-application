"""Placeholder fill engine for ``.docx`` templates (pure stdlib).

Rewrites only target XML entries (``document.xml``, ``header*.xml``,
``footer*.xml``) directly inside the zip and copies every other entry
byte-identical (``python-docx``/``docxtpl`` round-trips rewrite package parts
and break multi-header/footer letterheads and embedded fonts).

Split-run placeholders (Word splitting typed text across ``<w:r>`` runs) are
detected at upload time (:func:`validate_template`).
"""

import io
import re
import zipfile
from dataclasses import dataclass, field

# {{name}} — French accents allowed, optional namespacing (dossier.titre),
# optional whitespace inside the braces.
PLACEHOLDER_RE = re.compile(r"\{\{\s*([A-Za-zÀ-ÿ0-9_.]+)\s*\}\}")

# An INNERMOST <w:p> paragraph element. Two deliberate deviations from a
# naive `<w:p\b[^>]*>.*?</w:p>` (regression-tested):
# 1. Self-closing blank paragraphs (`<w:p w:rsidR="..."/>` — Word's
#    standard serialization) must NOT match as an opening tag, or they get
#    swallowed into the following paragraph and cloned with it.
# 2. Paragraphs DO nest in OOXML via text boxes (<w:txbxContent> inside a
#    run), common in letterheads. The tempered body ((?!<w:p[\s/>]).)
#    refuses to cross another opening <w:p>, so the match always lands on
#    an innermost, balanced paragraph — cloning it never produces
#    unbalanced XML (which Word would refuse to open).
_PARAGRAPH_RE = re.compile(
    r"<w:p(?:\s[^>]*[^/])?>(?:(?!<w:p[\s/>]).)*?</w:p>", re.DOTALL
)

# Strips XML tags to expose visible text.  The body class excludes ``<`` (not
# just ``>``) so a run of unclosed ``<`` fails fast per position instead of
# re-scanning to end-of-string, keeping the substitution linear on adversarial
# .docx XML (CWE-1333).  Identical to ``<[^>]+>`` on well-formed XML, where a
# tag body never contains a literal ``<``.
_XML_TAG_RE = re.compile(r"<[^<>]*>")

# Fill targets inside the archive: main document + all headers/footers.
_TARGET_RE = re.compile(r"^word/(document|header\d*|footer\d*)\.xml$")

# Characters XML 1.0 forbids, which make Word report the file corrupt: C0
# controls except tab/newline/CR (handled separately), lone surrogates and the
# noncharacters U+FFFE and U+FFFF.
_CONTROL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff\ufffe\uffff]")

# Blank-line separator between block chunks (whitespace-only lines count —
# textarea input frequently carries stray spaces on empty lines).
_BLANK_LINE_RE = re.compile(r"\n\s*\n")

# ── Structural tokens (repeating table rows + conditional regions) ─────────
# Repeating rows use {{#region}}; conditionals use {{?cond}} ... {{/cond}}.
# Structural matching uses per-name patterns (_region_pattern / _cond_*);
# _ANY_TOKEN_RE also matches markers so split-run suspect scans catch them,
# while PLACEHOLDER_RE keeps the placeholder inventory strictly fillable.
_ANY_TOKEN_RE = re.compile(r"\{\{\s*([#?/]?[A-Za-zÀ-ÿ0-9_.]+)\s*\}\}")

# An INNERMOST <w:tr> table row (mirrors _PARAGRAPH_RE). Rows nest when a
# table sits inside a cell, so the tempered body ((?!<w:tr[\s/>]).) refuses
# to cross another opening <w:tr> — the match lands on a balanced innermost
# row, and cloning it never yields unbalanced XML. `<w:tr(?:\s…)?>` matches a
# row carrying rsid attributes; it never matches <w:trPr> (a letter, not
# whitespace or '>', follows `<w:tr`).
_TABLE_ROW_RE = re.compile(
    r"<w:tr(?:\s[^>]*)?>(?:(?!<w:tr[\s/>]).)*?</w:tr>", re.DOTALL
)

# Two directly-adjacent <w:tbl> are invalid in Word — it merges them into one
# table (or auto-inserts a separator paragraph = a visible blank line). After a
# conditional removes the paragraphs that used to sit between two tables, we
# insert a MINIMAL (~1pt line, 1pt font) empty paragraph so the tables stay
# distinct AND the visible gap all but disappears. Lookahead so 3+ adjacent
# tables all get separated; `<w:tbl[\s>]` never matches <w:tblPr>.
_ADJACENT_TABLES_RE = re.compile(r"</w:tbl>\s*(?=<w:tbl[\s>])")
_TABLE_SEPARATOR = (
    '<w:p><w:pPr><w:spacing w:before="0" w:after="0" w:line="20" '
    'w:lineRule="exact"/><w:rPr><w:sz w:val="2"/><w:szCs w:val="2"/></w:rPr>'
    "</w:pPr></w:p>"
)

# ── Run normalization (heal Word's run-splitting so placeholders match) ──
# Word fragments a typed placeholder across multiple <w:r> runs — proofing
# (spell/grammar) brackets it in <w:proofErr> markers that force run
# boundaries, tracked changes wrap edits in <w:ins>, and mid-word format or
# language changes split runs (notably at the dot in a namespaced name like
# {{dossier.defendeur}}, where the two halves get a different proofing/lang
# rPr). A fragmented {{champ}} then can't be matched. We heal it BEFORE
# matching with a byte-level pass (no python-docx round-trip): strip the
# proofing markers, then fold each maximal CHAIN of adjacent text runs (each
# holding one <w:t>), merging a neighbour into the accumulator when either
# they carry identical formatting — Word's own save-time optimization — OR
# joining them bridges a placeholder (see _bridges_placeholder), in which
# case formatting differences are ignored and the accumulator's rPr wins,
# because the whole {{name}} is replaced by a single value anyway. Runs
# holding anything else (<w:br/>, <w:tab/>, <w:drawing>, field codes…) never
# match the chain unit, so they end the chain and are left untouched; a
# bookmark or comment marker between two runs does the same (they are no
# longer adjacent) — a genuinely STRUCTURAL split thus stays unmerged and is
# still reported as a suspect. The output still opens without repair (merging
# adjacent text runs is a valid OOXML operation), and a run that is NOT
# merged is re-emitted byte-for-byte.
#
# LINEARITY INVARIANT (CWE-1333): none of the patterns below may contain `.`
# or `re.DOTALL` (unmatched `<w:proofErr>` or `<w:rPr>` would trigger quadratic/
# cubic backtracking on repetitive XML within MAX_SINGLE_XML_BYTES). Pinned by tests.

# `<w:proofErr>` is empty in OOXML (`CT_ProofErr`); `[^<]*` handles defensive
# open/close pairs without crossing markup.
_PROOF_ERR_RE = re.compile(
    r"<w:proofErr\b[^>]*/>|<w:proofErr\b[^>]*>[^<]*</w:proofErr>"
)
# Optional run properties, tempered against nested `<w:rPr>` (e.g. `<w:rPrChange>`
# tracked formatting changes stay unmerged and are flagged if they split a token).
_RUN_RPR = r"(?:<w:rPr>(?:(?!</?w:rPr[\s/>])[\s\S])*</w:rPr>)?"
# One text run: `<w:r [attrs]>[rPr]<w:t [attrs]>text</w:t></w:r>`. The text
# body is `[^<]*` — a <w:t> node never contains a raw '<' (it is escaped as
# &lt;) — which also stops a body from swallowing markup and coalescing runs
# across paragraph boundaries. The run open tag is `<w:r(?:\s…)?>` so runs
# carrying revision attributes (`<w:r w:rsidR="…">`, common in real Word
# output) match too; those are pure save-tracking metadata and are dropped
# when a run is merged (Word reopens fine without them). The alternation
# `<w:r`-then-`\s`-or-`>` never matches <w:rPr>/<w:rFonts>/… (a letter, not
# whitespace or '>', follows `<w:r`).
_TEXT_RUN = (
    r"<w:r(?:\s[^>]*)?>(?P<rpr>" + _RUN_RPR + r")"
    r"<w:t(?:\s[^>]*)?>(?P<t>[^<]*)</w:t></w:r>"
)
_TEXT_RUN_RE = re.compile(_TEXT_RUN)
# A maximal chain of two or more adjacent text runs. Each unit is delimited
# and deterministic (it starts at `<w:r` and ends at `</w:r>`), so `(?:…){2,}`
# scans linearly with no inter-iteration ambiguity. The named groups inside
# repeat harmlessly (each iteration overwrites them and we ignore them here —
# _fold_run_chain re-scans the matched chain with _TEXT_RUN_RE to get every
# run). `{2,}` rather than `+` so a lone run is never even visited.
_RUN_CHAIN_RE = re.compile("(?:" + _TEXT_RUN + "){2,}")


def _bridges_placeholder(t1: str, t2: str) -> bool:
    """True when joining these two runs' text continues a ``{{…}}`` Word split.

    Either ``t1`` holds an unclosed ``{{`` (so the rest of the placeholder
    lives in following runs), or the split fell between the two opening
    braces (``…{`` | ``{…}}``). This is the frequent case where Word
    fragments a namespaced name at the dot (``{{dossier.`` | ``defendeur}}``)
    with a different language/proofing ``rPr`` on each half — which a
    formatting-only merge would refuse forever, so retyping never fixes it.

    It also stops on its own: once the accumulated text has swallowed its
    closing ``}}``, this returns False and the chain fold moves on.
    """
    last_open = t1.rfind("{{")
    if last_open != -1 and last_open > t1.rfind("}}"):
        return True
    return t1.endswith("{") and t2.startswith("{")


def _fold_run_chain(match: re.Match) -> str:
    """Fold one maximal chain of adjacent text runs in a single O(n) pass.

    Merges neighbouring runs sharing ``rPr`` or bridging a split placeholder
    (keeping the accumulator's ``rPr``); unmerged runs stay byte-identical.
    """
    runs = [
        (m.group("rpr"), m.group("t"), m.group(0))
        for m in _TEXT_RUN_RE.finditer(match.group(0))
    ]
    out: list[str] = []
    rpr, text, source = runs[0]
    merged = False
    for next_rpr, next_text, next_source in runs[1:]:
        if rpr == next_rpr or _bridges_placeholder(text, next_text):
            text += next_text
            merged = True
            continue
        out.append(
            # xml:space="preserve" so no boundary whitespace is lost on merge.
            f'<w:r>{rpr}<w:t xml:space="preserve">{text}</w:t></w:r>'
            if merged
            else source
        )
        rpr, text, source, merged = next_rpr, next_text, next_source, False
    out.append(
        f'<w:r>{rpr}<w:t xml:space="preserve">{text}</w:t></w:r>'
        if merged
        else source
    )
    return "".join(out)


def _normalize_runs(xml: str) -> str:
    """Strip proofing markers and coalesce adjacent text runs in one linear pass."""
    if "<w:proofErr" in xml:
        xml = _PROOF_ERR_RE.sub("", xml)
    first_wt = xml.find("<w:t")
    if first_wt == -1 or xml.find("<w:t", first_wt + 4) == -1:
        return xml
    return _RUN_CHAIN_RE.sub(_fold_run_chain, xml)

# ── Safety caps (zip-bomb defense) ───────────────────────────────────────
MAX_COMPRESSED_BYTES = 10 * 1024 * 1024
MAX_SINGLE_XML_BYTES = 25 * 1024 * 1024
MAX_TOTAL_DECOMPRESSED_BYTES = 100 * 1024 * 1024
MAX_ENTRY_COUNT = 2000

_REQUIRED_MEMBERS = ("[Content_Types].xml", "word/document.xml")
_ZIP_MAGIC = b"PK\x03\x04"


@dataclass
class TemplateValidation:
    """Result of :func:`validate_template`."""

    placeholders: list[str] = field(default_factory=list)
    split_run_suspects: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)


class DocxFillError(ValueError):
    """Structural problem with the template archive (caps, members…)."""

    def __init__(self, message: str) -> None:
        self.message = message
        super().__init__(message)


# ── Internal helpers ────────────────────────────────────────────────────

def _structural_errors(docx_bytes: bytes) -> tuple[list[str], zipfile.ZipFile | None]:
    """Validate archive structure and caps; return (French errors, open zip)."""
    errors: list[str] = []
    if len(docx_bytes) > MAX_COMPRESSED_BYTES:
        errors.append("Le fichier dépasse la taille maximale de 10 Mo.")
        return errors, None
    if not docx_bytes.startswith(_ZIP_MAGIC):
        errors.append("Le fichier n'est pas un document Word (.docx) valide.")
        return errors, None
    try:
        zf = zipfile.ZipFile(io.BytesIO(docx_bytes))
    except zipfile.BadZipFile:
        errors.append("Le fichier n'est pas une archive .docx lisible.")
        return errors, None

    infos = zf.infolist()
    if len(infos) > MAX_ENTRY_COUNT:
        errors.append("L'archive contient trop d'entrées.")
        return errors, None

    total = 0
    for info in infos:
        name = info.filename
        if name.startswith("/") or name.startswith("\\") or ".." in name:
            errors.append("L'archive contient un chemin d'entrée interdit.")
            return errors, None
        total += info.file_size
        if _TARGET_RE.match(name) and info.file_size > MAX_SINGLE_XML_BYTES:
            errors.append("Une partie XML du document est trop volumineuse.")
            return errors, None
    if total > MAX_TOTAL_DECOMPRESSED_BYTES:
        errors.append("Le contenu décompressé du document est trop volumineux.")
        return errors, None

    names = set(zf.namelist())
    for member in _REQUIRED_MEMBERS:
        if member not in names:
            errors.append(
                "Le fichier ne contient pas la structure d'un document Word "
                f"({member} manquant)."
            )
            return errors, None

    return errors, zf


def _read_entry_bounded(zf: zipfile.ZipFile, name: str, cap: int) -> bytes:
    """Read an entry enforcing *cap* on the ACTUAL inflated size.

    The metadata caps in :func:`_structural_errors` check the
    central-directory ``file_size``, which a crafted archive can
    understate — this bounds the real decompression (zip-bomb defense in
    depth).
    """
    with zf.open(name) as fh:
        data = fh.read(cap + 1)
    if len(data) > cap:
        raise DocxFillError(
            "Le contenu décompressé du document est trop volumineux."
        )
    return data


def _target_names(zf: zipfile.ZipFile) -> list[str]:
    """Fill-target entry names: document first, then headers, then footers."""
    names = [n for n in zf.namelist() if _TARGET_RE.match(n)]

    def sort_key(name: str) -> tuple[int, str]:
        if name == "word/document.xml":
            return (0, name)
        if name.startswith("word/header"):
            return (1, name)
        return (2, name)

    return sorted(names, key=sort_key)


def _names_in_text(text: str) -> list[str]:
    """Distinct placeholder names in order of first appearance."""
    seen: list[str] = []
    for match in PLACEHOLDER_RE.finditer(text):
        name = match.group(1)
        if name not in seen:
            seen.append(name)
    return seen


def _all_tokens_in_text(text: str) -> list[str]:
    """Distinct tokens (names AND #/?// markers) in order of first appearance."""
    seen: list[str] = []
    for match in _ANY_TOKEN_RE.finditer(text):
        token = match.group(1)
        if token not in seen:
            seen.append(token)
    return seen


def _all_token_counts(text: str) -> dict[str, int]:
    """Count every token occurrence (names + markers) — for split detection."""
    counts: dict[str, int] = {}
    for match in _ANY_TOKEN_RE.finditer(text):
        token = match.group(1)
        counts[token] = counts.get(token, 0) + 1
    return counts


def _escape_xml(value: str) -> str:
    """XML-escape a plain-text value and strip stray control characters.

    Quotes are escaped too: substitution runs over the raw XML, so a
    placeholder the user typed inside an attribute value must not let a
    quote in the data break out of it (harmless in text nodes).
    """
    value = (
        value.replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace('"', "&quot;")
        .replace("'", "&#39;")
    )
    return _CONTROL_RE.sub("", value)


def _normalize_newlines(value: str) -> str:
    return value.replace("\r\n", "\n").replace("\r", "\n")


def _name_pattern(name: str) -> re.Pattern:
    return re.compile(r"\{\{\s*" + re.escape(name) + r"\s*\}\}")


# ── Conditional regions + repeating table rows ───────────────────────────

def _cond_open_pattern(cond: str) -> re.Pattern:
    return re.compile(r"\{\{\?\s*" + re.escape(cond) + r"\s*\}\}")


def _cond_close_pattern(cond: str) -> re.Pattern:
    return re.compile(r"\{\{/\s*" + re.escape(cond) + r"\s*\}\}")


def _region_pattern(region: str) -> re.Pattern:
    return re.compile(r"\{\{#\s*" + re.escape(region) + r"\s*\}\}")


def _remove_marker_paragraph(xml: str, marker_pat: re.Pattern) -> str:
    """Strip a conditional marker and, if its paragraph is then empty, drop the
    whole ``<w:p>``.

    Markers sit on their own line bracketing a table, so a kept
    section must leave **no blank line** where the marker was — removing just
    the marker text would strand an empty paragraph. A paragraph that still
    holds other text keeps it (marker removed); one carrying ``<w:sectPr>``
    (section properties) is never dropped.
    """
    def repl(match: re.Match) -> str:
        para = match.group(0)
        if not marker_pat.search(para):
            return para
        stripped = marker_pat.sub("", para)
        if "<w:sectPr" in stripped:
            return stripped
        if _XML_TAG_RE.sub("", stripped).strip():
            return stripped  # other text remains — keep the paragraph
        return ""  # marker-only paragraph → drop entirely (no blank line)

    return _PARAGRAPH_RE.sub(repl, xml)


def _apply_conditions(xml: str, conditions: dict[str, bool]) -> str:
    """Resolve ``{{?cond}}`` … ``{{/cond}}`` regions.

    Per condition: when ``True`` strip just the two markers (gated content
    stays); when ``False`` delete the whole span from the opening marker's
    ``<w:p>`` through the closing marker's ``</w:p>`` inclusive — markers sit
    in their own paragraphs bracketing the table, so this removes the table
    cleanly without producing partial-table XML Word would reject. A present
    open with no matching close (or vice versa) raises :class:`DocxFillError`.
    """
    for cond, keep in conditions.items():
        open_pat = _cond_open_pattern(cond)
        close_pat = _cond_close_pattern(cond)
        has_open = open_pat.search(xml) is not None
        has_close = close_pat.search(xml) is not None
        if not has_open and not has_close:
            continue  # template does not use this condition
        if has_open != has_close:
            raise DocxFillError(
                f"Région conditionnelle « {cond} » incomplète dans le gabarit "
                "(marqueur d'ouverture ou de fermeture manquant)."
            )
        if keep:
            # Keep the gated content; remove the marker paragraphs entirely
            # so no blank line is left where the markers were.
            xml = _remove_marker_paragraph(xml, open_pat)
            xml = _remove_marker_paragraph(xml, close_pat)
            continue
        # Tempered against `</?w:p[\s/>]` (and duplicate open_pat) for two reasons:
        #   • CWE-1333 linearity on repeated unclosed `<w:p>{{?c}}` sequences;
        #   • prevents swallowing preceding self-closing `<w:p .../>` paragraphs.
        # `[\s\S]` avoids `re.DOTALL`.
        span_re = re.compile(
            r"<w:p(?:\s[^>]*)?>(?:(?!</?w:p[\s/>])[\s\S])*?"
            + open_pat.pattern
            + r"(?:(?!" + open_pat.pattern + r")[\s\S])*?"
            + close_pat.pattern
            + r"(?:(?!</?w:p[\s/>])[\s\S])*?</w:p>"
        )
        new_xml, n = span_re.subn("", xml)
        if n:
            xml = new_xml
        else:
            # Markers not in own-paragraph placement: strip markers only to avoid partial-table XML.
            xml = _remove_marker_paragraph(xml, open_pat)
            xml = _remove_marker_paragraph(xml, close_pat)
    return xml


def _apply_rows(xml: str, rows_by_region: dict[str, list[dict]]) -> str:
    """Clone a marked ``<w:tr>`` once per row dict, substituting row fields.

    The ``{{#region}}`` marker (in the row's first cell) selects the row; it
    is removed in every clone. Row-scoped fields (``{{h.date}}``, ``{{d.cout}}``)
    resolve from the row dict, XML-escaped via a function replacement (never a
    bare string — same rule as the scalar path). An empty row list removes the
    marked row entirely. Scans ALL rows (a template may hold several regions).
    """
    for region, rows in rows_by_region.items():
        region_pat = _region_pattern(region)

        def _expand(match: re.Match, rows=rows, region_pat=region_pat) -> str:
            row_xml = match.group(0)
            if not region_pat.search(row_xml):
                return row_xml
            clones: list[str] = []
            for row in rows:
                clone = region_pat.sub("", row_xml)
                for fname, fval in row.items():
                    escaped = _escape_xml(
                        _normalize_newlines("" if fval is None else str(fval)).replace(
                            "\n", " "
                        )
                    )
                    clone = _name_pattern(fname).sub(lambda m, e=escaped: e, clone)
                clones.append(clone)
            return "".join(clones)

        xml = _TABLE_ROW_RE.sub(_expand, xml)
    return xml


def _ensure_table_separation(xml: str) -> str:
    """Insert a minimal empty paragraph between any two directly-adjacent
    ``<w:tbl>`` (which a conditional may have produced), so Word keeps them as
    separate tables instead of merging them — with a ~1pt height so no visible
    gap appears. To avoid even that hair-line, put the section heading INSIDE
    the ``{{?cond}}`` so a real paragraph separates the tables."""
    return _ADJACENT_TABLES_RE.sub("</w:tbl>" + _TABLE_SEPARATOR, xml)


# ── Rich values (note printing) — markdown → formatted block content ─────
# Seed extractors for the host paragraph. Both tempered (no `.`, no DOTALL —
# the linearity invariant): the pPr body refuses to cross another pPr
# boundary, so a paragraph carrying <w:pPrChange> (tracked formatting change,
# which nests a pPr) simply yields no match → seed falls back to "", which
# is always valid (plain formatting).
_PPR_SEED_RE = re.compile(r"<w:pPr>((?:(?!</?w:pPr[\s/>])[\s\S])*)</w:pPr>")
# Page geometry (last <w:sectPr> = the body section). `[^>]*?` bodies are
# linear per position; attribute order inside the tags is Word-stable but
# the lazy skip tolerates any order.
_PGSZ_W_RE = re.compile(r'<w:pgSz\s[^>]*?w:w="(\d+)"')
_PGMAR_LEFT_RE = re.compile(r'<w:pgMar\s[^>]*?w:left="(\d+)"')
_PGMAR_RIGHT_RE = re.compile(r'<w:pgMar\s[^>]*?w:right="(\d+)"')

# Fallback usable width (twips): US Letter minus 1" margins. Kept equal to
# markdown_docx.DEFAULT_USABLE_WIDTH (import stays lazy/one-way).
_DEFAULT_USABLE_WIDTH = 9360


def _usable_width(xml: str) -> int:
    """Printable width in twips from the template's own page geometry."""
    sizes = _PGSZ_W_RE.findall(xml)
    lefts = _PGMAR_LEFT_RE.findall(xml)
    rights = _PGMAR_RIGHT_RE.findall(xml)
    if not (sizes and lefts and rights):
        return _DEFAULT_USABLE_WIDTH
    try:
        width = int(sizes[-1]) - int(lefts[-1]) - int(rights[-1])
    except ValueError:
        return _DEFAULT_USABLE_WIDTH
    return width if width >= 1440 else _DEFAULT_USABLE_WIDTH


def _apply_rich(
    xml: str, rich_values: dict[str, str]
) -> tuple[str, dict[str, str]]:
    """Replace each host paragraph holding a rich placeholder ALONE with the
    markdown-converted block sequence.

    Returns ``(xml, demoted)`` — ``demoted`` holds the names whose host could
    not be safely block-replaced (placeholder sharing its paragraph, host
    carrying ``<w:sectPr>``, host inside a text-box paragraph, converter
    failure of any kind). Demoted names are re-filled via the plain block/
    scalar path (raw markdown remains visible, never producing corrupt OOXML).
    """
    from utils.markdown_docx import markdown_to_ooxml  # lazy — stdlib purity

    usable = _usable_width(xml)
    demoted: dict[str, str] = {}
    memo: dict[tuple, str] = {}

    for name, md_text in rich_values.items():
        source = "" if md_text is None else str(md_text)
        name_re = _name_pattern(name)
        if not name_re.search(xml):
            continue
        state = {"fallback": False}

        def _repl(match: re.Match) -> str:
            para = match.group(0)
            if not name_re.search(para):
                return para
            if "<w:sectPr" in para:
                # Deleting this paragraph would destroy a section break (and
                # with it the letterhead's per-section headers).
                state["fallback"] = True
                return para
            if name_re.sub("", _XML_TAG_RE.sub("", para)).strip():
                # The placeholder shares its paragraph with other text —
                # blocks cannot be spliced mid-paragraph.
                state["fallback"] = True
                return para
            ppr_m = _PPR_SEED_RE.search(para)
            base_ppr = ppr_m.group(1) if ppr_m else ""
            run_m = _TEXT_RUN_RE.search(para)
            rpr_full = run_m.group("rpr") if run_m else ""
            base_rpr = (
                rpr_full[len("<w:rPr>"):-len("</w:rPr>")]
                if rpr_full and rpr_full.startswith("<w:rPr>")
                else ""
            )
            key = (base_ppr, base_rpr)
            try:
                if key not in memo:
                    memo[key] = markdown_to_ooxml(
                        source,
                        base_ppr=base_ppr,
                        base_rpr=base_rpr,
                        usable_width=usable,
                    )
                return memo[key]
            except Exception:
                # Whatever the converter's problem, the letter must still
                # generate — and nothing was spliced, so nothing can corrupt.
                state["fallback"] = True
                return para

        xml = _PARAGRAPH_RE.sub(_repl, xml)
        if state["fallback"] or name_re.search(xml):
            # Explicit fallback, or a leftover occurrence inside a paragraph
            # _PARAGRAPH_RE cannot host-match (text-box nesting).
            demoted[name] = source
    return xml, demoted


# ── Public API ──────────────────────────────────────────────────────────

def extract_placeholders(docx_bytes: bytes) -> list[str]:
    """Distinct ``{{...}}`` names in document order.

    Scanned across ``word/document.xml``, ``word/header*.xml`` and
    ``word/footer*.xml`` on TAG-STRIPPED text, so placeholders fragmented
    across ``<w:r>`` runs still appear in the inventory (they surface as
    split-run suspects in :func:`validate_template`).
    """
    errors, zf = _structural_errors(docx_bytes)
    if errors or zf is None:
        raise DocxFillError(errors[0] if errors else "Archive invalide.")
    names: list[str] = []
    with zf:
        for target in _target_names(zf):
            xml = _normalize_runs(
                _read_entry_bounded(zf, target, MAX_SINGLE_XML_BYTES).decode(
                    "utf-8", errors="replace"
                )
            )
            for name in _names_in_text(_XML_TAG_RE.sub("", xml)):
                if name not in names:
                    names.append(name)
    return names


def validate_template(docx_bytes: bytes) -> TemplateValidation:
    """Validate a template archive and inventory its placeholders.

    ``split_run_suspects`` lists names visible in the tag-stripped text
    but NOT matchable in the raw XML — Word fragmented them across runs;
    the user must retype the field in Word in one stroke, without pause
    or autocorrect, then re-upload.
    """
    result = TemplateValidation()
    errors, zf = _structural_errors(docx_bytes)
    if errors or zf is None:
        result.errors = errors
        return result

    # Compute B - A per target so a clean body occurrence never hides a split
    # occurrence in a header/footer.
    suspects: list[str] = []
    with zf:
        for target in _target_names(zf):
            try:
                xml_bytes = _read_entry_bounded(zf, target, MAX_SINGLE_XML_BYTES)
            except DocxFillError as exc:
                result.errors.append(exc.message)
                return result
            xml = _normalize_runs(xml_bytes.decode("utf-8", errors="replace"))
            stripped = _XML_TAG_RE.sub("", xml)
            # Inventory: fillable {{name}} placeholders only (markers are
            # structural, not fields).
            for name in _names_in_text(stripped):
                if name not in result.placeholders:
                    result.placeholders.append(name)
            # Split-run suspects cover all tokens (names + structural markers) per
            # occurrence so one clean sibling never masks a fragmented one.
            raw_counts = _all_token_counts(xml)
            strip_counts = _all_token_counts(stripped)
            for token in _all_tokens_in_text(stripped):
                if raw_counts.get(token, 0) < strip_counts.get(token, 0) and (
                    token not in suspects
                ):
                    suspects.append(token)

    result.split_run_suspects = suspects
    return result


def _fill_target_xml(
    xml: str,
    values: dict[str, str],
    *,
    rows_by_region: dict[str, list[dict]] | None = None,
    conditions: dict[str, bool] | None = None,
    rich_values: dict[str, str] | None = None,
    demoted_out: list[str] | None = None,
) -> str:
    """Fill one target XML in order:

    normalize runs -> conditions -> repeating rows -> rich block replacement
    -> block paragraphs -> scalars. ``rows_by_region``/``conditions``/
    ``rich_values`` apply only to ``word/document.xml`` (headers/footers get
    block + scalar passes only). ``demoted_out`` collects rich names that fell
    back to plain substitution without altering the XML output.
    """
    # Heal Word's run-splitting first, so EVERY occurrence of a repeated
    # placeholder (and every structural marker) matches — not just the clean
    # ones (a fragmented copy would otherwise ship as a literal {{name}}
    # while its clean sibling filled).
    xml = _normalize_runs(xml)
    if conditions:
        xml = _apply_conditions(xml, conditions)
    if rows_by_region:
        xml = _apply_rows(xml, rows_by_region)
    if conditions or rows_by_region:
        # A removed conditional can leave two tables adjacent — keep them
        # distinct (and gap-free) before the block/scalar passes.
        xml = _ensure_table_separation(xml)
    if rich_values:
        xml, demoted = _apply_rich(xml, rich_values)
        # The converted sequence may start/end with a <w:tbl> right against a
        # template table — same separation need as the conditional pass.
        xml = _ensure_table_separation(xml)
        if demoted:
            values = {**values, **demoted}
            if demoted_out is not None:
                demoted_out.extend(demoted)
    block_pairs: list[tuple[str, str]] = []
    scalar_pairs: list[tuple[str, str]] = []
    for name, raw_value in values.items():
        value = _normalize_newlines("" if raw_value is None else str(raw_value))
        if _BLANK_LINE_RE.search(value):
            block_pairs.append((name, value))
        else:
            scalar_pairs.append((name, value))

    # a. Block expansion: clone host paragraph per chunk (scan all paragraphs, never count=1).
    for name, value in block_pairs:
        chunks = [c.strip() for c in _BLANK_LINE_RE.split(value)]
        chunks = [c for c in chunks if c] or [""]
        name_re = _name_pattern(name)

        def _expand(match: re.Match) -> str:
            paragraph = match.group(0)
            if not name_re.search(paragraph):
                return paragraph
            clones = []
            for chunk in chunks:
                escaped = _escape_xml(chunk.replace("\n", " "))
                # Function replacement — a bare string would interpret
                # backslashes / \g sequences in user content.
                clones.append(name_re.sub(lambda m: escaped, paragraph))
            return "".join(clones)

        xml = _PARAGRAPH_RE.sub(_expand, xml)

        # Fallback: a block placeholder sitting outside every matchable
        # paragraph (e.g. in a host paragraph that embeds a text box) must
        # never ship as a literal {{name}} — substitute the chunks inline,
        # space-joined (paragraph separation is lost, content is not).
        if name_re.search(xml):
            inline = _escape_xml(" ".join(c.replace("\n", " ") for c in chunks))
            xml = name_re.sub(lambda m: inline, xml)

    # b. Scalar substitution: single \n inside any value becomes a space.
    for name, value in scalar_pairs:
        escaped = _escape_xml(value.replace("\n", " "))
        xml = _name_pattern(name).sub(lambda m: escaped, xml)

    return xml


def fill_docx(
    docx_bytes: bytes,
    values: dict[str, str],
    *,
    rows_by_region: dict[str, list[dict]] | None = None,
    conditions: dict[str, bool] | None = None,
    rich_values: dict[str, str] | None = None,
    report: dict | None = None,
) -> bytes:
    """Fill placeholders in a ``.docx`` template and return the resulting archive.

    Rewrites only ``word/document.xml`` and ``word/header*.xml``/``word/footer*.xml``,
    copying every other entry byte-identical. Raises :class:`DocxFillError` on
    invalid/oversized archives or a key defined in both ``values`` and
    ``rich_values``.

    ``rows_by_region``, ``conditions``, and ``rich_values`` apply to
    ``word/document.xml`` only. When ``report`` is provided, ``report["demoted"]``
    records sorted rich placeholder names that fell back to plain substitution
    without altering the output bytes.
    """
    if rich_values:
        overlap = set(values) & set(rich_values)
        if overlap:
            raise DocxFillError(
                "Champ défini à la fois en valeur simple et en valeur riche : "
                f"« {sorted(overlap)[0]} »."
            )

    errors, zf = _structural_errors(docx_bytes)
    if errors or zf is None:
        raise DocxFillError(errors[0] if errors else "Archive invalide.")

    demoted: list[str] = []
    output = io.BytesIO()
    remaining = MAX_TOTAL_DECOMPRESSED_BYTES
    with zf, zipfile.ZipFile(output, "w", zipfile.ZIP_DEFLATED) as zout:
        for info in zf.infolist():
            is_target = bool(_TARGET_RE.match(info.filename))
            cap = min(MAX_SINGLE_XML_BYTES, remaining) if is_target else remaining
            data = _read_entry_bounded(zf, info.filename, cap)
            remaining -= len(data)
            if is_target:
                is_document = info.filename == "word/document.xml"
                xml = data.decode("utf-8", errors="replace")
                data = _fill_target_xml(
                    xml,
                    values,
                    rows_by_region=rows_by_region if is_document else None,
                    conditions=conditions if is_document else None,
                    rich_values=rich_values if is_document else None,
                    demoted_out=demoted if is_document else None,
                ).encode("utf-8")
            # Reuse the original ZipInfo: preserves entry order, per-entry
            # compress_type, timestamps and attributes.
            zout.writestr(info, data)
    if report is not None:
        report["demoted"] = sorted(set(demoted))
    return output.getvalue()
