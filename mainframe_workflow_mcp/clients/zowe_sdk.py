from __future__ import annotations

import asyncio
import re
import time
from typing import Any
from urllib.parse import quote

import requests as _http

from .._toolbox import apply_unified_diff
from . import diagnosis as _diagnosis
from . import jcl as _jcl
from . import preflight as _preflight
from . import tso as _tso
from zowe.zos_files_for_zowe_sdk import Files
from zowe.zos_jobs_for_zowe_sdk import Jobs
from zowe.zosmf_for_zowe_sdk import Zosmf

# How long job.run waits for a job by default, and the most it will wait.
_RUN_WAIT_SECONDS = 60
_RUN_WAIT_LIMIT = 300
# How many matches member.search returns when the caller sets no limit.
_SEARCH_LIMIT = 200


class ZoweSdkMainframeClient:
    def __init__(
        self,
        profile_name: str,
        connection: dict[str, Any],
        *,
        timeout_seconds: float = 30.0,
        files: Any | None = None,
        jobs: Any | None = None,
        zosmf: Any | None = None,
        base_path: str = "",
        tso_account: str = "",
        max_output_lines: int = 0,
    ) -> None:
        if not profile_name:
            raise ValueError("Zowe CLI profile name is required.")
        self.profile_name = profile_name
        self._timeout = timeout_seconds
        self._protocol = _string(connection.get("protocol"), "https") or "https"
        # For the z/OSMF services the Zowe SDK has no class for: TSO, consoles, topology.
        self._root = (
            f"{self._protocol}://{_string(connection.get('host_url'))}"
            f"{base_path.rstrip('/') if base_path else '/zosmf'}"
        )
        self._auth = (_string(connection.get("user")), _string(connection.get("password")))
        self._verify = bool(connection.get("ssl_verification", True))
        self._tso_account = tso_account or "ACCT"
        # Job output is the one read that is routinely tens of thousands of lines, so it is
        # capped unless the caller asks for more. 0 means no cap.
        self._max_output_lines = max(int(max_output_lines or 0), 0)
        sdk_connection = {key: value for key, value in connection.items() if key != "protocol"}
        self._files = files if files is not None else Files(sdk_connection)
        self._jobs = jobs if jobs is not None else Jobs(sdk_connection)
        self._zosmf = zosmf if zosmf is not None else Zosmf(sdk_connection)
        self._apply_csrf(self._files)
        self._apply_csrf(self._jobs)
        self._apply_csrf(self._zosmf)
        self._normalize_endpoint(self._files, base_path, "restfiles/")
        self._normalize_endpoint(self._jobs, base_path, "restjobs/jobs/")
        self._normalize_endpoint(self._zosmf, base_path, "info")

    def _apply_csrf(self, sdk: Any) -> None:
        for headers in (
            getattr(sdk, "default_headers", None),
            getattr(sdk, "request_arguments", {}).get("headers") if isinstance(getattr(sdk, "request_arguments", None), dict) else None,
        ):
            if isinstance(headers, dict):
                headers["X-CSRF-ZOSMF-HEADER"] = "true"
        timeout = self._timeout
        if hasattr(sdk, "session_arguments") and isinstance(sdk.session_arguments, dict):
            sdk.session_arguments["timeout"] = timeout
        handler = getattr(sdk, "request_handler", None)
        if handler is not None and hasattr(handler, "session_arguments"):
            handler.session_arguments["timeout"] = timeout

    def _reset_json_content_type(self, sdk: Any) -> None:
        for headers in (
            getattr(sdk, "default_headers", None),
            getattr(sdk, "request_arguments", {}).get("headers") if isinstance(getattr(sdk, "request_arguments", None), dict) else None,
        ):
            if isinstance(headers, dict):
                headers["Content-Type"] = "application/json"
                headers["Content-type"] = "application/json"

    def _normalize_endpoint(self, sdk: Any, base_path: str, default_service_path: str) -> None:
        host_url = getattr(getattr(sdk, "connection", None), "host_url", None)
        if not host_url:
            return
        if base_path:
            service_path = f"{base_path.rstrip('/')}/{default_service_path}"
        else:
            service_path = getattr(sdk, "default_service_url", f"/zosmf/{default_service_path}")
        endpoint = f"{self._protocol}://{host_url}{service_path}"
        sdk.request_endpoint = endpoint
        if isinstance(getattr(sdk, "request_arguments", None), dict):
            sdk.request_arguments["url"] = endpoint

    def _assert_profile(self, input: dict[str, Any]) -> None:
        tool_profile = _string(input.get("profileName"))
        if not tool_profile:
            return  # this server is bound to one profile, so naming it is optional
        if tool_profile != self.profile_name:
            raise ValueError(
                f'Tool profile "{tool_profile}" does not match resolved client profile "{self.profile_name}"'
            )

    async def _run(self, fn, *args, **kwargs):
        try:
            return await asyncio.wait_for(asyncio.to_thread(fn, *args, **kwargs), timeout=self._timeout)
        except asyncio.TimeoutError as exc:
            raise TimeoutError(f"z/OSMF HTTP call timed out after {self._timeout}s") from exc

    def _files_request(
        self,
        method: str,
        suffix: str,
        *,
        params: dict[str, Any] | None = None,
        data: Any = None,
        json_body: Any = None,
        headers: dict[str, str] | None = None,
        expected_code: list[int] | None = None,
    ) -> Any:
        args = self._files.create_custom_request_arguments()
        args["headers"] = {
            **(args.get("headers") or {}),
            "Content-Type": "text/plain" if data is not None and json_body is None else "application/json",
            "X-CSRF-ZOSMF-HEADER": "true",
        }
        args["url"] = f"{self._files.request_endpoint}{suffix.lstrip('/')}"
        if params:
            args["params"] = params
        if data is not None:
            args["data"] = data
        if json_body is not None:
            args["json"] = json_body
        if headers:
            args.setdefault("headers", {}).update(headers)
        codes = expected_code if expected_code is not None else [200]
        return self._files.request_handler.perform_request(method, args, codes)

    def _jobs_request(
        self,
        method: str,
        suffix: str = "",
        *,
        params: dict[str, Any] | None = None,
        json_body: Any = None,
        data: Any = None,
        headers: dict[str, str] | None = None,
        expected_code: list[int] | None = None,
    ) -> Any:
        args = self._jobs.create_custom_request_arguments()
        args["headers"] = {
            **(args.get("headers") or {}),
            "Content-Type": "text/plain" if data is not None and json_body is None else "application/json",
            "X-CSRF-ZOSMF-HEADER": "true",
        }
        args["url"] = f"{self._jobs.request_endpoint}{suffix}"
        if params:
            args["params"] = params
        if json_body is not None:
            args["json"] = json_body
        if data is not None:
            args["data"] = data
        if headers:
            args.setdefault("headers", {}).update(headers)
        codes = expected_code if expected_code is not None else [200]
        return self._jobs.request_handler.perform_request(method, args, codes)

    def _raw(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json_body: Any = None,
        headers: dict[str, str] | None = None,
    ) -> tuple[int, Any]:
        """One call to a z/OSMF service by path. Returns (status, JSON or text)."""
        response = _http.request(
            method,
            f"{self._root}{path}",
            auth=self._auth,
            verify=self._verify,
            timeout=self._timeout,
            params=params,
            json=json_body,
            headers={"X-CSRF-ZOSMF-HEADER": "true", **(headers or {})},
        )
        try:
            payload: Any = response.json()
        except ValueError:
            payload = response.text
        return response.status_code, payload

    def _raw_ok(self, method: str, path: str, ok: tuple[int, ...] = (200,), **kwargs: Any) -> Any:
        status, payload = self._raw(method, path, **kwargs)
        if status not in ok:
            raise RuntimeError(f"z/OSMF answered {status} for {method} {path}: {_error_text(payload)}")
        return payload

    async def list_profiles(self, input: dict[str, Any]) -> dict[str, Any]:
        """The profile this server is bound to."""
        return {"profiles": [self.profile_name], "default": self.profile_name}

    async def verify_connection(self, input: dict[str, Any]) -> dict[str, Any]:
        self._assert_profile(input)
        info = await self._run(self._zosmf.get_info)
        return {
            "ok": True,
            "profileName": self.profile_name,
            "auth": "apiml" if "basePath" in str(getattr(self._files, "request_endpoint", "")) else "zosmf",
            "zosmfReachable": True,
            **_normalize_zosmf_info(info),
        }

    async def list_datasets(self, input: dict[str, Any]) -> dict[str, Any]:
        self._assert_profile(input)
        payload = await self._run(self._files.list_dsn, _string(input["pattern"]))
        data_sets = [_normalize_dataset(item) for item in _items(payload)]
        return {"dataSets": _limit(data_sets, input.get("limit"))}

    async def get_dataset_info(self, input: dict[str, Any]) -> dict[str, Any]:
        self._assert_profile(input)
        wanted = _string(input["dataset"]).strip().strip("'").upper()
        # Without this header z/OSMF answers with the name alone.
        payload = await self._run(
            self._files_request, "GET", "ds", params={"dslevel": wanted},
            headers={"X-IBM-Attributes": "base"},
        )
        match = next(
            (item for item in _items(payload)
             if isinstance(item, dict) and _string(_pick(item, "dsname", "name")).upper() == wanted),
            None,
        )
        if match is None:
            raise LookupError(f"Dataset {wanted} was not found in the catalog.")
        return {"dataSet": _normalize_dataset(match)}

    async def read_dataset(self, input: dict[str, Any]) -> dict[str, Any]:
        self._assert_profile(input)
        payload = await self._run(self._files.get_dsn_content, _string(input["dataset"]))
        return _excerpt(_content(payload), input)

    async def read_member(self, input: dict[str, Any]) -> dict[str, Any]:
        self._assert_profile(input)
        target = _format_member(input["dataset"], input["member"])
        payload = await self._run(self._files.get_dsn_content, target)
        return _excerpt(_content(payload), input)

    async def list_members(self, input: dict[str, Any]) -> dict[str, Any]:
        self._assert_profile(input)
        payload = await self._run(self._files.list_dsn_members, _string(input["dataset"]))
        members = [_normalize_member(item) for item in _as_list(payload)]
        pattern = _string(input.get("pattern"))
        if pattern:
            members = [m for m in members if _wildcard_match(_string(m.get("name")), pattern)]
        return {"members": _limit(members, input.get("limit"))}

    async def write_dataset(self, input: dict[str, Any]) -> dict[str, Any]:
        self._assert_profile(input)
        await self._run(self._files.write_to_dsn, _string(input["dataset"]), _string(input.get("content")))
        self._reset_json_content_type(self._files)
        return {}

    async def write_member(self, input: dict[str, Any]) -> dict[str, Any]:
        self._assert_profile(input)
        target = _format_member(input["dataset"], input["member"])
        await self._run(self._files.write_to_dsn, target, _string(input.get("content")))
        self._reset_json_content_type(self._files)
        return {}

    async def patch_member(self, input: dict[str, Any]) -> dict[str, Any]:
        self._assert_profile(input)
        current = await self.read_member(input)
        patched = apply_unified_diff(current["content"], _string(input["unifiedDiff"]))
        await self.write_member({**input, "content": patched})
        return {}

    async def create_dataset(self, input: dict[str, Any]) -> dict[str, Any]:
        self._assert_profile(input)
        body = _create_body(input.get("attributes"))
        await self._run(
            self._files_request,
            "POST",
            f"ds/{_string(input['dataset'])}",
            json_body=body,
            expected_code=[201, 200],
        )
        return {"created": True}

    async def create_dataset_like(self, input: dict[str, Any]) -> dict[str, Any]:
        self._assert_profile(input)
        body: dict[str, Any] = {"like": _string(input["likeDataset"])}
        if isinstance(input.get("attributes"), dict) and input.get("attributes"):
            extra = _create_body(input.get("attributes"))
            body.update({k: v for k, v in extra.items() if v not in (None, "")})
        await self._run(
            self._files_request,
            "POST",
            f"ds/{_string(input['dataset'])}",
            json_body=body,
            expected_code=[201, 200],
        )
        return {"created": True}

    async def delete_dataset(self, input: dict[str, Any]) -> dict[str, Any]:
        self._assert_profile(input)
        await self._run(
            self._files_request,
            "DELETE",
            f"ds/{_string(input['dataset'])}",
            expected_code=[200, 202, 204],
        )
        return {"deleted": True}

    async def rename_dataset(self, input: dict[str, Any]) -> dict[str, Any]:
        self._assert_profile(input)
        await self._run(
            self._files_request,
            "PUT",
            f"ds/{_string(input['newDataset'])}",
            json_body={"request": "rename", "from-dataset": {"dsn": _string(input["dataset"])}},
            expected_code=[200, 204],
        )
        return {"renamed": True}

    async def copy_dataset(self, input: dict[str, Any]) -> dict[str, Any]:
        self._assert_profile(input)
        from_body: dict[str, Any] = {"dsn": _string(input["sourceDataset"])}
        if input.get("sourceMember"):
            from_body["member"] = _string(input["sourceMember"])
        target = _string(input["targetDataset"])
        if input.get("targetMember"):
            target = _format_member(input["targetDataset"], input["targetMember"])
        body: dict[str, Any] = {"request": "copy", "from-dataset": from_body}
        if input.get("replace"):
            body["replace"] = True
        await self._run(
            self._files_request,
            "PUT",
            f"ds/{target}",
            json_body=body,
            expected_code=[200, 204],
        )
        return {"copied": True}

    async def delete_member(self, input: dict[str, Any]) -> dict[str, Any]:
        self._assert_profile(input)
        target = _format_member(input["dataset"], input["member"])
        await self._run(
            self._files_request,
            "DELETE",
            f"ds/{target}",
            expected_code=[200, 202, 204],
        )
        return {"deleted": True}

    async def rename_member(self, input: dict[str, Any]) -> dict[str, Any]:
        self._assert_profile(input)
        dataset = _string(input["dataset"])
        await self._run(
            self._files_request,
            "PUT",
            f"ds/{_format_member(dataset, input['newMember'])}",
            json_body={
                "request": "rename",
                "from-dataset": {"dsn": dataset, "member": _string(input["member"])},
            },
            expected_code=[200, 204],
        )
        return {"renamed": True}

    async def search_members(self, input: dict[str, Any]) -> dict[str, Any]:
        self._assert_profile(input)
        dataset = _string(input["dataset"])
        # limit caps the matches returned, not the members looked at
        members = await self.list_members({**input, "limit": None})
        needle = _string(input["searchString"])
        matcher = _make_matcher(needle, bool(input.get("caseSensitive")), bool(input.get("regex")))
        try:
            limit = int(input.get("limit") or 0)
        except (TypeError, ValueError):
            limit = 0
        limit = limit if limit > 0 else _SEARCH_LIMIT
        matches: list[dict[str, Any]] = []
        searched = 0
        truncated = False
        for member in members["members"]:
            name = _string(member.get("name"))
            if not name:
                continue
            content = await self.read_member({"dataset": dataset, "member": name})
            searched += 1
            for index, line in enumerate(_split_lines(content["content"]), start=1):
                if matcher(line):
                    if len(matches) >= limit:
                        truncated = True
                        break
                    matches.append({"dataset": dataset, "member": name, "line": index, "text": line})
            if truncated:
                break
        result: dict[str, Any] = {
            "matches": matches, "membersSearched": searched, "membersTotal": len(members["members"]),
        }
        if truncated:
            result["truncated"] = True
            result["note"] = (
                f"Stopped at {limit} matches. Narrow the search with pattern, or raise limit."
            )
        return result

    async def list_jobs(self, input: dict[str, Any]) -> dict[str, Any]:
        self._assert_profile(input)
        owner = _string(input.get("owner")) or "*"
        prefix = _string(input.get("prefix"), "*")
        payload = await self._run(self._jobs.list_jobs, owner, prefix)
        jobs = [_normalize_job(item) for item in _as_list(payload)]
        if input.get("status"):
            requested = _string(input["status"]).upper()
            jobs = [job for job in jobs if _string(job.get("status")).upper() == requested]
        return {"jobs": _limit(jobs, input.get("limit"))}

    async def get_job_status(self, input: dict[str, Any]) -> dict[str, Any]:
        self._assert_profile(input)
        job_name, job_id = await self._resolve_job(input)
        payload = await self._run(self._jobs.get_job_status, job_name, job_id)
        return _normalize_job(payload)

    async def submit_job(self, input: dict[str, Any]) -> dict[str, Any]:
        self._assert_profile(input)
        jcl = input.get("jcl")
        if isinstance(jcl, str) and jcl.strip():
            payload = await self._run(self._jobs.submit_plaintext, jcl)
            return _normalize_submitted_job(payload)
        dataset = input.get("dataset")
        if isinstance(dataset, str) and dataset.strip():
            payload = await self._run(self._jobs.submit_from_mainframe, dataset)
            return _normalize_submitted_job(payload)
        raise ValueError("Either jcl or dataset is required to submit a job.")

    async def cancel_job(self, input: dict[str, Any]) -> dict[str, Any]:
        self._assert_profile(input)
        job_name, job_id = await self._resolve_job(input)
        await self._run(
            self._jobs_request,
            "PUT",
            f"{job_name}/{job_id}",
            json_body={"request": "cancel"},
            expected_code=[200, 202],
        )
        return {"cancelled": True}

    async def purge_job(self, input: dict[str, Any]) -> dict[str, Any]:
        self._assert_profile(input)
        job_name, job_id = await self._resolve_job(input)
        await self._run(
            self._jobs_request,
            "DELETE",
            f"{job_name}/{job_id}",
            expected_code=[200, 202],
        )
        return {"purged": True}

    async def wait_for_job(self, input: dict[str, Any]) -> dict[str, Any]:
        self._assert_profile(input)
        target_status = _string(input.get("status"), "OUTPUT").upper()
        attempts = int(input.get("attempts") or 30)
        delay_seconds = int(input.get("delayMs") or 1000) / 1000
        last_status: dict[str, Any] | None = None
        for attempt in range(max(1, attempts)):
            last_status = await self.get_job_status(input)
            if _string(last_status.get("status")).upper() == target_status:
                return last_status
            if attempt < attempts - 1:
                await asyncio.sleep(delay_seconds)
        raise TimeoutError(f'Job "{input["jobId"]}" did not reach status "{target_status}".')

    async def get_job_jcl(self, input: dict[str, Any]) -> dict[str, Any]:
        self._assert_profile(input)
        spool = await self.list_job_spool_files(input)
        for spool_file in spool["spoolFiles"]:
            if _string(spool_file.get("ddName")).upper() != "JESJCL":
                continue
            if spool_file.get("id") is None:
                continue
            return await self.get_job_spool_content({**input, "spoolId": spool_file["id"]})
        raise LookupError(f'No JESJCL spool file found for job {input["jobId"]}.')

    async def list_job_spool_files(self, input: dict[str, Any]) -> dict[str, Any]:
        self._assert_profile(input)
        job_name, job_id = await self._resolve_job(input)
        payload = await self._run(self._jobs_request, "GET", f"{job_name}/{job_id}/files")
        return {"spoolFiles": [_normalize_spool_file(item) for item in _as_list(payload)]}

    async def _spool_text(self, job_name: str, job_id: str, spool_id: Any) -> str:
        spool_id = _string(spool_id)
        if spool_id.endswith(".0"):
            spool_id = str(int(float(spool_id)))
        payload = await self._run(self._jobs_request, "GET", f"{job_name}/{job_id}/files/{spool_id}/records")
        return _content(payload)

    async def get_job_spool_content(self, input: dict[str, Any]) -> dict[str, Any]:
        self._assert_profile(input)
        job_name, job_id = await self._resolve_job(input)
        text = await self._spool_text(job_name, job_id, input["spoolId"])
        return _excerpt(text, input, self._max_output_lines)

    async def get_job_output(self, input: dict[str, Any]) -> dict[str, Any]:
        self._assert_profile(input)
        job_name, job_id = await self._resolve_job(input)
        named = {**input, "jobName": job_name}
        spool = await self.list_job_spool_files(named)
        want_dd = _string(input.get("ddName")).strip().upper()
        want_step = _string(input.get("stepName")).strip().upper()
        files = [
            f for f in spool["spoolFiles"]
            if f.get("id") is not None
            and (not want_dd or _string(f.get("ddName")).upper() == want_dd)
            and (not want_step or _string(f.get("stepName")).upper() == want_step)
        ]
        # read each file whole, then filter the joined output once, so a
        # search spans the job rather than each spool file separately
        contents = [await self._spool_text(job_name, job_id, f["id"]) for f in files]
        result = {**_excerpt("\n\n".join(contents), input, self._max_output_lines), "spoolFiles": spool["spoolFiles"]}
        if (want_dd or want_step) and not files:
            result["note"] = "No spool file matched ddName/stepName. spoolFiles lists what the job has."
        return result

    # ---- jobs: one call that says why a job failed, and one that runs a job to its end ----

    async def _job_with_steps(self, job_name: str, job_id: str) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        payload = await self._run(
            self._jobs_request, "GET", f"{job_name}/{job_id}", params={"step-data": "Y"},
        )
        job = payload if isinstance(payload, dict) else {}
        steps = [
            _compact({
                "number": step.get("step-number"),
                "step": step.get("step-name"),
                "procStep": step.get("proc-step-name"),
                "program": step.get("program-name"),
                "completion": step.get("completion"),
                "active": step.get("active"),
            })
            for step in job.get("step-data") or [] if isinstance(step, dict)
        ]
        return _normalize_job(job), steps

    async def diagnose_job(self, input: dict[str, Any]) -> dict[str, Any]:
        self._assert_profile(input)
        job_name, job_id = await self._resolve_job(input)
        job, steps = await self._job_with_steps(job_name, job_id)
        max_rc = int(input.get("maxRc") if input.get("maxRc") is not None else 4)
        spool: list[tuple[str, str]] = []
        finished = _string(job.get("status")).upper() == "OUTPUT"
        failed = _diagnosis.ended_badly(_string(job.get("returnCode")), max_rc) or any(
            _diagnosis.ended_badly(_string(s.get("completion")), max_rc) for s in steps
        )
        if finished and failed:
            # only a failed job's output is read: a clean job needs no evidence
            listed = await self.list_job_spool_files({"jobId": job_id, "jobName": job_name})
            for spool_file in listed["spoolFiles"]:
                if spool_file.get("id") is None:
                    continue
                label = _string(spool_file.get("ddName"))
                if spool_file.get("stepName"):
                    label = f"{spool_file['stepName']}.{label}"
                spool.append((label, await self._spool_text(job_name, job_id, spool_file["id"])))
        return _diagnosis.diagnose(job, steps, spool, max_rc)

    async def run_job(self, input: dict[str, Any]) -> dict[str, Any]:
        """Submit, wait for the end, and say how it went: the five calls an agent makes after
        every submit, as one."""
        self._assert_profile(input)
        submitted = await self.submit_job(input)
        job_id, job_name = _string(submitted.get("jobId")), _string(submitted.get("jobName"))
        if not job_id:
            raise RuntimeError("z/OSMF accepted the JCL but did not say which job it became.")
        try:
            wait = float(input.get("waitSeconds") if input.get("waitSeconds") is not None else _RUN_WAIT_SECONDS)
        except (TypeError, ValueError):
            wait = _RUN_WAIT_SECONDS
        wait = min(max(wait, 0.0), _RUN_WAIT_LIMIT)
        named = {"jobId": job_id, "jobName": job_name}
        deadline = time.monotonic() + wait
        delay = 0.5
        status: dict[str, Any] = {}
        while True:
            status = await self.get_job_status(named)
            if _string(status.get("status")).upper() == "OUTPUT":
                break
            left = deadline - time.monotonic()
            if left <= 0:
                return {
                    **submitted, **status, "finished": False,
                    "summary": (
                        f"{job_name} ({job_id}) was submitted and is still {status.get('status', 'running')} "
                        f"after {int(wait)} seconds. It has NOT been submitted twice: do not run it again. "
                        "Use job.wait with this jobId, then job.diagnose."
                    ),
                }
            await asyncio.sleep(min(delay, left))
            delay = min(delay * 1.5, 5.0)
        return await self.diagnose_job({**named, "maxRc": input.get("maxRc")})

    # ---- reading JCL, and looking at a change before it is made ----

    async def analyze_jcl(self, input: dict[str, Any]) -> dict[str, Any]:
        self._assert_profile(input)
        text = input.get("jcl")
        source = "inline"
        if not (isinstance(text, str) and text.strip()):
            dataset = _string(input.get("dataset")).strip()
            if not dataset:
                raise ValueError("Give the jcl to read, or the dataset (and member) it is in.")
            target = _format_member(dataset, input["member"]) if input.get("member") else dataset
            payload = await self._run(self._files.get_dsn_content, target)
            text = _content(payload)
            source = target.upper()
        return {"source": source, **_jcl.analyze(text)}

    async def preview_member(self, input: dict[str, Any]) -> dict[str, Any]:
        self._assert_profile(input)
        dataset = _string(input["dataset"]).strip().strip("'").upper()
        member = _string(input.get("member")).strip().upper()
        target = _format_member(dataset, member) if member else dataset
        has_content = isinstance(input.get("content"), str)
        has_diff = isinstance(input.get("unifiedDiff"), str) and input["unifiedDiff"].strip() != ""
        if has_content == has_diff:
            raise ValueError("Give either content (the whole new text) or unifiedDiff, not both.")

        attributes = (await self.get_dataset_info({"dataset": dataset}))["dataSet"]
        if member:
            names = [_string(m.get("name")).upper() for m in (await self.list_members({"dataset": dataset}))["members"]]
            exists = member in names
        else:
            exists = True
        current = None
        if exists:
            current = _content(await self._run(self._files.get_dsn_content, target))

        try:
            record_length = int(attributes.get("recordLength") or 0)
        except (TypeError, ValueError):
            record_length = 0
        record_format = _string(attributes.get("recordFormat"))

        if has_diff:
            if current is None:
                return {"target": target, "exists": False, "applies": False, "ok": False,
                        "problems": [{"problem": f"{target} does not exist, so there is nothing to patch. "
                                                 "Use member.write with the whole text.", "severity": "error"}]}
            try:
                proposed = apply_unified_diff(current, input["unifiedDiff"])
            except ValueError as exc:
                return {"target": target, "exists": True, "applies": False, "ok": False,
                        "linesBefore": len(current.splitlines()),
                        "problems": [{"problem": f"The diff does not apply: {exc}", "severity": "error",
                                      "detail": "Read the member again and build the diff against its text as it is now."}]}
        else:
            proposed = input["content"]

        try:
            max_lines = int(input.get("maxLines") or 0)
        except (TypeError, ValueError):
            max_lines = 0
        result = _preflight.preview(
            current, proposed, name=target, record_length=record_length,
            record_format=record_format, max_diff_lines=max_lines,
        )
        if has_diff:
            result["applies"] = True
        return result

    # ---- jobs: steps, failures, hold, release, class ----

    async def get_job_steps(self, input: dict[str, Any]) -> dict[str, Any]:
        self._assert_profile(input)
        job_name, job_id = await self._resolve_job(input)
        job, steps = await self._job_with_steps(job_name, job_id)
        return {**job, "steps": steps}

    async def list_failed_jobs(self, input: dict[str, Any]) -> dict[str, Any]:
        self._assert_profile(input)
        owner = _string(input.get("owner")) or "*"
        prefix = _string(input.get("prefix")) or "*"
        max_rc = int(input.get("maxRc") if input.get("maxRc") is not None else 4)
        payload = await self._run(
            self._jobs_request, "GET", "", params={"owner": owner, "prefix": prefix, "max-jobs": 200},
        )
        listed = [_normalize_job(item) for item in _as_list(payload)]
        failed = [job for job in listed if _diagnosis.ended_badly(_string(job.get("returnCode")), max_rc)]
        return {
            "owner": owner,
            "prefix": prefix,
            "checked": len(listed),
            "failed": _limit(failed, input.get("limit")),
        }

    async def _job_request(self, input: dict[str, Any], body: dict[str, Any]) -> None:
        job_name, job_id = await self._resolve_job(input)
        await self._run(
            self._jobs_request, "PUT", f"{job_name}/{job_id}",
            json_body={**body, "version": "2.0"}, expected_code=[200, 202],
        )

    async def hold_job(self, input: dict[str, Any]) -> dict[str, Any]:
        self._assert_profile(input)
        await self._job_request(input, {"request": "hold"})
        return {"held": True}

    async def release_job(self, input: dict[str, Any]) -> dict[str, Any]:
        self._assert_profile(input)
        await self._job_request(input, {"request": "release"})
        return {"released": True}

    async def change_job_class(self, input: dict[str, Any]) -> dict[str, Any]:
        self._assert_profile(input)
        job_class = _string(input["jobClass"]).upper()
        if not re.fullmatch(r"[A-Z0-9]{1,8}", job_class):
            raise ValueError("jobClass is one to eight letters or digits, e.g. A.")
        await self._job_request(input, {"class": job_class})
        return {"jobClass": job_class}

    # ---- datasets: archive storage ----

    async def recall_dataset(self, input: dict[str, Any]) -> dict[str, Any]:
        self._assert_profile(input)
        await self._run(
            self._files_request, "PUT", f"ds/{_string(input['dataset'])}",
            json_body={"request": "hrecall", "wait": True}, expected_code=[200, 204],
        )
        return {"recalled": True}

    async def migrate_dataset(self, input: dict[str, Any]) -> dict[str, Any]:
        self._assert_profile(input)
        await self._run(
            self._files_request, "PUT", f"ds/{_string(input['dataset'])}",
            json_body={"request": "hmigrate", "wait": True}, expected_code=[200, 204],
        )
        return {"migrated": True}

    # ---- z/OS UNIX files ----

    async def list_uss(self, input: dict[str, Any]) -> dict[str, Any]:
        self._assert_profile(input)
        path = _uss_path(input["path"])
        payload = await self._run(self._files_request, "GET", "fs", params={"path": path})
        entries = [
            _compact({
                "name": item.get("name"),
                "mode": item.get("mode"),
                "size": item.get("size"),
                "owner": item.get("user"),
                "group": item.get("group"),
                "modified": item.get("mtime"),
            })
            for item in _items(payload) if isinstance(item, dict) and item.get("name") not in (".", "..")
        ]
        return {"path": path, "entries": _limit(entries, input.get("limit"))}

    async def read_uss(self, input: dict[str, Any]) -> dict[str, Any]:
        self._assert_profile(input)
        path = _uss_path(input["path"])
        payload = await self._run(self._files_request, "GET", _uss_suffix(path))
        return {"path": path, **_excerpt(_content(payload), input)}

    async def write_uss(self, input: dict[str, Any]) -> dict[str, Any]:
        self._assert_profile(input)
        path = _uss_path(input["path"])
        content = _string(input.get("content"))
        await self._run(
            self._files_request, "PUT", _uss_suffix(path), data=content.encode("utf-8"),
            headers={"Content-Type": "text/plain; charset=utf-8", "X-IBM-Data-Type": "text"},
            expected_code=[200, 201, 204],
        )
        return {"written": True, "path": path, "bytes": len(content.encode("utf-8"))}

    async def create_uss(self, input: dict[str, Any]) -> dict[str, Any]:
        self._assert_profile(input)
        path = _uss_path(input["path"])
        kind = _string(input.get("type"), "file").lower() or "file"
        if kind in ("dir", "folder"):
            kind = "directory"
        if kind not in ("file", "directory"):
            raise ValueError("type is file or directory.")
        mode = _string(input.get("mode")) or "rwxr-xr-x"
        if not re.fullmatch(r"[rwx-]{9}", mode):
            raise ValueError("mode is nine characters of r, w, x and -, e.g. rwxr-xr-x.")
        await self._run(
            self._files_request, "POST", _uss_suffix(path),
            json_body={"type": kind, "mode": mode}, expected_code=[201, 200],
        )
        return {"created": True, "path": path, "type": kind}

    async def delete_uss(self, input: dict[str, Any]) -> dict[str, Any]:
        self._assert_profile(input)
        path = _uss_path(input["path"])
        if path.rstrip("/") == "" or path.count("/") < 2:
            raise ValueError("Refusing to delete a top-level directory.")
        await self._run(
            self._files_request, "DELETE", _uss_suffix(path),
            headers={"X-IBM-Option": "recursive"} if input.get("recursive") else None,
            expected_code=[200, 204],
        )
        return {"deleted": True, "path": path}

    async def rename_uss(self, input: dict[str, Any]) -> dict[str, Any]:
        self._assert_profile(input)
        path = _uss_path(input["path"])
        new_path = _uss_path(input["newPath"])
        await self._run(
            self._files_request, "PUT", _uss_suffix(new_path),
            json_body={"request": "move", "from": path}, expected_code=[200, 204],
        )
        return {"renamed": True, "path": new_path}

    async def chmod_uss(self, input: dict[str, Any]) -> dict[str, Any]:
        self._assert_profile(input)
        path = _uss_path(input["path"])
        mode = _string(input["mode"])
        if not re.fullmatch(r"[0-7]{3,4}", mode):
            raise ValueError("mode is octal permissions, e.g. 755.")
        body: dict[str, Any] = {"request": "chmod", "mode": mode}
        if input.get("recursive"):
            body["recursive"] = True
        await self._run(
            self._files_request, "PUT", _uss_suffix(path), json_body=body, expected_code=[200, 204],
        )
        return {"changed": True, "path": path, "mode": mode}

    # ---- the system, TSO, the operator console ----

    async def list_systems(self, input: dict[str, Any]) -> dict[str, Any]:
        self._assert_profile(input)
        payload = await self._run(self._raw_ok, "GET", "/resttopology/systems")
        systems = [
            _compact({
                "name": _pick(item, "systemNickName", "systemName"),
                "systemName": item.get("systemName"),
                "sysplex": item.get("sysplexName"),
                "zosVersion": item.get("zosVR"),
                "jesMember": item.get("jesMemberName"),
                "url": item.get("url"),
            })
            for item in _items(payload) if isinstance(item, dict)
        ]
        return {"systems": systems}

    async def tso_query(self, input: dict[str, Any]) -> dict[str, Any]:
        self._assert_profile(input)
        command = _string(input.get("command")).strip()
        if not command:
            raise ValueError("command is required.")
        writes = _tso.writing_operand(command)
        if writes:
            raise ValueError(
                f"{writes} writes a dataset, so this is not a read-only query. Use tso.command, "
                "which needs an approved plan step."
            )
        if not _tso.is_query(command):
            raise ValueError(
                f"{_tso.command_verb(command) or 'That'} is not a read-only query "
                f"(allowed: {', '.join(_tso.TSO_QUERY_COMMANDS)}). Use tso.command, which needs "
                "an approved plan step."
            )
        return await self._run_tso(command, input)

    async def tso_command(self, input: dict[str, Any]) -> dict[str, Any]:
        self._assert_profile(input)
        command = _string(input.get("command")).strip()
        if not command:
            raise ValueError("command is required.")
        if _tso.has_control_character(command):
            raise ValueError(_tso.ONE_LINE)
        if _tso.submits(command):
            raise ValueError(_tso.SUBMIT_REFUSAL)
        return await self._run_tso(command, input)

    async def _run_tso(self, command: str, input: dict[str, Any]) -> dict[str, Any]:
        lines = await self._run(self._tso_lines, command)
        return {"command": command, **_excerpt("\n".join(lines), input)}

    def _tso_lines(self, command: str) -> list[str]:
        """One TSO command: the one-request interface where z/OSMF has it, else a short-lived
        address space that is started, sent the command, read until its prompt and stopped."""
        status, payload = self._raw(
            "PUT", "/tsoApp/v1/tso", json_body={"tsoCmd": command, "cmdState": "stateless"},
        )
        if status == 200:
            return _tso_response_lines(payload)[0]
        if status != 404:
            raise RuntimeError(f"z/OSMF answered {status} for the TSO command: {_error_text(payload)}")

        started = self._raw_ok(
            "POST", "/tsoApp/tso",
            params={"acct": self._tso_account, "proc": "IZUFPROC", "chset": "697", "cpage": "1047",
                    "rows": "204", "cols": "160", "rsize": "4096"},
        )
        key = _string(started.get("servletKey")) if isinstance(started, dict) else ""
        if not key:
            raise RuntimeError("z/OSMF did not start a TSO address space.")
        session = f"/tsoApp/tso/{quote(key, safe='')}"
        try:
            lines, prompt = _tso_response_lines(self._raw_ok(
                "PUT", session, json_body={"TSO RESPONSE": {"VERSION": "0100", "DATA": command}},
            ))
            deadline = time.monotonic() + min(self._timeout, 60.0)
            while not prompt and time.monotonic() < deadline:
                time.sleep(1.0)
                more, prompt = _tso_response_lines(self._raw_ok("GET", session))
                lines.extend(more)
            if not prompt:
                lines.append("... TSO did not return to its prompt in time.")
            return lines
        finally:
            try:
                self._raw("DELETE", session)
            except Exception:
                pass

    async def console_command(self, input: dict[str, Any]) -> dict[str, Any]:
        self._assert_profile(input)
        command = _string(input.get("command")).strip()
        if not command:
            raise ValueError("command is required.")
        if _tso.has_control_character(command):
            raise ValueError("An operator command is one line, with no line breaks or control characters.")
        console = _string(input.get("consoleName")) or "defcn"
        if not re.fullmatch(r"[A-Za-z0-9#@$]{2,8}", console):
            raise ValueError("consoleName is two to eight letters or digits.")
        payload = await self._run(
            self._raw_ok, "PUT", f"/restconsoles/consoles/{console}", json_body={"cmd": command},
        )
        response = _string(payload.get("cmd-response")) if isinstance(payload, dict) else _string(payload)
        text = response.replace("\r\n", "\n").replace("\r", "\n")
        return {"command": command, **_excerpt(text, input)}

    async def _resolve_job(self, input: dict[str, Any]) -> tuple[str, str]:
        job_id = _string(input["jobId"])
        job_name = _string(input.get("jobName"))
        if job_name:
            return job_name, job_id
        payload = await self._run(self._jobs_request, "GET", "", params={"owner": "*", "jobid": job_id})
        for item in _as_list(payload):
            if isinstance(item, dict) and _string(_pick(item, "jobid", "jobId")) == job_id:
                return _string(_pick(item, "jobname", "jobName")), job_id
        raise LookupError(f'Job "{job_id}" was not found.')


