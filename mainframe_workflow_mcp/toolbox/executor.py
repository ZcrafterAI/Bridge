"""Dispatch layer. Real package's `executor.LocalToolExecutor`.

Contract, per this repo's tests and proxy.py:
  * `await execute(call)` where call = {"id", "name", "input", optional "approved"}
  * returns {"status": "ok", "data": ...} or {"status": "error", "error": {...}}
  * calls `logger.log(entry)` once per call, with the entry shape
    ActionLogSink consumes: id / tool / target / status / timestamp / summary
    / input / diffHash.
"""
from __future__ import annotations

import hashlib
import re
from datetime import datetime, timezone
from typing import Any

from ..clients import diagnosis as _diagnosis
from ..clients import jcl as _jcl
from .contract import METHODS, get_tool_definition, list_tool_definitions

# What to do about a failure, when the message makes it clear. First match wins.
_HINTS: tuple[tuple[str, str], ...] = (
    (r"diff does not apply|context mismatch|hunks out of order|no hunks found|malformed hunk",
     "The member is not what the diff expects. Read it again and build the diff against its "
     "text as it is now; member.preview checks a diff without changing anything."),
    (r"\b401\b|unauthori[sz]ed|password.*(expired|invalid)|not authenticated",
     "z/OSMF refused the sign-in. The password may have expired or the profile may be wrong. "
     "This needs the person: they can check with `zowe zosmf check status`."),
    (r"\b403\b|forbidden|ICH408I|not authori[sz]ed|insufficient (access|authority)|\bSEC ",
     "The user ID is not allowed to do this. That is the site's security rules at work: tell "
     "the person, who can ask for access. Do not try another route."),
    (r"truncat|record length|lrecl|too long",
     "A line is probably longer than the dataset's record length. member.preview shows which lines."),
    (r"migrat|\bARC\d{4}I\b|hrecall",
     "The dataset may be migrated to archive storage. dataset.info shows it; dataset.recall "
     "(a gated change) brings it back."),
    (r"in use|\bENQ\b|being edited|IEC\d{3}I.*EXCLUSIVE|ISRZ002|dataset is busy|resource (is )?busy",
     "Someone or some job has it open. Wait and try again, or ask the person who is editing it."),
    (r"timed out|timeout",
     "z/OSMF did not answer in time. A busy system or a dataset being recalled can do this; "
     "try again, or raise MAINFRAME_WORKFLOW_HTTP_TIMEOUT_SECONDS."),
    (r"certificate|SSL|TLS",
     "The connection's certificate was not accepted. This is the person's to settle, in their "
     "Zowe profile's rejectUnauthorized setting."),
    (r"connection (refused|reset|aborted)|max retries|name or service not known|nodename nor servname|"
     r"failed to establish|could not connect|network is unreachable",
     "z/OSMF could not be reached. Check the host and port in the profile, and that the "
     "network or VPN is up. connection.verify tests it."),
    (r"\b404\b|not found|not in catalog|not cataloged|no such|does not exist|IDC3012I",
     "Check the name: dataset.list, member.list, uss.list and job.list show what exists."),
    (r"\b500\b|internal server error",
     "z/OSMF failed inside. The message above usually names the cause; if it does not, try "
     "again once before reporting it."),
)
_HINT_RE = [(re.compile(pattern, re.IGNORECASE), hint) for pattern, hint in _HINTS]


def hint_for(message: str) -> str | None:
    """What an agent should do about this failure, or None when the message does not say."""
    for pattern, hint in _HINT_RE:
        if pattern.search(message):
            return hint
    return None


def _search_catalog(query: str) -> list[dict[str, Any]]:
    """Tools whose name or description holds the query, or failing that most of its words."""
    q = query.lower().strip()
    definitions = list_tool_definitions()

    def entry(d: dict[str, Any]) -> dict[str, Any]:
        return {"name": d["name"], "description": d["description"], "approval": d["approval"]}

    whole = [entry(d) for d in definitions if q in d["name"].lower() or q in d["description"].lower()]
    words = [w for w in re.findall(r"[a-z0-9]+", q) if len(w) > 2]
    if whole or not words:
        return whole
    scored = []
    for d in definitions:
        text = f"{d['name']} {d['description']}".lower()
        score = sum(1 for w in words if w in text)
        if score:
            scored.append((score, entry(d)))
    scored.sort(key=lambda pair: -pair[0])
    return [item for _, item in scored[:10]]


