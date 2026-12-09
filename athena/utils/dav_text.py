"""Strip DAV-appended DESCRIPTION metadata blocks returned by phone clients.

Pure (no Firestore, no Flask). Serializers append display lines (e.g.
``Dossier:/Type:/Modalité:``) that clients echo back in ``PUT`` bodies—sometimes
in the middle of the text if the user types after them, or on create when moving
between collections. :func:`remove_served_block` performs a linear, no-regex
line scan removing exact contiguous whole-line matches while preserving any
lawyer-edited lines intact.
"""

from __future__ import annotations


def remove_served_block(text: str, block: str, *, blank_line_before: bool) -> str:
    """*text* without every whole-line occurrence of *block*.

    *block* is the serializer's output, its lines joined by ``"\\n"``.
    *blank_line_before*: the serializer separates the block from the text by
    a blank line (``"\\n\\n"`` — tasks); the blank line that preceded a
    removed block goes with it. CRLF lines compare equal to their LF form,
    and the ``"\\r"`` a removed block leaves at the end of the text (the
    CRLF join) goes too. Everything else is returned byte for byte.
    """
    if not block or not isinstance(text, str) or not text:
        return text
    want = block.split("\n")
    size = len(want)
    raw = text.split("\n")
    cmp = [line[:-1] if line.endswith("\r") else line for line in raw]
    kept_raw: list[str] = []
    kept_cmp: list[str] = []
    changed = False
    index = 0
    while index < len(raw):
        if cmp[index:index + size] == want:
            if blank_line_before and kept_cmp and kept_cmp[-1] == "":
                kept_raw.pop()
                kept_cmp.pop()
            index += size
            changed = True
            continue
        kept_raw.append(raw[index])
        kept_cmp.append(cmp[index])
        index += 1
    if not changed:
        return text
    result = "\n".join(kept_raw)
    if result.endswith("\r") and not raw[-1].endswith("\r"):
        result = result[:-1]
    return result
