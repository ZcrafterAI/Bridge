"""Why a job failed, in words an agent can act on.

Two things live here, and neither talks to the mainframe:

  explain(code)   what a completion code means: S0C7, SB37, U4038, CC 0012, JCL ERROR...
  diagnose(...)   given a job, its steps and its spool, the step that failed, the code, the
                  lines in the log that say why, and what to look at next

The table covers the codes that account for most failed batch jobs. It is a starting point for
the agent, not a replacement for the IBM messages and codes manuals; anything it does not know
it says it does not know.
"""
from __future__ import annotations

import re
from typing import Any

# code -> (what it is, the usual cause, what to check)
_SYSTEM: dict[str, tuple[str, str, list[str]]] = {
    "001": ("I/O error", "A read or write failed, or the program read past the end of a file or with the wrong record length.",
            ["The IEC020I message in the job log names the DD", "Record length and format (LRECL, RECFM) on the DD against the program's file definition"]),
    "013": ("Dataset could not be opened", "The DD's attributes conflict with the dataset or the program, or a named PDS member does not exist.",
            ["IEC141I 013-nn in the job log: the nn says which conflict (18 is member not found, 20 and 34 are block size)", "LRECL, BLKSIZE and RECFM on the DD", "That the member named on the DD exists"]),
    "0C1": ("Operation exception", "The program tried to run something that is not an instruction: often a call to a module that was never linked in, a file used before it was opened, or storage that was overwritten.",
            ["Unresolved external references in the link-edit output", "That every file is opened before it is read or written", "Table subscripts that run past the end of the table"]),
    "0C4": ("Protection exception", "The program touched storage it does not own: a subscript or index out of range, a bad pointer, or a caller and a called program that disagree about the parameters.",
            ["Subscripts and indexes against the table sizes", "The parameter lists on CALL statements against the LINKAGE SECTION of the called program", "A file read or written before OPEN or after CLOSE"]),
    "0C5": ("Addressing exception", "The program used an address that does not exist, usually from an uninitialised pointer or a subscript far out of range.",
            ["Pointers and subscripts, as for S0C4"]),
    "0C6": ("Specification exception", "An instruction was given an operand it cannot take, usually after storage was overwritten or a branch went to the wrong place.",
            ["Recent changes to the program", "Subscripts that run past the end of a table"]),
    "0C7": ("Data exception", "The program did arithmetic on a field that does not hold a valid number: blanks or text in a numeric field, an uninitialised counter, or a record layout that does not match the file.",
            ["The statement at the failing offset, and the fields it uses", "The input record that was being processed", "Whether the copybook matches the file's real layout", "A NUMERIC test, or INITIALIZE, before the arithmetic"]),
    "0C9": ("Fixed-point divide exception", "A binary division by zero, or a quotient too large for its field.",
            ["The divisor before the DIVIDE or COMPUTE", "ON SIZE ERROR on the statement"]),
    "0CB": ("Decimal divide exception", "A packed-decimal division by zero, or a quotient too large for its field.",
            ["The divisor before the DIVIDE or COMPUTE", "ON SIZE ERROR on the statement"]),
    "106": ("Program could not be loaded", "The module was found but could not be fetched: an I/O error on the library or not enough storage.",
            ["The reason code in the job log", "REGION on the step", "The load library itself"]),
    "122": ("Cancelled by the operator, with a dump", "Someone cancelled the job and asked for a dump, usually because it looked stuck or was looping.",
            ["Who cancelled it and why, before running it again"]),
    "213": ("Dataset not found on the volume", "The catalog or the DD points at a volume that does not hold the dataset.",
            ["IEC143I 213-nn in the job log", "The dataset name and VOL=SER on the DD", "Whether the dataset was deleted or moved"]),
    "222": ("Cancelled", "The job was cancelled by the operator or its owner, without a dump.",
            ["Who cancelled it and why, before running it again"]),
    "322": ("CPU time limit exceeded", "The step used more processor time than its TIME limit allows. Most often the program is looping.",
            ["Loops whose exit condition can never be met", "TIME on the JOB or EXEC statement, if the work really is that large"]),
    "413": ("Volume could not be opened", "The volume for the dataset could not be mounted or does not match the DD.",
            ["IEC145I 413-nn in the job log", "UNIT and VOL=SER on the DD"]),
    "522": ("Wait time limit exceeded", "The job waited too long without doing anything, for example for a dataset, a tape mount or a reply.",
            ["What the job was waiting for: a dataset held by another job is the usual answer"]),
    "613": ("Tape label error", "A tape could not be positioned or its label could not be read.",
            ["IEC147I 613-nn in the job log", "LABEL on the DD"]),
    "706": ("Program is not executable", "The load module was link-edited with errors and marked not executable.",
            ["The link-edit step that built the module, and its messages"]),
    "722": ("Output limit exceeded", "The job wrote more lines of output than its limit allows, often from a loop that prints.",
            ["Loops around DISPLAY or WRITE statements", "The OUTLIM or LINES limit, if the output really is that large"]),
    "737": ("End-of-volume error", "The system could not move to the next volume or the next concatenated dataset.",
            ["IEC027I 737-nn in the job log", "That every dataset in a concatenation exists"]),
    "804": ("Not enough virtual storage", "The step asked for more storage than its region allows.",
            ["REGION on the JOB or EXEC statement", "Tables or buffers that have grown"]),
    "806": ("Program not found", "The module named on EXEC PGM= or in a CALL is not in STEPLIB, JOBLIB or the system libraries.",
            ["The spelling of the program name", "STEPLIB and JOBLIB on the step", "CSV003I in the job log names the missing module", "That the compile and link-edit that builds it ran clean"]),
    "80A": ("Not enough virtual storage", "The step asked for more storage than its region allows.",
            ["REGION on the JOB or EXEC statement", "Tables or buffers that have grown"]),
    "837": ("Out of volumes", "The dataset filled its volume and there was no further volume to continue on.",
            ["IEC028I 837-nn in the job log", "The volume count on the DD"]),
    "878": ("Not enough virtual storage", "The step asked for more storage than its region allows.",
            ["REGION on the JOB or EXEC statement", "Tables or buffers that have grown"]),
    "913": ("Security violation", "The security system (RACF, ACF2 or Top Secret) refused access to a dataset or resource.",
            ["ICH408I in the job log names the user, the resource and the access that was refused", "This needs a person: ask the user or their security administrator for access. Do not try another route"]),
    "A03": ("Task ended with subtasks still running", "The program finished while tasks it had attached were still active.",
            ["That every attached subtask is detached before the program ends"]),
    "B37": ("Out of space", "The output dataset filled its volume or used all the extents it may have.",
            ["IEC030I B37-04 in the job log names the DD and the dataset", "A larger primary or secondary SPACE on the DD", "Old data in the dataset that can be cleared"]),
    "D37": ("Out of space, with no secondary allocation", "The output dataset filled its primary space and its SPACE gives no secondary amount.",
            ["IEC031I D37-04 in the job log names the DD and the dataset", "A secondary amount in SPACE on the DD, or a larger primary"]),
    "E37": ("Out of space", "The output dataset used every extent it may have, or a PDS has no room left.",
            ["IEC032I E37-04 in the job log names the DD and the dataset", "A larger SPACE on the DD", "For a PDS: compress it, or allocate a larger one or a PDSE"]),
}

