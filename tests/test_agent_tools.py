"""The tools built around what an agent needs from a mainframe: why a job failed in one call,
a job run to its end, JCL read without submitting it, an edit checked before it is approved,
and reads narrowed to the lines that matter."""
import pytest
from fastmcp import Client, FastMCP

import mainframe_workflow_mcp.server as server
from mainframe_workflow_mcp._toolbox import LocalToolExecutor, list_tool_definitions
from mainframe_workflow_mcp.clients import diagnosis, jcl, preflight
from mainframe_workflow_mcp.clients.zowe_sdk import ZoweSdkMainframeClient, _excerpt
from mainframe_workflow_mcp.db import RequestStore
from mainframe_workflow_mcp.demo import start_demo_mainframe
from mainframe_workflow_mcp.plan_steps import PlanStepError, step_matches, validate_steps
from mainframe_workflow_mcp.proxy import register_zcrafter_tools
from mainframe_workflow_mcp.requests import RequestManager
from mainframe_workflow_mcp.toolbox.executor import hint_for
from tests.test_zowe_sdk_client import make_client

DEFS = list_tool_definitions()


@pytest.fixture
def client():
    demo, port = start_demo_mainframe()
    yield ZoweSdkMainframeClient(
        "default",
        {"host_url": f"127.0.0.1:{port}", "user": "IBMUSER", "password": "demo",
         "ssl_verification": False, "protocol": "http"},
        timeout_seconds=10,
    )
    demo.shutdown()
    demo.server_close()


# ------------------------------------------------------------ completion codes

@pytest.mark.parametrize("raw, code", [
    ("S0C7", "S0C7"), ("0c7", "S0C7"), ("ABEND S0C7", "S0C7"), ("ABENDED S806", "S806"),
    ("ABEND=S0C7 U0000", "S0C7"), ("SB37-04", "SB37"), ("U4038", "U4038"), ("ABEND U0016", "U0016"),
    ("CC 0012", "CC 0012"), ("0000", "CC 0000"), ("RC=8", "CC 0008"), ("JCL ERROR", "JCL ERROR"),
    ("CANCELED", "CANCELED"), ("", ""),
])
def test_a_code_is_understood_however_it_is_written(raw, code):
    assert diagnosis.normalize_code(raw) == code


def test_explaining_a_code_says_what_it_is_and_what_to_check():
    s0c7 = diagnosis.explain("0C7")
    assert s0c7["known"] and s0c7["kind"] == "system abend" and s0c7["meaning"] == "Data exception"
    assert "NUMERIC" in " ".join(s0c7["check"])
    assert diagnosis.explain("SB37-04")["meaning"] == "Out of space"
    assert diagnosis.explain("S913")["meaning"] == "Security violation"
    assert diagnosis.explain("CC 0000")["ok"] is True
    assert diagnosis.explain("CC 0012")["ok"] is False
    assert "jcl.analyze" in " ".join(diagnosis.explain("JCL ERROR")["check"])


def test_a_code_the_table_does_not_hold_is_not_made_up():
    assert diagnosis.explain("S999")["known"] is False
    user = diagnosis.explain("U0999")
    assert user["known"] is False and "chosen by the program" in user["cause"]
    assert diagnosis.explain("banana")["known"] is False


# ------------------------------------------------------------ diagnosing a job

def test_diagnosis_names_the_step_the_code_and_the_lines_that_say_why():
    result = diagnosis.diagnose(
        {"jobId": "JOB1", "jobName": "PAYRUN", "status": "OUTPUT", "returnCode": "ABEND S0C7"},
        [{"step": "SORT", "program": "SORT", "completion": "CC 0000"},
         {"step": "CALC", "program": "PAYCALC", "completion": "ABEND S0C7"},
         {"step": "PRINT", "program": "REPORT", "completion": "FLUSH"}],
        [("JESMSGLG", "noise\nIEF450I PAYRUN CALC - ABEND=S0C7 U0000 REASON=00000000\nnoise\n")],
    )
    assert result["ok"] is False and result["code"] == "S0C7"
    assert result["failedStep"]["step"] == "CALC"
    assert result["summary"] == "The job failed in step CALC (program PAYCALC) with S0C7: Data exception."
    assert result["evidence"] == [{
        "dd": "JESMSGLG", "line": 2, "shows": "the step that abended and its code",
        "text": "IEF450I PAYRUN CALC - ABEND=S0C7 U0000 REASON=00000000",
    }]
    assert any("PRINT" in step for step in result["nextSteps"])