def _error_text(payload: Any) -> str:
    """What z/OSMF said went wrong, kept short."""
    if isinstance(payload, dict):
        for key in ("message", "msgData", "details", "reason"):
            if payload.get(key):
                return str(payload[key])[:400]
        return str(payload)[:400]
    return str(payload).strip()[:400] or "no detail"


def _uss_path(value: Any) -> str:
    path = _string(value).strip()
    if not path.startswith("/"):
        raise ValueError("path must be absolute, starting with /.")
    if "\x00" in path or any(part == ".." for part in path.split("/")):
        raise ValueError("path must not contain .. or control characters.")
    return path


def _uss_suffix(path: str) -> str:
    """A z/OS UNIX path as the restfiles service takes it: fs/u/ibmuser/file.txt"""
    return "fs" + quote(path, safe="/")


def _tso_response_lines(payload: Any) -> tuple[list[str], bool]:
    """(output lines, whether TSO is back at its prompt) from a z/OSMF TSO response."""
    lines: list[str] = []
    prompt = False
    if not isinstance(payload, dict):
        return lines, prompt
    for entry in [*(payload.get("cmdResponse") or []), *(payload.get("tsoData") or [])]:
        if not isinstance(entry, dict):
            continue
        if isinstance(entry.get("message"), str):
            lines.append(entry["message"])
        message = entry.get("TSO MESSAGE")
        if isinstance(message, dict) and isinstance(message.get("DATA"), str):
            lines.append(message["DATA"])
        if entry.get("TSO PROMPT"):
            prompt = True
    return lines, prompt