def _target(tool: str, tool_input: dict[str, Any]) -> str:
    """Human-readable object the call acted on — what shows in the audit log."""
    ds = tool_input.get("dataset") or tool_input.get("sourceDataset")
    mem = tool_input.get("member") or tool_input.get("sourceMember")
    if ds and mem:
        return f"{ds}({mem})"
    if ds:
        return str(ds)
    if tool_input.get("jobId"):
        return str(tool_input["jobId"])
    if tool_input.get("path"):
        return str(tool_input["path"])
    if tool_input.get("command"):
        return str(tool_input["command"])[:120]
    if tool_input.get("pattern"):
        return str(tool_input["pattern"])
    return tool


class LocalToolExecutor:
    def __init__(self, client: Any, logger: Any = None) -> None:
        self.client = client
        self.logger = logger

    def _log(self, call_id: str, tool: str, tool_input: dict, status: str,
             summary: str, diff_hash: str | None = None) -> None:
        if self.logger is None:
            return
        self.logger.log({
            "id": call_id,
            "tool": tool,
            "target": _target(tool, tool_input),
            "status": status,
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "summary": summary,
            "input": tool_input,
            **({"diffHash": diff_hash} if diff_hash else {}),
        })

    async def execute(self, call: dict[str, Any]) -> dict[str, Any]:
        tool = call.get("name", "")
        tool_input = dict(call.get("input") or {})
        call_id = call.get("id", "")

        definition = get_tool_definition(tool)
        if definition is None:
            self._log(call_id, tool, tool_input, "error", f"Unknown tool {tool}.")
            return {"status": "error",
                    "error": {"code": "UNKNOWN_TOOL", "message": f"No such tool: {tool}"}}

        # A mutating tool must never reach the client without the gate's
        # approval flag — the whole point of the workflow server.
        if definition["approval"] == "required" and not call.get("approved"):
            self._log(call_id, tool, tool_input, "error", f"{tool} called without approval.")
            return {"status": "error",
                    "error": {"code": "NOT_APPROVED",
                              "message": f"{tool} is a mutating tool and was not approved"}}

        # catalog search is answered here, not on the mainframe
        if tool == "zowe.tools.search":
            q = str(tool_input.get("query", ""))
            hits = _search_catalog(q)
            self._log(call_id, tool, tool_input, "ok", f"{len(hits)} tools matched {q.lower()!r}.")
            return {"status": "ok", "data": {"tools": hits}}

        # these two read nothing from the mainframe, so they work with no connection at all
        if tool == "abend.explain":
            self._log(call_id, tool, tool_input, "ok", f"{tool} completed.")
            return {"status": "ok", "data": _diagnosis.explain(tool_input.get("code"))}
        if tool == "jcl.analyze" and str(tool_input.get("jcl") or "").strip():
            self._log(call_id, tool, tool_input, "ok", f"{tool} completed.")
            return {"status": "ok", "data": {"source": "inline", **_jcl.analyze(str(tool_input["jcl"]))}}

        if tool == "zowe.capabilities.list":
            want = str(tool_input.get("approval") or "").strip()
            caps = [{"name": d["name"], "approval": d["approval"],
                     "description": d["description"]}
                    for d in list_tool_definitions()
                    if not want or d["approval"] == want]
            self._log(call_id, tool, tool_input, "ok", f"{len(caps)} tools listed.")
            return {"status": "ok", "data": {"tools": caps}}

        method = getattr(self.client, METHODS[tool], None)
        if method is None:
            self._log(call_id, tool, tool_input, "error", f"{tool} unimplemented on client.")
            return {"status": "error",
                    "error": {"code": "UNIMPLEMENTED",
                              "message": f"Client has no handler for {tool}"}}

        diff_hash = None
        if tool_input.get("unifiedDiff"):
            diff_hash = hashlib.sha256(
                str(tool_input["unifiedDiff"]).encode()).hexdigest()[:16]

        try:
            data = await method(tool_input)
        except NotImplementedError as exc:
            self._log(call_id, tool, tool_input, "error", str(exc), diff_hash)
            return {"status": "error", "error": {"code": "UNSUPPORTED", "message": str(exc)}}
        except Exception as exc:  # surfaced to the agent, never swallowed
            msg = f"{type(exc).__name__}: {exc}"
            self._log(call_id, tool, tool_input, "error", msg, diff_hash)
            error = {"code": "TOOL_FAILED", "message": msg}
            hint = hint_for(msg)
            if hint:
                error["hint"] = hint
            return {"status": "error", "error": error}

        self._log(call_id, tool, tool_input, "ok", f"{tool} completed.", diff_hash)
        return {"status": "ok", "data": data}