_USER: dict[str, tuple[str, str, list[str]]] = {
    "4038": ("Language Environment ended the program", "The program hit a severe error that nothing handled. The CEE message just before it says what the error was.",
             ["CEE messages in SYSOUT or the job log, such as CEE3207S (data exception) or CEE3204S (protection exception)", "The traceback in CEEDUMP, which names the program and statement"]),
    "4039": ("Language Environment ended the program, with a dump", "As U4038, and a dump was written.",
             ["CEE messages in SYSOUT or the job log", "The traceback in CEEDUMP"]),
}

_RETURN_CODES = (
    (0, "Ended normally."),
    (4, "Ended with a warning. Usually acceptable, but read the messages."),
    (8, "Ended with an error. The output is probably wrong or incomplete."),
    (12, "Ended with a severe error."),
    (16, "Ended with a terminal error. The program could not continue."),
)

# Lines in a job's output that say why it failed. First match wins.
_EVIDENCE: tuple[tuple[str, str], ...] = (
    (r"\bIEF450I\b", "the step that abended and its code"),
    (r"\bIEA995I\b|COMPLETION CODE", "the abend's symptom dump"),
    (r"\bICH408I\b", "access refused by the security system"),
    (r"\bCSV003I\b|\bCSV028I\b", "a program that could not be found"),
    (r"\bIEC1[34]\dI\b|\bIEC16\dI\b|\bIEC02\dI\b", "a dataset that could not be opened"),
    (r"\bIEC03[012]I\b", "a dataset that ran out of space"),
    (r"\bIEF212I\b|\bIEF217I\b", "a dataset that was not found"),
    (r"\bIEF253I\b|\bIEF287I\b|NOT CATLGD", "a dataset that could not be catalogued"),
    (r"\bIEF344I\b|\bIEF210I\b|\bIEF272I\b|\bIEF702I\b", "an allocation that failed"),
    (r"\bIEFC\d{3}I\b|\bIEF6\d\dI\b|JCL ERROR", "an error in the JCL"),
    (r"\bCEE\d{4}[SCE]\b", "a Language Environment runtime error"),
    (r"\bIGZ\d{4}[SCEW]\b", "a COBOL runtime error"),
    (r"\bIGY[A-Z]{2}\d{4}-[SEU]\b", "a COBOL compile error"),
    (r"\bIEW\d{4}[ES]\b", "a link-edit error"),
    (r"\bIDC3\d{3}I\b", "an IDCAMS error"),
    (r"\bDSNT408I\b|SQLCODE\s*=\s*-\d+", "a Db2 SQL error"),
    (r"\bDFS\d{3,4}[AEI]\b.*ABEND|\bDFH[A-Z]{2}\d{4}\b.*ABEND", "a subsystem abend"),
    (r"\$HASP\d+.*(ABEND|JCL ERROR|CANCEL)", "how JES saw the job end"),
)
_EVIDENCE_RE = [(re.compile(pattern, re.IGNORECASE), what) for pattern, what in _EVIDENCE]
_MAX_EVIDENCE = 25

