"""Read JCL the way a person would: which steps, which programs, which datasets, what is wrong.

`analyze(text)` never talks to the mainframe. It is a reader, not the JES converter: it does
not expand procedures or resolve symbols, and it reports only problems it is sure of. A job it
finds nothing wrong with can still fail; a problem it does report is real.
"""
from __future__ import annotations

import re
from typing import Any

_NAME = r"[A-Z$#@][A-Z0-9$#@]{0,7}"
_STATEMENT = re.compile(rf"^//({_NAME}(?:\.{_NAME})?)?(\s+)(\S+)(?:\s+(.*))?$", re.IGNORECASE)
_OPERATIONS = {
    "JOB", "EXEC", "DD", "PROC", "PEND", "SET", "INCLUDE", "JCLLIB", "IF", "ELSE", "ENDIF",
    "OUTPUT", "EXPORT", "SCHEDULE", "XMIT", "CNTL", "ENDCNTL", "COMMAND", "JOBGROUP",
    "ENDGROUP", "GJOB", "JOBSET", "SJOB", "ENDSET", "AFTER", "BEFORE", "CONCURRENT",
}
_DSN_QUALIFIER = re.compile(r"[A-Z$#@][A-Z0-9$#@-]{0,7}$")
_MAX_PROBLEMS = 40


def _split_operands(text: str, in_quote: bool = False) -> tuple[str, bool, bool]:
    """(the operand field, whether it is continued, whether a quote is still open) from what
    follows the operation.

    The operand field ends at the first blank outside quotes; what follows is a comment."""
    out = []
    i = 0
    while i < len(text):
        ch = text[i]
        if ch == "'":
            if in_quote and i + 1 < len(text) and text[i + 1] == "'":
                out.append("''")
                i += 2
                continue
            in_quote = not in_quote
        elif ch == " " and not in_quote:
            break
        out.append(ch)
        i += 1
    field = "".join(out)
    return field, field.endswith(",") or in_quote, in_quote


def _parameters(field: str) -> tuple[list[str], dict[str, str]]:
    """Positional and keyword parameters of an operand field, split at top-level commas."""
    parts: list[str] = []
    depth = 0
    in_quote = False
    current = []
    for ch in field:
        if ch == "'":
            in_quote = not in_quote
        elif not in_quote and ch == "(":
            depth += 1
        elif not in_quote and ch == ")":
            depth = max(depth - 1, 0)
        if ch == "," and depth == 0 and not in_quote:
            parts.append("".join(current))
            current = []
        else:
            current.append(ch)
    parts.append("".join(current))
    positional: list[str] = []
    keyword: dict[str, str] = {}
    for part in parts:
        match = re.match(r"^([A-Z0-9$#@.-]+)=(.*)$", part, re.IGNORECASE | re.DOTALL)
        if match and not part.startswith("'"):
            keyword[match.group(1).upper()] = match.group(2)
        elif part != "":
            positional.append(part)
    return positional, keyword


def _unquote(value: str) -> str:
    value = value.strip()
    if len(value) >= 2 and value.startswith("'") and value.endswith("'"):
        return value[1:-1].replace("''", "'")
    return value


def _list(value: str) -> list[str]:
    value = value.strip()
    if value.startswith("(") and value.endswith(")"):
        value = value[1:-1]
    return [item.strip() for item in value.split(",")]


def _balanced(field: str) -> str | None:
    depth = 0
    in_quote = False
    for ch in field:
        if ch == "'":
            in_quote = not in_quote
        elif not in_quote and ch == "(":
            depth += 1
        elif not in_quote and ch == ")":
            depth -= 1
            if depth < 0:
                return "has a ) with no ( before it"
    if in_quote:
        return "has a quote that is never closed"
    if depth:
        return "has a ( that is never closed"
    return None


def _dataset_problem(name: str) -> str | None:
    if "&" in name or name.startswith("*.") or name.upper() in ("NULLFILE", "*"):
        return None  # a symbol, a backward reference or a dummy: not a name to check
    base = name.split("(")[0]
    if not base:
        return "is empty"
    if len(base) > 44:
        return "is longer than 44 characters"
    for qualifier in base.split("."):
        if not _DSN_QUALIFIER.match(qualifier.upper()):
            return f"has an invalid qualifier {qualifier!r} (1 to 8 characters, starting with a letter)"
    return None


def _dd_use(disp: list[str]) -> str:
    """What a DD does to its dataset, from DISP=(status,normal,abnormal)."""
    status = (disp[0] if disp else "").upper() or "NEW"  # NEW is the default
    normal = (disp[1] if len(disp) > 1 else "").upper()
    if status == "NEW":
        return "creates"
    if normal == "DELETE":
        return "deletes"
    return {"MOD": "extends", "OLD": "updates", "SHR": "reads"}.get(status, "uses")


