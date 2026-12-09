"""Diagnose a .docx gabarit locally (placeholders, kinds, and structural split-run causes).

Read-only, stdlib/pure helpers only (`python -m scripts.diagnose_gabarit <gabarit.docx>`).
"""

import io
import re
import sys
import zipfile

from utils.docx_fill import _XML_TAG_RE, _normalize_runs, validate_template
from utils.template_fields import classify_placeholders

_TARGET_RE = re.compile(r"^word/(document|header\d*|footer\d*)\.xml$")

# Structural XML tags inside {{...}} that prevent run-normalization merge.
_STRUCTURAL = {
    "<w:br": "un saut de ligne (Maj+Entrée) à l'intérieur du champ",
    "<w:drawing": "une image ou une zone de texte à l'intérieur du champ",
    "<w:fldSimple": "un champ Word (date/renvoi) à l'intérieur du champ",
    "<w:fldChar": "un champ Word (date/renvoi) à l'intérieur du champ",
    "<w:bookmarkStart": "un signet à l'intérieur du champ",
    "<w:commentReference": "un commentaire à l'intérieur du champ",
    "<w:tab": "une tabulation à l'intérieur du champ",
    "<w:hyperlink": "un lien hypertexte à l'intérieur du champ",
}


def _targets_joined(data: bytes) -> str:
    """Every fill-target XML, run-normalized then joined (for cause lookup)."""
    parts: list[str] = []
    with zipfile.ZipFile(io.BytesIO(data)) as zf:
        for name in zf.namelist():
            if _TARGET_RE.match(name):
                parts.append(
                    _normalize_runs(zf.read(name).decode("utf-8", errors="replace"))
                )
    return "\n".join(parts)


def _structural_causes(xml: str, name: str) -> list[str]:
    """Structural markers found inside a ``{{name}}`` span in the raw XML."""
    causes: set[str] = set()
    for match in re.finditer(r"\{\{.*?\}\}", xml, re.DOTALL):
        span = match.group(0)
        if _XML_TAG_RE.sub("", span)[2:-2].strip() != name:
            continue
        for marker, label in _STRUCTURAL.items():
            if marker in span:
                causes.add(label)
    return sorted(causes)


def main(path: str) -> int:
    try:
        with open(path, "rb") as fh:
            data = fh.read()
    except OSError as exc:
        print(f"Impossible d'ouvrir le fichier : {exc}")
        return 1

    validation = validate_template(data)
    if validation.errors:
        print("Le fichier n'a pas pu être lu comme gabarit :")
        for err in validation.errors:
            print("  -", err)
        return 1

    placeholders = validation.placeholders
    suspects = set(validation.split_run_suspects)
    classification = classify_placeholders(placeholders)

    print(f"{len(placeholders)} champ(s) détecté(s) :\n")
    for name in placeholders:
        if name in classification.auto:
            kind = "AUTO"
        elif name in classification.manual:
            kind = "SAISIE"
        else:
            kind = "WORD"
        flag = "   <-- FRAGMENTÉ" if name in suspects else ""
        print(f"  [{kind:6}] {{{{{name}}}}}{flag}")

    if not suspects:
        print("\nOK — aucun champ fragmenté ; tous les champs reconnus se rempliront.")
        return 0

    joined = _targets_joined(data)
    print(
        "\nChamps encore fragmentés (scindés par Word d'une façon non "
        "réparable automatiquement) :"
    )
    for name in sorted(suspects):
        causes = _structural_causes(joined, name)
        detail = " ; ".join(causes) if causes else "runs non fusionnables"
        print(f"  - {{{{{name}}}}} — cause probable : {detail}")
    print(
        "\nDans Word : trouvez ce champ, retirez l'élément en cause entre les "
        "accolades (ou retapez le champ d'un seul trait), puis téléversez à "
        "nouveau le gabarit."
    )
    return 0


if __name__ == "__main__":
    if len(sys.argv) != 2:
        print("Usage : python -m scripts.diagnose_gabarit <gabarit.docx>")
        raise SystemExit(2)
    raise SystemExit(main(sys.argv[1]))
