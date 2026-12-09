"""Accumulator and renderers (CLI text & JSON) for configuration check reports.

Decouples collection (:class:`Report` / :class:`Row`) from stdout printing via an
optional ``printer`` callback so both CLI scripts and Flask routes share one model.
Stdlib only so routes, scripts, and credential-less tests can import it safely.
"""

from dataclasses import dataclass, field
from typing import Callable, Optional

OK = "OK"
WARN = "WARN"
FAIL = "FAIL"
LEVELS = (OK, WARN, FAIL)

# Fixed CLI output prefixes kept aligned between live printer and render_text.
SYMBOL = {OK: "  ok ", WARN: "warn ", FAIL: "FAIL "}


@dataclass(frozen=True)
class Row:
    """One finding.

    ``detail`` carries machine-readable context for a structured consumer (a
    web page, a JSON report). It must never carry a secret VALUE — only its
    shape. The rule the checker states about payloads applies here too.
    """

    section: str
    level: str
    message: str
    detail: dict = field(default_factory=dict)


class Report:
    def __init__(self, printer: Optional[Callable[[str], None]] = None) -> None:
        self._printer = printer
        self._section = ""
        self.rows: list[Row] = []

    def section(self, title: str) -> None:
        self._section = title
        if self._printer is not None:
            self._printer("")
            self._printer(title)
            self._printer("-" * len(title))

    def emit(self, level: str, message: str, **detail) -> None:
        if level not in LEVELS:
            raise ValueError(f"unknown level {level!r}")
        self.rows.append(Row(self._section, level, message, detail))
        if self._printer is not None:
            self._printer(f"  [{SYMBOL[level]}] {message}")

    def counts(self) -> dict:
        c = {OK: 0, WARN: 0, FAIL: 0}
        for row in self.rows:
            c[row.level] += 1
        return c

    def worst(self) -> str:
        """The most severe level present — what a badge should show."""
        levels = {row.level for row in self.rows}
        for level in (FAIL, WARN, OK):
            if level in levels:
                return level
        return OK

    def sections(self) -> list[tuple[str, list[Row]]]:
        """Rows grouped by section, in first-seen order (for rendering)."""
        order: list[str] = []
        grouped: dict[str, list[Row]] = {}
        for row in self.rows:
            if row.section not in grouped:
                grouped[row.section] = []
                order.append(row.section)
            grouped[row.section].append(row)
        return [(name, grouped[name]) for name in order]


def render_text(report: Report) -> str:
    """Render report sections and rows in the CLI text format."""
    lines: list[str] = []
    for name, rows in report.sections():
        if name:
            lines.append("")
            lines.append(name)
            lines.append("-" * len(name))
        for row in rows:
            lines.append(f"  [{SYMBOL[row.level]}] {row.message}")
    return "\n".join(lines)


def render_json(report: Report) -> dict:
    return {
        "worst": report.worst(),
        "counts": report.counts(),
        "sections": [
            {
                "title": name,
                "rows": [
                    {"level": r.level, "message": r.message, "detail": r.detail}
                    for r in rows
                ],
            }
            for name, rows in report.sections()
        ],
    }


__all__ = [
    "FAIL",
    "LEVELS",
    "OK",
    "SYMBOL",
    "WARN",
    "Report",
    "Row",
    "render_json",
    "render_text",
]