def analyze(text: str) -> dict[str, Any]:
    """Steps, programs, DDs and datasets of a piece of JCL, and the problems in it."""
    problems: list[dict[str, Any]] = []

    def problem(line: int, message: str) -> None:
        if len(problems) < _MAX_PROBLEMS:
            problems.append({"line": line, "problem": message})

    lines = str(text or "").replace("\r\n", "\n").replace("\r", "\n").split("\n")
    if lines and lines[-1] == "":
        lines.pop()

    # ---- pass 1: lines into statements, joining continuations, skipping in-stream data ----
    statements: list[dict[str, Any]] = []
    current: dict[str, Any] | None = None
    instream_until: str | None = None
    instream_owner: dict[str, Any] | None = None
    for number, raw in enumerate(lines, start=1):
        if "\t" in raw:
            problem(number, "has a tab character; JCL is positional, so use spaces")
        if len(raw.rstrip()) > 80:
            problem(number, f"is {len(raw.rstrip())} characters long; a JCL record holds 80")

        if instream_until is not None:
            ends = raw.startswith(instream_until) if instream_until != "//" else raw.startswith("//")
            if raw[:2] == "/*" and instream_until in ("/*", "//"):
                instream_until = None
                continue
            if not ends:
                if instream_owner is not None:
                    instream_owner["lines"] = instream_owner.get("lines", 0) + 1
                continue
            instream_until = None
            if not raw.startswith("//"):
                continue  # a custom delimiter line

        if raw.startswith("//*") or raw.strip() == "" or raw.rstrip() == "//":
            continue
        if raw.startswith("/*"):
            continue  # a delimiter or a JES2 control statement
        if not raw.startswith("//"):
            problem(number, "does not start with // and is not inside in-stream data")
            current = None
            continue

        statement_text = raw[:71].rstrip()
        if len(raw) > 71 and raw[71] != " ":
            problem(number, "has a character in column 72; code must end by column 71")

        if current is not None and current["continued"]:
            body = statement_text[2:]
            if body[:1] != " ":
                problem(number, "should continue the statement above: // then spaces, then the next parameter")
                current["continued"] = False
            else:
                if len(body) - len(body.lstrip()) > 13 and not current["in_quote"]:
                    problem(number, "continues a statement but starts past column 16, so JES reads it as a comment")
                field, continued, in_quote = _split_operands(body.lstrip(), current["in_quote"])
                current["operands"] += field
                current["continued"] = continued
                current["in_quote"] = in_quote
                current["last_line"] = number
                continue

        match = _STATEMENT.match(statement_text)
        if not match:
            name_part = statement_text[2:].split(" ")[0]
            if name_part and not re.fullmatch(rf"{_NAME}(\.{_NAME})?", name_part, re.IGNORECASE):
                problem(number, f"has an invalid name {name_part!r} (1 to 8 letters, digits, $ # @, not starting with a digit)")
            else:
                problem(number, "is not a JCL statement this reader understands")
            current = None
            continue
        name, _, operation, rest = match.groups()
        operation = operation.upper()
        if operation in ("IF", "ELSE", "ENDIF"):
            field, continued = "", False  # a condition, not parameters: nothing here to check
        else:
            field, continued, _ = _split_operands((rest or "").lstrip())
        if operation not in _OPERATIONS:
            problem(number, f"has an unknown operation {operation!r}")
        elif re.search(r"[a-z]", re.sub(r"'[^']*'", "", f"{name or ''} {match.group(3)} {field}")):
            problem(number, "has lowercase letters outside quotes; JCL is uppercase")
        current = {
            "line": number, "last_line": number, "name": (name or "").upper(), "operation": operation,
            "operands": field, "continued": continued,
            "in_quote": _balanced(field) == "has a quote that is never closed",
        }
        statements.append(current)

        if operation == "DD":
            positional, keyword = _parameters(field)
            first = positional[0].upper() if positional else ""
            if first in ("*", "DATA"):
                instream_until = _unquote(keyword["DLM"]) if "DLM" in keyword else ("/*" if first == "DATA" else "//")
                instream_owner = current
                current["instream"] = True

    # ---- pass 2: statements into a job, its steps and their DDs ----
    job: dict[str, Any] | None = None
    steps: list[dict[str, Any]] = []
    symbols: dict[str, str] = {}
    libraries: list[str] = []
    includes: list[str] = []
    datasets: dict[str, dict[str, Any]] = {}
    step: dict[str, Any] | None = None
    last_dd: dict[str, Any] | None = None
    in_proc = False
    job_cards = 0

    for st in statements:
        line, operation, name = st["line"], st["operation"], st["name"]
        if st["continued"]:
            problem(st["last_line"], "ends with a comma or an open quote, but no continuation follows")
        unbalanced = _balanced(st["operands"])
        if unbalanced and not st["continued"]:
            problem(line, f"{unbalanced}")
        positional, keyword = _parameters(st["operands"])

        if operation == "JOB":
            job_cards += 1
            if not name:
                problem(line, "is a JOB statement with no job name")
            job = {"name": name, "line": line}
            for key, label in (("CLASS", "class"), ("MSGCLASS", "msgClass"), ("NOTIFY", "notify"),
                               ("TYPRUN", "typrun"), ("REGION", "region"), ("TIME", "time")):
                if key in keyword:
                    job[label] = _unquote(keyword[key])
            if len(positional) > 1:
                job["programmer"] = _unquote(positional[1])
        elif operation == "PROC":
            in_proc = True
        elif operation == "PEND":
            in_proc = False
        elif operation == "SET":
            for key, value in keyword.items():
                symbols[key] = _unquote(value)
        elif operation == "JCLLIB":
            libraries.extend(_unquote(item) for item in _list(keyword.get("ORDER", "")) if item)
        elif operation == "INCLUDE":
            if keyword.get("MEMBER"):
                includes.append(_unquote(keyword["MEMBER"]))
        elif operation == "EXEC":
            step = {"step": name, "line": line, "dds": []}
            if in_proc:
                step["inProc"] = True
            if "PGM" in keyword:
                step["program"] = _unquote(keyword["PGM"]).upper()
            elif "PROC" in keyword:
                step["proc"] = _unquote(keyword["PROC"]).upper()
            elif positional:
                step["proc"] = _unquote(positional[0]).upper()
            else:
                problem(line, "is an EXEC statement with no PGM= and no procedure name")
            for key, label in (("PARM", "parm"), ("COND", "cond"), ("REGION", "region"), ("TIME", "time")):
                if key in keyword:
                    step[label] = _unquote(keyword[key])
            if not name:
                problem(line, "is an EXEC statement with no step name; a name makes its messages findable")
            steps.append(step)
            last_dd = None
        elif operation == "DD":
            dd: dict[str, Any] = {"dd": name.split(".")[-1] if name else (last_dd or {}).get("dd", "")}
            if name and "." in name:
                dd["overridesProcStep"] = name.split(".")[0]
            if not name:
                dd["concatenated"] = True
            dsn = keyword.get("DSN") or keyword.get("DSNAME")
            if dsn:
                dd["dataset"] = _unquote(dsn).upper()
                bad = _dataset_problem(dd["dataset"])
                if bad:
                    problem(line, f"names a dataset that {bad}: {dd['dataset']}")
            if "DISP" in keyword:
                dd["disp"] = keyword["DISP"].upper()
            if "SYSOUT" in keyword:
                dd["sysout"] = _unquote(keyword["SYSOUT"])
            if "PATH" in keyword:
                dd["path"] = _unquote(keyword["PATH"])
            if st.get("instream"):
                dd["instream"] = True
                dd["lines"] = st.get("lines", 0)
            if positional and positional[0].upper() == "DUMMY":
                dd["dummy"] = True
            if dd.get("dataset") and not dd["dataset"].startswith("&&") and not dd["dataset"].startswith("*."):
                use = _dd_use(_list(dd["disp"]) if "disp" in dd else [])
                dd["use"] = use
                entry = datasets.setdefault(dd["dataset"], {"dataset": dd["dataset"], "uses": [], "steps": []})
                if use not in entry["uses"]:
                    entry["uses"].append(use)
                if step and step["step"] and step["step"] not in entry["steps"]:
                    entry["steps"].append(step["step"])
            if step is None and (job is None or name not in ("JOBLIB", "JOBCAT", "SYSCHK")) and not in_proc:
                problem(line, f"is a DD statement ({name or 'unnamed'}) before any EXEC statement")
            elif step is not None:
                step["dds"].append(dd)
            elif job is not None:
                job.setdefault("jobDds", []).append(dd)
            last_dd = dd

    if job_cards == 0 and not in_proc and not any(st["operation"] == "PROC" for st in statements):
        problem(1, "has no JOB statement; it cannot be submitted as it stands")
    if job_cards > 1:
        problem(1, f"has {job_cards} JOB statements; each one starts a separate job")
    if not steps and statements:
        problem(statements[-1]["line"], "has no EXEC statement, so nothing would run")
    seen_steps: dict[str, int] = {}
    for item in steps:
        if item["step"] and not item.get("inProc"):
            if item["step"] in seen_steps:
                problem(item["line"], f"reuses the step name {item['step']} (first used on line {seen_steps[item['step']]})")
            seen_steps.setdefault(item["step"], item["line"])

    result: dict[str, Any] = {
        "job": job,
        "steps": steps,
        "datasets": sorted(datasets.values(), key=lambda entry: entry["dataset"]),
        "programs": sorted({s["program"] for s in steps if s.get("program")}),
        "procedures": sorted({s["proc"] for s in steps if s.get("proc")}),
        "problems": sorted(problems, key=lambda p: p["line"]),
        "lines": len(lines),
    }
    if symbols:
        result["symbols"] = symbols
    if libraries:
        result["procedureLibraries"] = libraries
    if includes:
        result["includes"] = includes
    if result["procedures"] or includes or any("&" in d for d in datasets):
        result["note"] = (
            "This JCL uses procedures, INCLUDE members or symbols. They are not expanded here, so "
            "the steps and datasets inside them are not listed."
        )
    return result


def looks_like_jcl(text: str) -> bool:
    for line in str(text or "").splitlines()[:20]:
        if line.startswith("//") and not line.startswith("//*"):
            return bool(re.match(rf"^//{_NAME}?\s+(JOB|EXEC|DD|PROC|SET|INCLUDE|JCLLIB)\b", line, re.IGNORECASE))
    return False