def test_diagnosis_finds_the_code_in_the_log_when_the_job_only_says_abend():
    result = diagnosis.diagnose(
        {"status": "OUTPUT", "returnCode": "ABEND"}, [],
        [("JESMSGLG", "IEA995I SYMPTOM DUMP OUTPUT  SYSTEM COMPLETION CODE=806 REASON CODE=00000004\n"
                      "CSV003I REQUESTED MODULE PAYCALX NOT FOUND\n")],
    )
    assert result["code"] == "S806" and result["explanation"]["meaning"] == "Program not found"
    assert [e["shows"] for e in result["evidence"]] == [
        "the abend's symptom dump", "a program that could not be found",
    ]


def test_diagnosis_of_a_jcl_error_a_high_return_code_a_clean_job_and_a_running_one():
    jcl_error = diagnosis.diagnose(
        {"status": "OUTPUT", "returnCode": "JCL ERROR"}, [],
        [("JESYSMSG", "IEFC605I UNIDENTIFIED OPERATION FIELD\n")],
    )
    assert jcl_error["code"] == "JCL ERROR" and jcl_error["evidence"][0]["shows"] == "an error in the JCL"

    high = diagnosis.diagnose(
        {"status": "OUTPUT", "returnCode": "CC 0012"},
        [{"step": "COMPILE", "program": "IGYCRCTL", "completion": "CC 0012"}],
        [("SYSPRINT", "IGYPS2121-S   'WS-TOTAL' was not defined as a data-name.\n")],
    )
    assert high["ok"] is False and high["failedStep"]["step"] == "COMPILE"
    assert high["evidence"][0]["shows"] == "a COBOL compile error"

    warning = diagnosis.diagnose({"status": "OUTPUT", "returnCode": "CC 0004"}, [], [])
    assert warning["ok"] is True and "evidence" not in warning
    assert diagnosis.diagnose({"status": "OUTPUT", "returnCode": "CC 0004"}, [], [], max_rc=0)["ok"] is False

    running = diagnosis.diagnose(
        {"status": "ACTIVE"}, [{"step": "CALC", "active": True}], [],
    )
    assert running["finished"] is False and "step CALC is running" in running["summary"]


@pytest.mark.anyio
async def test_job_diagnose_on_the_demo_job(client):
    result = await client.diagnose_job({"jobId": "JOB00042"})
    assert result["code"] == "S0C7" and result["failedStep"]["program"] == "PAYCALC"
    assert any("IEF450I" in line["text"] for line in result["evidence"])
    assert result["evidence"][0]["dd"] == "JES2.JESMSGLG"


# ------------------------------------------------------------ running a job to its end

@pytest.mark.anyio
async def test_job_run_submits_waits_and_reports_the_failure_then_the_fix(client):
    failed = await client.run_job({"dataset": "IBMUSER.DEMO.JCL(PAYRUN)"})
    assert failed["finished"] is True and failed["ok"] is False and failed["code"] == "S0C7"
    assert failed["jobId"] == "JOB00043"

    source = (await client.read_member({"dataset": "IBMUSER.DEMO.COBOL", "member": "PAYCALC"}))["content"]
    await client.write_member({
        "dataset": "IBMUSER.DEMO.COBOL", "member": "PAYCALC",
        "content": source.replace("           COMPUTE", "           IF WS-HOURS NOT NUMERIC MOVE ZERO TO WS-HOURS.\n           COMPUTE"),
    })
    fixed = await client.run_job({"dataset": "IBMUSER.DEMO.JCL(PAYRUN)"})
    assert fixed["ok"] is True and fixed["returnCode"] == "CC 0000"
    assert fixed["summary"] == "The job ended normally (CC 0000)."
    assert "evidence" not in fixed