def _create_body(attributes: Any) -> dict[str, Any]:
    if not isinstance(attributes, dict):
        attributes = {}
    data_set_type = _string(_pick(attributes, "type", "datasetType", "dataSetType")).strip().lower()
    body: dict[str, Any] = {}
    if data_set_type in {"pds", "pdse", "partitioned", "library"}:
        body["dsorg"] = "PO"
        body["dsntype"] = "LIBRARY" if data_set_type in {"pdse", "library"} else "PDS"
        body.setdefault("dirblk", 10)
        body.setdefault("alcunit", "TRK")
        body.setdefault("primary", 5)
        body.setdefault("secondary", 2)
        body.setdefault("recfm", "FB")
        body.setdefault("lrecl", 80)
        body.setdefault("blksize", 32720)
    elif data_set_type in {"ps", "seq", "sequential", ""}:
        body["dsorg"] = "PS"
        body.setdefault("alcunit", "TRK")
        body.setdefault("primary", 5)
        body.setdefault("secondary", 1)
        body.setdefault("recfm", "FB")
        body.setdefault("lrecl", 80)
        body.setdefault("blksize", 32720)
    mapping = (
        (("recordFormat", "recfm"), "recfm"),
        (("recordLength", "lrecl"), "lrecl"),
        (("blockSize", "blksize", "blksz"), "blksize"),
        (("primarySpace", "primary"), "primary"),
        (("secondarySpace", "secondary"), "secondary"),
        (("directoryBlocks", "directory"), "dirblk"),
        (("volumeSerial", "volume"), "volser"),
        (("unit",), "unit"),
        (("dataClass",), "dataclass"),
        (("managementClass",), "mgntclass"),
        (("storageClass",), "storclass"),
        (("spaceUnit", "spaceUnits"), "alcunit"),
    )
    for keys, dest in mapping:
        value = _pick(attributes, *keys)
        if value is not None and value != "":
            body[dest] = value
    return body