_ABEND_IN_TEXT = re.compile(
    r"ABEND[= ]S?([0-9A-F]{3})\b|SYSTEM COMPLETION CODE=([0-9A-F]{3})\b|ABEND[= ]?(U\d{4})\b"
    r"|USER COMPLETION CODE=(\d{4})\b",
    re.IGNORECASE,
)


_NAMED_ENDINGS = ("JCL ERROR", "CANCELED", "SEC ERROR", "SEC VIOL", "SYS FAIL", "CONV ERROR", "FLUSH")


def normalize_code(raw: Any) -> str:
    """S0C7, 0C7, 'ABEND S0C7', 'SB37-04', 'U4038', 'CC 0012', 'JCL ERROR' -> one spelling."""
    text = str(raw or "").strip().upper()
    if not text:
        return ""
    if "JCL" in text:
        return "JCL ERROR"
    for word in ("CANCEL", "SEC ERROR", "SEC VIOL", "SYS FAIL", "CONV ERROR", "FLUSH"):
        if word in text:
            return "CANCELED" if word == "CANCEL" else word
    text = re.sub(r"^(ABENDED|ABEND|SYSTEM|USER)[\s=]*", "", text).strip()
    if not text:
        return "ABEND"  # an abend, with the code left for the job log to give
    match = re.fullmatch(r"(?:CC|RC)?\s*=?\s*(\d{1,4})", text)
    if match and (text.startswith(("CC", "RC")) or len(match.group(1)) == 4):
        return f"CC {int(match.group(1)):04d}"
    text = text.split("-")[0].split()[0] if text else text
    if re.fullmatch(r"U\d{1,4}", text):
        return f"U{int(text[1:]):04d}"
    if re.fullmatch(r"S[0-9A-F]{3}", text):
        return text
    if re.fullmatch(r"[0-9A-F]{3}", text):
        return f"S{text}"
    return text