@pytest.mark.anyio
async def test_job_run_says_so_when_the_job_is_still_running_and_does_not_submit_twice():
    fake = make_client()
    submitted = []
    fake._jobs.submit_plaintext = lambda jcl_text: submitted.append(jcl_text) or {"jobname": "LONGJOB", "jobid": "JOB00777"}
    fake._jobs.get_job_status = lambda name, job_id: {"jobname": name, "jobid": job_id, "status": "ACTIVE"}
    result = await fake.run_job({"jcl": "//LONGJOB JOB\n//S EXEC PGM=IEFBR14\n", "waitSeconds": 0})
    assert result["finished"] is False and result["jobId"] == "JOB00777" and result["status"] == "ACTIVE"
    assert "do not run it again" in result["summary"]
    assert len(submitted) == 1


# ------------------------------------------------------------ reading JCL

GOOD_JCL = """\
//PAYRUN   JOB (ACCT),'PAY ROLL',CLASS=A,MSGCLASS=X,
//             NOTIFY=&SYSUID
//* nightly payroll
//         SET HLQ=PAY.TEST
//COMP     EXEC IGYWCL,PARM.COBOL='LIB,MAP'
//COBOL.SYSIN DD DSN=&HLQ..COBOL(PAYCALC),DISP=SHR
//CALC     EXEC PGM=PAYCALC,COND=(4,LT)
//STEPLIB  DD DSN=PAY.TEST.LOAD,DISP=SHR
//         DD DSN=PAY.PROD.LOAD,DISP=SHR
//OUT      DD DSN=PAY.TEST.REPORT,DISP=(NEW,CATLG,DELETE),
//            SPACE=(TRK,(5,1)),DCB=(RECFM=FB,LRECL=133)
//OLD      DD DSN=PAY.TEST.WORK,DISP=(OLD,DELETE)
//SYSIN    DD *
  SORT FIELDS=(1,6,CH,A)
  this line is data, not jcl
/*
//SYSOUT   DD SYSOUT=*
//         IF (CALC.RC = 0) THEN
//CLEAN    EXEC PGM=IEFBR14
//         ENDIF
"""


def test_jcl_is_read_into_its_job_steps_and_datasets():
    result = jcl.analyze(GOOD_JCL)
    assert result["problems"] == []
    assert result["job"] == {"name": "PAYRUN", "line": 1, "class": "A", "msgClass": "X",
                             "notify": "&SYSUID", "programmer": "PAY ROLL"}
    assert [(s["step"], s.get("program"), s.get("proc")) for s in result["steps"]] == [
        ("COMP", None, "IGYWCL"), ("CALC", "PAYCALC", None), ("CLEAN", "IEFBR14", None),
    ]
    assert result["steps"][1]["cond"] == "(4,LT)"
    uses = {d["dataset"]: d["uses"] for d in result["datasets"]}
    assert uses == {
        "&HLQ..COBOL(PAYCALC)": ["reads"], "PAY.TEST.LOAD": ["reads"], "PAY.PROD.LOAD": ["reads"],
        "PAY.TEST.REPORT": ["creates"], "PAY.TEST.WORK": ["deletes"],
    }
    calc = {d["dd"]: d for d in result["steps"][1]["dds"] if not d.get("concatenated")}
    assert calc["SYSIN"] == {"dd": "SYSIN", "instream": True, "lines": 2}
    assert calc["SYSOUT"] == {"dd": "SYSOUT", "sysout": "*"}
    assert result["symbols"] == {"HLQ": "PAY.TEST"}
    assert result["programs"] == ["IEFBR14", "PAYCALC"] and result["procedures"] == ["IGYWCL"]
    assert "not expanded" in result["note"]