def _items(payload: Any) -> list[Any]:
    if isinstance(payload, list):
        return payload
    if isinstance(payload, dict):
        for key in ("items", "records", "dataSets", "members", "jobs"):
            nested = payload.get(key)
            if isinstance(nested, list):
                return nested
        return [payload] if payload else []
    return []


def _as_list(payload: Any) -> list[Any]:
    if isinstance(payload, list):
        return payload
    if isinstance(payload, dict):
        for key in ("items", "records", "jobs", "spoolFiles"):
            nested = payload.get(key)
            if isinstance(nested, list):
                return nested
        return [payload] if payload else []
    return []


def _content(payload: Any) -> str:
    if isinstance(payload, str):
        return payload
    if isinstance(payload, dict):
        for key in ("response", "content", "contents", "data", "text", "records"):
            value = payload.get(key)
            if isinstance(value, str):
                return value
    return ""


def _normalize_zosmf_info(item: Any) -> dict[str, Any]:
    if not isinstance(item, dict):
        return {}
    return _compact(
        {
            "zosVersion": _pick(item, "zos_version", "zosVersion"),
            "zosmfVersion": _pick(item, "zosmf_version", "zosmfVersion"),
            "apiVersion": _pick(item, "api_version", "apiVersion"),
        }
    )


def _normalize_dataset(item: Any) -> dict[str, Any]:
    if not isinstance(item, dict):
        return {}
    return _compact(
        {
            "name": _pick(item, "name", "dsname", "dataSetName", "dataset"),
            "organization": _pick(item, "organization", "dsorg"),
            "recordFormat": _pick(item, "recordFormat", "recfm"),
            "recordLength": _pick(item, "recordLength", "lrecl"),
            "blockSize": _pick(item, "blockSize", "blksize", "blksz"),
            "volume": _pick(item, "volume", "volser", "vol"),
            "migrated": _pick(item, "migrated", "migr"),
            "used": _pick(item, "used"),
        }
    )