def explain(raw: Any) -> dict[str, Any]:
    """What a completion code means. `known` is False when the table has nothing on it."""
    code = normalize_code(raw)
    if not code:
        return {"code": "", "known": False, "meaning": "No code was given."}

    if code.startswith("CC "):
        value = int(code[3:])
        meaning = next((text for limit, text in reversed(_RETURN_CODES) if value >= limit), "")
        return {
            "code": code, "kind": "return code", "known": True, "ok": value <= 4,
            "meaning": meaning,
            "cause": "A return code is set by the program itself. 0, 4, 8, 12 and 16 are a convention, not a rule: what a value means is up to the program that set it.",
            "check": [] if value == 0 else ["The program's own messages in its output (SYSPRINT, SYSOUT)", "job.steps, to see which step set the code"],
        }
    if code == "JCL ERROR":
        return {
            "code": code, "kind": "JCL error", "known": True, "ok": False,
            "meaning": "The job did not run because its JCL is wrong.",
            "cause": "A syntax error, a dataset or program the JCL names that does not exist, or a procedure that could not be found.",
            "check": ["IEFC and IEF messages in the job's JESYSMSG output: each names the statement at fault", "jcl.analyze on the JCL, which checks its syntax without submitting it"],
        }
    if code in _NAMED_ENDINGS:
        meanings = {
            "CANCELED": ("The job was cancelled before it finished.", "By the operator, its owner or an automation rule."),
            "SEC ERROR": ("The job was refused by the security system.", "The user ID may not submit this job, or may not use something its job card names."),
            "SEC VIOL": ("The job was refused by the security system.", "The user ID may not submit this job, or may not use something its job card names."),
            "SYS FAIL": ("The system failed while the job was running.", "Not something the job did. It can usually be run again."),
            "CONV ERROR": ("The JCL could not be converted.", "A JCL error found before the job was queued to run."),
            "FLUSH": ("The step did not run.", "An earlier step failed, or a COND or IF test skipped it. Look at the step before it."),
        }
        meaning, cause = meanings[code]
        return {"code": code, "kind": "job ending", "known": True, "ok": False,
                "meaning": meaning, "cause": cause, "check": ["The job log (JESMSGLG) for the message that says who or what ended it"]}

    if code == "ABEND":
        return {"code": code, "kind": "abend", "known": False, "ok": False,
                "meaning": "The job abended; its completion code was not given.",
                "cause": "The code is in the job log.",
                "check": ["IEF450I and IEA995I in the job log (JESMSGLG), which give the code"]}
    if code.startswith("U"):
        entry = _USER.get(code[1:])
        if entry:
            title, cause, check = entry
            return {"code": code, "kind": "user abend", "known": True, "ok": False,
                    "meaning": title, "cause": cause, "check": check}
        return {
            "code": code, "kind": "user abend", "known": False, "ok": False,
            "meaning": "An abend the application or one of its subsystems issued on purpose.",
            "cause": "User abend codes are chosen by the program (or by IMS, Db2, a sort product...), so the code means what that software says it means.",
            "check": ["The program's own messages just before the abend", "The source, for where it issues this code", "The documentation of the product, when the program runs under one"],
        }
    if code.startswith("S") and code[1:] in _SYSTEM:
        title, cause, check = _SYSTEM[code[1:]]
        return {"code": code, "kind": "system abend", "known": True, "ok": False,
                "meaning": title, "cause": cause, "check": check}
    if re.fullmatch(r"S[0-9A-F]{3}", code):
        return {
            "code": code, "kind": "system abend", "known": False, "ok": False,
            "meaning": "A system abend this server has no note on.",
            "cause": "Look it up in IBM's z/OS MVS System Codes manual.",
            "check": ["The messages around the abend in the job log, which usually name the cause"],
        }
    return {"code": code, "known": False, "meaning": "Not a completion code this server recognises."}