def test_jcl_problems_are_reported_by_line():
    bad = (
        "//bad job (1)\n"
        "//STEP1 EXEC\n"
        "//DD1 DD DSN=TOOLONGQUALIFIER.X,DISP=SHR,\n"
        "//S2 EXEC PGM=X,PARM=(A\n"
        "//TOOLONGNAME DD DUMMY\n"
        "hello\n"
        "//S2 EXEC PGM=Y\t\n"
    ) + "//DD2 DD DSN=A.B,DISP=SHR".ljust(71) + "X\n"
    found = {(p["line"], p["problem"].split(";")[0].split(":")[0]) for p in jcl.analyze(bad)["problems"]}
    assert (1, "has lowercase letters outside quotes") in found
    assert (2, "is an EXEC statement with no PGM= and no procedure name") in found
    assert (3, "names a dataset that has an invalid qualifier 'TOOLONGQUALIFIER' (1 to 8 characters, starting with a letter)") in found
    assert (4, "should continue the statement above") in found
    assert (4, "has a ( that is never closed") in found
    assert (5, "has an invalid name 'TOOLONGNAME' (1 to 8 letters, digits, $ # @, not starting with a digit)") in found
    assert (6, "does not start with // and is not inside in-stream data") in found
    assert (7, "has a tab character") in found
    assert (7, "reuses the step name S2 (first used on line 4)") in found
    assert (8, "has a character in column 72") in found


def test_jcl_with_no_job_card_or_no_step_cannot_run():
    assert "has no JOB statement" in jcl.analyze("//S1 EXEC PGM=IEFBR14\n")["problems"][0]["problem"]
    problems = [p["problem"] for p in jcl.analyze("//J JOB (A)\n")["problems"]]
    assert any("no EXEC statement" in p for p in problems)
    # a procedure is not a job, and sequence numbers in columns 73 to 80 are fine
    proc = "//MYPROC PROC\n//S1 EXEC PGM=IEFBR14\n//       PEND\n"
    assert jcl.analyze(proc)["problems"] == []
    numbered = "//J JOB (A)".ljust(72) + "00010000\n" + "//S1 EXEC PGM=IEFBR14".ljust(72) + "00020000\n"
    assert jcl.analyze(numbered)["problems"] == []


@pytest.mark.anyio
async def test_jcl_analyze_reads_a_member(client):
    result = await client.analyze_jcl({"dataset": "IBMUSER.DEMO.JCL", "member": "PAYRUN"})
    assert result["source"] == "IBMUSER.DEMO.JCL(PAYRUN)" and result["problems"] == []
    assert result["programs"] == ["PAYCALC"]
    assert [d["dataset"] for d in result["datasets"]] == ["IBMUSER.DEMO.LOAD", "IBMUSER.DEMO.TIMECARD"]


# ------------------------------------------------------------ looking before writing

def test_text_a_mainframe_cannot_take_is_caught_before_it_is_written():
    text = (
        "       IDENTIFICATION DIVISION.\n"
        "           MOVE ‘A’ TO WS-FLAG — " + "X" * 60 + "\n"
        "\tDISPLAY 'TAB'.\n"
        "DISPLAY 'TOO FAR LEFT'.\n"
    )
    problems = {p["problem"]: p for p in preflight.check_text(text, record_length=80, record_format="FB")}
    assert problems["1 line(s) are longer than the dataset's record length of 80"]["lines"] == [2]
    assert problems["1 line(s) contain tab characters"]["lines"] == [3]
    odd = problems["3 character(s) have no place in the mainframe's code page"]
    assert "U+2018 on line 2 (use \"'\")" in odd["detail"] and "U+2014" in odd["detail"]
    assert problems["1 COBOL line(s) have code past column 72"]["lines"] == [2]
    assert 4 in problems["2 COBOL line(s) have code in column 7, the indicator column"]["lines"]