def _normalize_job(item: Any) -> dict[str, Any]:
    if not isinstance(item, dict):
        return {}
    return _compact(
        {
            "jobId": _pick(item, "jobId", "jobid"),
            "jobName": _pick(item, "jobName", "jobname"),
            "status": _string(_pick(item, "status"), "UNKNOWN").strip() or "UNKNOWN",
            "returnCode": _pick(item, "returnCode", "retcode"),
            "owner": _pick(item, "owner"),
            "class": _pick(item, "class", "jobclass"),
            "type": _pick(item, "type", "jobtype"),
        }
    )


def _normalize_member(item: Any) -> dict[str, Any]:
    if isinstance(item, str):
        return {"name": item}
    if not isinstance(item, dict):
        return {}
    return _compact({"name": _pick(item, "name", "member", "memberName")})


def _normalize_submitted_job(item: Any) -> dict[str, Any]:
    if not isinstance(item, dict):
        return {}
    return _compact({"jobId": _pick(item, "jobId", "jobid"), "jobName": _pick(item, "jobName", "jobname")})


def _normalize_spool_file(item: Any) -> dict[str, Any]:
    if not isinstance(item, dict):
        return {}
    return _compact(
        {
            "id": _pick(item, "id", "spoolId", "spoolid", "ddid"),
            "stepName": _pick(item, "stepName", "stepname"),
            "ddName": _pick(item, "ddName", "ddname"),
            "recordFormat": _pick(item, "recordFormat", "recfm"),
            "records": _pick(item, "records", "record-count", "recordCount"),
            "bytes": _pick(item, "bytes", "byte-count", "byteCount"),
        }
    )