def find_code(*texts: Any) -> str:
    """The first abend code named in any of these texts, normalized, or ''."""
    for text in texts:
        match = _ABEND_IN_TEXT.search(str(text or ""))
        if match:
            system, system2, user, user2 = match.groups()
            if system or system2:
                return f"S{(system or system2).upper()}"
            return normalize_code(user or f"U{user2}")
    return ""


def evidence(spool: list[tuple[str, str]], limit: int = _MAX_EVIDENCE) -> list[dict[str, Any]]:
    """The lines of a job's output that say why it failed, each with where it was found."""
    found: list[dict[str, Any]] = []
    seen: set[str] = set()
    for dd_name, text in spool:
        for number, line in enumerate(str(text or "").splitlines(), start=1):
            stripped = line.strip()
            if not stripped or stripped in seen:
                continue
            for pattern, what in _EVIDENCE_RE:
                if pattern.search(stripped):
                    seen.add(stripped)
                    found.append({"dd": dd_name, "line": number, "text": stripped[:200], "shows": what})
                    break
            if len(found) >= limit:
                return found
    return found


def ended_badly(return_code: str, max_rc: int = 4) -> bool:
    code = normalize_code(return_code)
    if not code:
        return False
    if code.startswith("CC "):
        return int(code[3:]) > max_rc
    return True


def diagnose(
    job: dict[str, Any], steps: list[dict[str, Any]], spool: list[tuple[str, str]], max_rc: int = 4,
) -> dict[str, Any]:
    """Put a job's status, steps and output together into one answer."""
    status = str(job.get("status") or "").upper()
    return_code = str(job.get("returnCode") or "")
    result: dict[str, Any] = {**job, "steps": steps}

    if status and status != "OUTPUT":
        running = next((s.get("step") for s in steps if s.get("active")), None)
        result["finished"] = False
        result["summary"] = (
            f"The job has not finished (status {status})"
            + (f"; step {running} is running." if running else ".")
            + " Use job.wait, then ask again."
        )
        return result

    result["finished"] = True
    failed_step = next(
        (s for s in steps if ended_badly(str(s.get("completion") or ""), max_rc)), None,
    )
    code = normalize_code(return_code)
    if failed_step and (not code or code.startswith("CC ")):
        code = normalize_code(failed_step.get("completion"))
    if not re.fullmatch(r"S[0-9A-F]{3}|U\d{4}|CC \d{4}", code) and code not in _NAMED_ENDINGS:
        # the job's own code may only say ABEND: the step or the log has the real one
        code = find_code(return_code, (failed_step or {}).get("completion"), *[t for _, t in spool]) or code
    result["ok"] = not ended_badly(return_code, max_rc) and failed_step is None

    if result["ok"]:
        result["summary"] = f"The job ended normally ({return_code or 'no return code'})."
        return result

    explanation = explain(code or return_code)
    lines = evidence(spool)
    result["code"] = explanation.get("code") or return_code
    if failed_step:
        result["failedStep"] = failed_step
    # what to check goes in nextSteps, once
    result["explanation"] = {k: v for k, v in explanation.items() if k not in ("code", "ok", "check")}
    result["evidence"] = lines

    where = ""
    if failed_step:
        where = f" in step {failed_step.get('step')}"
        if failed_step.get("program"):
            where += f" (program {failed_step['program']})"
    result["summary"] = (
        f"The job failed{where} with {result['code'] or 'no code given'}: "
        f"{explanation.get('meaning', '').rstrip('.')}."
    )
    next_steps = list(explanation.get("check") or [])
    if not lines:
        next_steps.append("No telling message was found in the output: search it with job.output and searchText")
    skipped = [s.get("step") for s in steps if normalize_code(s.get("completion")) == "FLUSH"]
    if skipped:
        next_steps.append(f"Steps that did not run because of the failure: {', '.join(str(s) for s in skipped)}")
    result["nextSteps"] = next_steps
    return result