def test_clean_text_and_variable_records_and_jcl():
    clean = "       IDENTIFICATION DIVISION.\n       PROGRAM-ID. A.\n"
    assert preflight.check_text(clean, record_length=80, record_format="FB") == []
    # a variable-length record gives up four bytes to its length
    assert preflight.check_text("X" * 77, record_length=80, record_format="VB")[0]["problem"].endswith("of 76")
    assert preflight.check_text("X" * 300) == []  # nothing known about the dataset: nothing claimed
    found = preflight.check_text("//J JOB (A)\n//S1 EXEC\n", record_length=80, record_format="FB")
    assert found[0]["problem"] == "JCL line 2 is an EXEC statement with no PGM= and no procedure name"


@pytest.mark.anyio
async def test_member_preview_shows_the_diff_and_the_problems_and_changes_nothing(client):
    target = {"dataset": "IBMUSER.DEMO.COBOL", "member": "PAYCALC"}
    before = (await client.read_member(target))["content"]
    good = before.replace("           COMPUTE", "           IF WS-HOURS NOT NUMERIC MOVE ZERO TO WS-HOURS.\n           COMPUTE")

    preview = await client.preview_member({**target, "content": good})
    assert preview["ok"] is True and preview["problems"] == [] and preview["exists"] is True
    assert (preview["linesAdded"], preview["linesRemoved"], preview["recordLength"]) == (1, 0, 80)
    assert "+           IF WS-HOURS NOT NUMERIC MOVE ZERO TO WS-HOURS." in preview["diff"]

    bad = await client.preview_member({**target, "content": before.replace("GOBACK.", "GOBACK. " + "*" * 70)})
    assert bad["ok"] is False and "record length of 80" in bad["problems"][0]["problem"]

    same = await client.preview_member({**target, "content": before})
    assert same["changes"] is False and "changes nothing" in same["note"]

    new = await client.preview_member({"dataset": "IBMUSER.DEMO.COBOL", "member": "NEWPGM", "content": good})
    assert new["exists"] is False and "creates it" in new["note"]

    assert (await client.read_member(target))["content"] == before


@pytest.mark.anyio
async def test_member_preview_checks_a_diff_applies(client):
    target = {"dataset": "IBMUSER.DEMO.COBOL", "member": "PAYCALC"}
    applies = await client.preview_member({**target, "unifiedDiff": (
        "@@ -10,1 +10,2 @@\n"
        "+           IF WS-HOURS NOT NUMERIC MOVE ZERO TO WS-HOURS.\n"
        "            COMPUTE WS-PAY = WS-HOURS * WS-RATE.\n"
    )})
    assert applies["applies"] is True and applies["ok"] is True and applies["linesAdded"] == 1

    stale = await client.preview_member({**target, "unifiedDiff": "@@ -1,1 +1,1 @@\n-not there\n+x\n"})
    assert stale["applies"] is False and stale["ok"] is False
    assert "does not apply" in stale["problems"][0]["problem"]

    missing = await client.preview_member({"dataset": "IBMUSER.DEMO.COBOL", "member": "NOPE", "unifiedDiff": "@@ -1 +1 @@\n-a\n+b\n"})
    assert missing["exists"] is False and missing["applies"] is False

    with pytest.raises(ValueError, match="either content"):
        await client.preview_member(target)


# ------------------------------------------------------------ narrower reads

TEXT = "\n".join(f"line {n}" for n in range(1, 21))


def test_a_range_of_lines_comes_back_as_it_is():
    result = _excerpt(TEXT, {"startLine": 5, "endLine": 7})
    assert result == {"totalLines": 20, "startLine": 5, "endLine": 7, "returnedLines": 3,
                      "content": "line 5\nline 6\nline 7"}
    assert _excerpt(TEXT, {"startLine": 19})["content"] == "line 19\nline 20"
    assert _excerpt(TEXT, {"endLine": 2})["content"] == "line 1\nline 2"
    past = _excerpt(TEXT, {"startLine": 50})
    assert past["content"] == "" and past["returnedLines"] == 0