def _compact(item: dict[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in item.items() if value is not None and value != ""}


def _string(value: Any, default: str = "") -> str:
    if value is None:
        return default
    return str(value)


def _format_member(dataset: Any, member: Any) -> str:
    return f"{_string(dataset)}({_string(member)})"


def _pick(item: dict[str, Any], *keys: str) -> Any:
    for key in keys:
        if key in item and item[key] is not None:
            return item[key]
    return None


def _limit(items: list[dict[str, Any]], raw_limit: Any) -> list[dict[str, Any]]:
    try:
        limit = int(raw_limit)
    except (TypeError, ValueError):
        return items
    if limit <= 0:
        return items
    return items[:limit]


def _wildcard_match(name: str, pattern: str) -> bool:
    regex = "^" + re.escape(pattern).replace("\\*", ".*").replace("\\?", ".") + "$"
    return re.match(regex, name, re.IGNORECASE) is not None


def _make_matcher(needle: str, case_sensitive: bool, regex: bool):
    if regex:
        flags = 0 if case_sensitive else re.IGNORECASE
        compiled = re.compile(needle, flags)
        return lambda line: compiled.search(line) is not None
    if case_sensitive:
        return lambda line: needle in line
    lowered = needle.lower()
    return lambda line: lowered in line.lower()


def _whole(value: Any) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def _excerpt(content: str, input: dict[str, Any], default_max: int = 0) -> dict[str, Any]:
    """Return only the part of `content` the caller asked for.

    Reading a large member or spool file whole is the most expensive thing an
    agent can do here: a 40,000-line job log costs far more to put in a model's
    context than it does to fetch. So a read can be narrowed three ways:

      startLine / endLine   that range of lines, as they are, for reading on from a search hit
      searchText            only the matching lines, numbered; contextLines adds the lines
                            around each match, as grep -C does ("12: " a match, "11- " context)
      maxLines              a cap on what comes back

    The response says what was left out, so the caller never mistakes an excerpt for the whole
    file. `default_max` is a cap applied when the caller set none (job output). With nothing
    set and nothing capped, the content comes back unchanged.
    """
    needle = _string(input.get("searchText")).strip()
    start, end = _whole(input.get("startLine")), _whole(input.get("endLine"))
    context = max(_whole(input.get("contextLines")), 0)
    limit = _whole(input.get("maxLines"))
    capped_by_default = limit <= 0 and default_max > 0
    if capped_by_default:
        limit = default_max
    ranged = start > 0 or end > 0

    if not needle and not ranged and limit <= 0:
        return {"content": content}

    lines = _split_lines(content)
    total = len(lines)
    if not needle and not ranged and total <= limit:
        return {"content": content}  # nothing to leave out

    result: dict[str, Any] = {"totalLines": total}
    first = 1
    if ranged:
        first = max(start, 1)
        last = min(end, total) if end > 0 else total
        lines = lines[first - 1:last] if last >= first else []
        result["startLine"] = first
        result["endLine"] = first + len(lines) - 1 if lines else first - 1

    if needle:
        matcher = _make_matcher(needle, bool(input.get("caseSensitive")), bool(input.get("regex")))
        hits = [i for i, line in enumerate(lines) if matcher(line)]
        result["matchCount"] = len(hits)
        if context:
            hit_set = set(hits)
            shown: list[str] = []
            previous = -2
            for i in sorted({j for h in hits for j in range(max(h - context, 0), min(h + context, len(lines) - 1) + 1)}):
                if previous >= 0 and i > previous + 1:
                    shown.append("--")
                shown.append(f"{i + first}{':' if i in hit_set else '-'} {lines[i]}")
                previous = i
            lines = shown
        else:
            lines = [f"{i + first}: {lines[i]}" for i in hits]

    if limit > 0 and len(lines) > limit:
        result["truncated"] = True
        result["returnedLines"] = limit
        lines = lines[:limit]
        if capped_by_default:
            result["note"] = (
                f"Showing the first {limit} lines. Use searchText to find lines, startLine and "
                "endLine to read another part, or maxLines to raise the cap."
            )
    else:
        result["returnedLines"] = len(lines)

    result["content"] = "\n".join(lines)
    return result


def _split_lines(content: str) -> list[str]:
    if content == "":
        return []
    return content.splitlines()


__all__ = ["ZoweSdkMainframeClient"]
