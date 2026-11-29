"""Look at a change before anyone is asked to approve it.

An agent used to find out that an edit was wrong only after a person had approved it and the
write had failed, or worse, had worked. `preview` takes the text as it is on the mainframe and
the text the agent wants to write, and says what would change and what would go wrong:

  - lines longer than the dataset's record length, which z/OS refuses or cuts short
  - tab characters, and characters with no place in the mainframe's code page (curly quotes,
    long dashes, emoji: the things a language model types without noticing)
  - for COBOL and JCL, code that runs past the last column the compiler or JES reads
  - for JCL, what `jcl.analyze` finds

Nothing here talks to the mainframe or changes anything.
"""
from __future__ import annotations

import difflib
import re
from typing import Any

from . import jcl as _jcl

_MAX_LISTED = 10
_DEFAULT_DIFF_LINES = 200
_COBOL_HINT = re.compile(
    r"^.{6}[ *\-/D]\s*(IDENTIFICATION|ID|ENVIRONMENT|DATA|PROCEDURE)\s+DIVISION\b|^.{6}\s+\d\d\s+[\w-]+\s+PIC\b",
    re.IGNORECASE | re.MULTILINE,
)
_REPLACEMENTS = {
    "\u2018": "'", "\u2019": "'", "\u201c": '"', "\u201d": '"', "\u2013": "-", "\u2014": "-",
    "\u2026": "...", "\u2192": "->",
}


def kind_of(text: str, dataset: str = "") -> str:
    """jcl, cobol or text: enough to know which column rules apply."""
    if _jcl.looks_like_jcl(text):
        return "jcl"
    if _COBOL_HINT.search(text or ""):
        return "cobol"
    last = dataset.upper().split(".")[-1] if dataset else ""
    if last in ("COBOL", "CBL", "COB", "COPY", "COPYLIB", "CPY"):
        return "cobol"
    if last in ("JCL", "CNTL", "PROCLIB", "PROC"):
        return "jcl"
    return "text"


def _listed(numbers: list[int]) -> str:
    shown = ", ".join(str(n) for n in numbers[:_MAX_LISTED])
    more = len(numbers) - _MAX_LISTED
    return shown + (f" and {more} more" if more > 0 else "")


def check_text(text: str, *, record_length: int = 0, record_format: str = "", dataset: str = "") -> list[dict[str, Any]]:
    """Problems with writing `text` to a dataset with these attributes."""
    problems: list[dict[str, Any]] = []
    lines = text.splitlines()
    kind = kind_of(text, dataset)

    fixed = record_format.upper().startswith("F")
    variable = record_format.upper().startswith("V")
    limit = record_length - 4 if variable and record_length > 4 else record_length
    if limit > 0 and (fixed or variable):
        too_long = [n for n, line in enumerate(lines, start=1) if len(line) > limit]
        if too_long:
            problems.append({
                "problem": f"{len(too_long)} line(s) are longer than the dataset's record length of {limit}",
                "lines": too_long[:_MAX_LISTED], "severity": "error",
                "detail": f"Lines {_listed(too_long)}. z/OS refuses the write or cuts the lines short.",
            })

    tabs = [n for n, line in enumerate(lines, start=1) if "\t" in line]
    if tabs:
        problems.append({
            "problem": f"{len(tabs)} line(s) contain tab characters",
            "lines": tabs[:_MAX_LISTED], "severity": "error",
            "detail": f"Lines {_listed(tabs)}. Mainframe source is positional: use spaces.",
        })

    odd: dict[str, list[int]] = {}
    for n, line in enumerate(lines, start=1):
        for ch in line:
            if ch != "\t" and (ord(ch) > 255 or (ord(ch) < 32) or 127 <= ord(ch) < 160):
                odd.setdefault(ch, []).append(n)
    if odd:
        described = []
        for ch, where in list(odd.items())[:_MAX_LISTED]:
            swap = _REPLACEMENTS.get(ch)
            described.append(
                f"U+{ord(ch):04X} on line {where[0]}" + (f" (use {swap!r})" if swap else "")
            )
        problems.append({
            "problem": f"{len(odd)} character(s) have no place in the mainframe's code page",
            "lines": sorted({w[0] for w in odd.values()})[:_MAX_LISTED], "severity": "error",
            "detail": "; ".join(described) + ". They arrive as the wrong character or the write fails.",
        })

    if kind == "cobol":
        past = [n for n, line in enumerate(lines, start=1)
                if len(line) > 72 and line[72:80].strip() and not line[72:80].strip().isdigit()
                and line[6:7] not in ("*", "/")]
        if past:
            problems.append({
                "problem": f"{len(past)} COBOL line(s) have code past column 72",
                "lines": past[:_MAX_LISTED], "severity": "error",
                "detail": f"Lines {_listed(past)}. The compiler ignores columns 73 to 80, so the statement is cut off.",
            })
        shifted = [n for n, line in enumerate(lines, start=1)
                   if len(line) > 6 and line[6] not in " *-/dD$"]
        if shifted:
            problems.append({
                "problem": f"{len(shifted)} COBOL line(s) have code in column 7, the indicator column",
                "lines": shifted[:_MAX_LISTED], "severity": "error",
                "detail": f"Lines {_listed(shifted)}. The text probably starts too far left: columns 1 to 6 "
                          "are the sequence area, column 7 the indicator, and code starts in column 8.",
            })
    elif kind == "jcl":
        for found in _jcl.analyze(text)["problems"][:_MAX_LISTED * 2]:
            problems.append({
                "problem": f"JCL line {found['line']} {found['problem']}",
                "lines": [found["line"]], "severity": "error",
            })
    return problems


def preview(
    current: str | None, proposed: str, *, name: str, record_length: int = 0,
    record_format: str = "", max_diff_lines: int = 0,
) -> dict[str, Any]:
    """What writing `proposed` over `current` would change, and what would go wrong."""
    before = (current or "").splitlines()
    after = proposed.splitlines()
    diff = list(difflib.unified_diff(before, after, fromfile=f"{name} (now)", tofile=f"{name} (after)", lineterm=""))
    added = sum(1 for line in diff[2:] if line.startswith("+"))
    removed = sum(1 for line in diff[2:] if line.startswith("-"))
    cap = max_diff_lines if max_diff_lines > 0 else _DEFAULT_DIFF_LINES

    problems = check_text(proposed, record_length=record_length, record_format=record_format, dataset=name.split("(")[0])
    result: dict[str, Any] = {
        "target": name,
        "exists": current is not None,
        "changes": bool(diff),
        "linesBefore": len(before),
        "linesAfter": len(after),
        "linesAdded": added,
        "linesRemoved": removed,
        "kind": kind_of(proposed, name.split("(")[0]),
        "problems": problems,
        "ok": not any(p["severity"] == "error" for p in problems),
        "diff": "\n".join(diff[:cap]),
    }
    if len(diff) > cap:
        result["diffTruncated"] = True
        result["diffLines"] = len(diff)
    if record_length:
        result["recordLength"] = record_length
    if record_format:
        result["recordFormat"] = record_format
    if current is None:
        result["note"] = "This does not exist yet, so the write creates it."
    elif not diff:
        result["note"] = "The text is the same as what is there now. Writing it changes nothing."
    return result