def test_a_search_can_bring_the_lines_around_each_match():
    result = _excerpt(TEXT, {"searchText": "line 1", "regex": True, "contextLines": 1,
                             "caseSensitive": True, "endLine": 12, "startLine": 1})
    assert result["matchCount"] == 4  # 1, 10, 11, 12
    assert result["content"].split("\n") == [
        "1: line 1", "2- line 2", "--", "9- line 9", "10: line 10", "11: line 11", "12: line 12",
    ]
    exact = _excerpt(TEXT, {"searchText": "line 7", "contextLines": 2})
    assert exact["content"].split("\n") == ["5- line 5", "6- line 6", "7: line 7", "8- line 8", "9- line 9"]
    # line numbers are the file's own, also inside a range
    assert _excerpt(TEXT, {"searchText": "line 15", "startLine": 10})["content"] == "15: line 15"


def test_long_job_output_is_cut_and_says_how_to_get_the_rest():
    capped = _excerpt(TEXT, {}, default_max=5)
    assert capped["truncated"] is True and capped["returnedLines"] == 5 and capped["totalLines"] == 20
    assert "startLine" in capped["note"]
    assert _excerpt(TEXT, {"maxLines": 50}, default_max=5) == {"content": TEXT}
    assert _excerpt("short\noutput", {}, default_max=5) == {"content": "short\noutput"}
    assert "note" not in _excerpt(TEXT, {"maxLines": 3})


@pytest.mark.anyio
async def test_job_output_can_be_one_dd_or_one_step(client):
    jcl_only = await client.get_job_output({"jobId": "JOB00042", "ddName": "jesjcl"})
    assert jcl_only["content"].startswith("//PAYRUN   JOB") and "HASP" not in jcl_only["content"]
    assert len(jcl_only["spoolFiles"]) == 3
    nothing = await client.get_job_output({"jobId": "JOB00042", "stepName": "NOSUCH"})
    assert nothing["content"] == "" and "No spool file matched" in nothing["note"]


@pytest.mark.anyio
async def test_member_search_limit_caps_matches_not_members(client):
    result = await client.search_members({"dataset": "IBMUSER.DEMO.COBOL", "searchString": "DIVISION", "limit": 3})
    assert len(result["matches"]) == 3 and result["truncated"] is True
    assert result["membersSearched"] == 2 and result["membersTotal"] == 2
    everything = await client.search_members({"dataset": "IBMUSER.DEMO.COBOL", "searchString": "TC-HOURS"})
    assert "truncated" not in everything and everything["matches"][0]["member"] == "PAYCALC"
    only = await client.search_members({"dataset": "IBMUSER.DEMO.COBOL", "searchString": "DIVISION", "pattern": "HEL*"})
    assert {m["member"] for m in only["matches"]} == {"HELLO"} and only["membersTotal"] == 1


@pytest.mark.anyio
async def test_dataset_info_asks_zosmf_for_the_attributes():
    fake = make_client()
    url = "https://host:10443/zosmf/restfiles/ds"
    fake._handler.payloads[("GET", url)] = {"items": [
        {"dsname": "HLQ.SRC.OLD", "dsorg": "PS"},
        {"dsname": "HLQ.SRC", "dsorg": "PO-E", "recfm": "FB", "lrecl": "80", "blksz": "32720", "vol": "VOL001", "migr": "NO"},
    ]}
    result = await fake.get_dataset_info({"dataset": "hlq.src"})
    call = fake._handler.calls[-1]
    assert call["args"]["headers"]["X-IBM-Attributes"] == "base" and call["args"]["params"] == {"dslevel": "HLQ.SRC"}
    assert result == {"dataSet": {"name": "HLQ.SRC", "organization": "PO-E", "recordFormat": "FB",
                                  "recordLength": "80", "blockSize": "32720", "volume": "VOL001", "migrated": "NO"}}
    with pytest.raises(LookupError, match="HLQ.NOPE was not found"):
        await fake.get_dataset_info({"dataset": "HLQ.NOPE"})


# ------------------------------------------------------------ the executor: offline answers, hints

class NoMainframe:
    """A client that fails the moment anything reaches for the mainframe."""

    def __getattr__(self, name):
        raise AssertionError(f"{name} reached for the mainframe")


class FailingClient:
    def __init__(self, error):
        self.error = error

    async def read_member(self, input):
        raise self.error


@pytest.mark.anyio
async def test_explaining_a_code_and_reading_inline_jcl_need_no_mainframe():
    executor = LocalToolExecutor(NoMainframe())
    explained = await executor.execute({"id": "1", "name": "abend.explain", "input": {"code": "SB37"}})
    assert explained["status"] == "ok" and explained["data"]["meaning"] == "Out of space"
    analyzed = await executor.execute({"id": "2", "name": "jcl.analyze", "input": {"jcl": "//J JOB (A)\n//S EXEC PGM=IEFBR14\n"}})
    assert analyzed["data"]["source"] == "inline" and analyzed["data"]["programs"] == ["IEFBR14"]


@pytest.mark.parametrize("message, expect", [
    ("RuntimeError: z/OSMF answered 401 for PUT /tsoApp/v1/tso: Unauthorized", "refused the sign-in"),
    ("ValueError: diff does not apply: expected 'A' at line 3, found 'B'", "member.preview"),
    ("UnexpectedStatus: The status code from z/OSMF was: 404", "dataset.list"),
    ("TimeoutError: z/OSMF HTTP call timed out after 30.0s", "did not answer in time"),
    ("RuntimeError: Truncation of a record occurred during an I/O operation", "member.preview"),
    ("ConnectionError: HTTPSConnectionPool(host='h'): Max retries exceeded", "could not be reached"),
    ("ValueError: mode is octal permissions, e.g. 755.", None),
])
def test_a_failure_comes_with_what_to_do_about_it(message, expect):
    hint = hint_for(message)
    assert (hint is None) if expect is None else (expect in hint)


@pytest.mark.anyio
async def test_the_hint_rides_on_the_error():
    executor = LocalToolExecutor(FailingClient(TimeoutError("z/OSMF HTTP call timed out after 30.0s")))
    result = await executor.execute({"id": "1", "name": "member.read", "input": {"dataset": "A.B", "member": "C"}})
    assert result["error"]["code"] == "TOOL_FAILED" and "did not answer in time" in result["error"]["hint"]
    plain = LocalToolExecutor(FailingClient(ValueError("something unusual")))
    assert "hint" not in (await plain.execute({"id": "2", "name": "member.read", "input": {}}))["error"]


@pytest.mark.anyio
async def test_the_tool_catalog_can_be_searched_in_plain_words():
    executor = LocalToolExecutor(NoMainframe())

    async def search(query):
        result = await executor.execute({"id": "1", "name": "zowe.tools.search", "input": {"query": query}})
        return [t["name"] for t in result["data"]["tools"]]

    assert "job.diagnose" in (await search("why did my job fail"))[:3]
    assert (await search("dry run"))[0] == "member.preview"
    assert await search("zzzz") == []


# ------------------------------------------------------------ the gate

def test_job_run_is_a_change_whose_jcl_the_plan_fixes():
    by_name = {d["name"]: d for d in DEFS}
    assert by_name["job.run"]["approval"] == "required"
    for name in ("job.diagnose", "jcl.analyze", "member.preview", "abend.explain"):
        assert by_name[name]["approval"] == "never"
    with pytest.raises(PlanStepError, match="job.run must give the jcl to run or the dataset"):
        validate_steps([{"tool": "job.run", "args": {}}], DEFS)

    from_dataset = {"tool": "job.run", "args": {"dataset": "HLQ.JCL(RUN)"}, "times": 1}
    assert step_matches(from_dataset, "job.run", {"dataset": "hlq.jcl(run)", "waitSeconds": 120, "maxRc": 0})
    assert not step_matches(from_dataset, "job.run", {"jcl": "//EVIL JOB\n"})
    assert not step_matches(from_dataset, "job.submit", {"dataset": "HLQ.JCL(RUN)"})
    inline = {"tool": "job.run", "args": {"jcl": "//A JOB\n"}, "times": 1}
    assert not step_matches(inline, "job.run", {"jcl": "//B JOB\n"})


def test_how_a_result_is_shaped_is_not_part_of_what_was_approved():
    step = {"tool": "tso.command", "args": {"command": "DELETE 'HLQ.OLD'"}, "times": 1}
    assert step_matches(step, "tso.command", {"command": "DELETE 'HLQ.OLD'", "maxLines": 20, "searchText": "IDC"})
    assert not step_matches(step, "tso.command", {"command": "DELETE 'HLQ.NEW'", "maxLines": 20})
    console = {"tool": "console.command", "args": {"command": "D A,L"}, "times": 1}
    assert not step_matches(console, "console.command", {"command": "D A,L", "consoleName": "OTHER"})


@pytest.mark.anyio
async def test_job_run_goes_through_the_gate_end_to_end(tmp_path, client):
    store = RequestStore(tmp_path / "state.db")
    manager = RequestManager(store)
    mcp = FastMCP("t")
    register_zcrafter_tools(mcp, manager, LocalToolExecutor(client))
    request_id = manager.start_request("run payroll")["request_id"]
    manager.draft_spec(request_id, "spec")
    manager.approve_spec(request_id)
    manager.draft_plan(request_id, "plan", [{"tool": "job.run", "args": {"dataset": "IBMUSER.DEMO.JCL(PAYRUN)"}}])

    async with Client(mcp) as agent:
        args = {"dataset": "IBMUSER.DEMO.JCL(PAYRUN)", "waitSeconds": 5, "request_id": request_id}
        early = (await agent.call_tool("job.run", args)).data
        assert early["error"]["code"] == "PLAN_NOT_APPROVED"
        manager.approve_plan(request_id)

        ran = (await agent.call_tool("job.run", args)).data
        assert ran["status"] == "ok" and ran["data"]["code"] == "S0C7"  # the run worked; the job abended
        again = (await agent.call_tool("job.run", args)).data
        assert again["error"]["code"] == "STEP_NOT_IN_PLAN"

        # reads and dry runs need no request at all
        diagnosed = (await agent.call_tool("job.diagnose", {"jobId": ran["data"]["jobId"]})).data
        assert diagnosed["data"]["failedStep"]["step"] == "CALC"
        explained = (await agent.call_tool("abend.explain", {"code": "S0C7"})).data
        assert explained["data"]["meaning"] == "Data exception"
        names = {t.name for t in await agent.list_tools()}
        assert {"job.run", "job.diagnose", "jcl.analyze", "member.preview", "abend.explain"} <= names
    store.close()


@pytest.mark.anyio
async def test_a_read_only_server_does_not_offer_job_run(tmp_path):
    store = RequestStore(tmp_path / "state.db")
    mcp = FastMCP("t")
    register_zcrafter_tools(mcp, RequestManager(store), LocalToolExecutor(NoMainframe()), read_only=True)
    async with Client(mcp) as agent:
        names = {t.name for t in await agent.list_tools()}
    assert "job.run" not in names and {"job.diagnose", "member.preview"} <= names
    store.close()


# ------------------------------------------------------------ the server

def test_the_catalog_holds_fifty_three_tools_each_with_a_handler():
    from mainframe_workflow_mcp.toolbox.contract import METHODS

    assert len(DEFS) == 53
    offline = {"zowe.tools.search", "zowe.capabilities.list", "abend.explain"}
    for definition in DEFS:
        name = definition["name"]
        if name in offline:
            continue
        assert hasattr(ZoweSdkMainframeClient, METHODS[name]), name


@pytest.mark.anyio
async def test_the_server_offers_prompts_for_the_common_jobs():
    async with Client(server.mcp) as agent:
        prompts = {p.name: p for p in await agent.list_prompts()}
        assert set(prompts) == {"diagnose-failed-job", "change-with-approval", "explore-application"}
        named = await agent.get_prompt("diagnose-failed-job", {"job": "JOB00042"})
        assert "JOB00042" in named.messages[0].content.text and "job.diagnose" in named.messages[0].content.text
        unnamed = await agent.get_prompt("diagnose-failed-job", {})
        assert "job.failed" in unnamed.messages[0].content.text
