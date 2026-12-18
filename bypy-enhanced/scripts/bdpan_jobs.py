"""Durable, single-file transfer jobs. One short-lived worker per active job."""
import hashlib
import os
from pathlib import Path
import re
import subprocess
import sys
import threading

import requests

if __name__ == "__main__":
    scripts = Path(__file__).resolve().parent
    sys.path[:0] = [str(scripts), str(scripts.parents[1])]

from bdpan_download import DownloadError
from bdpan_job_store import ACTIVE, ID, JobError, JobStore, require
from bdpan_protection import StateError
from bdpan_target import Problem
from bdpan_tools import cloud_path, local_path
from bdpan_xpan_share import Client
from common.bdpan_runtime import load_access_token

PREFIX = "baidupan_job_"
VERSION = "baidupan.job.v1"
RETRIES = 3
_ID_SCHEMA = {"type": "string", "pattern": "^" + ID + "$"}
_LIMIT = {"type": "integer", "minimum": 1, "maximum": 2**53 - 1,
          "description": "Pause at the first durable checkpoint after this many new bytes"}
_NEXT = {"waiting": "run_worker", "queued": "poll", "running": "poll", "pausing": "poll", "paused": "resume",
         "interrupted": "resume", "failed": "retry", "blocked": "review", "complete": "none"}


def _reply(ok, code, data=None, *, status="error", action="inspect_prerequisites"):
    return dict(schema=VERSION, ok=ok, status=status, code=code, next_action=action,
                retryable=action == "retry", requires_confirmation=action == "review", data=data or {})


def _summary(job):
    details = {}
    if job.get("kind") == "project":
        details = {k: job[k] for k in ("kind", "files_total", "files_complete", "files_skipped",
                                        "directories", "dirs_ready", "current_offset")}
        details["dirs_ready"] = max(0, job["dirs_ready"] - 1)  # exclude the project root
    return details | {k: job[k] for k in (
        "job_id", "direction", "status", "reason", "updated_at", "attempt", "retries",
        "committed", "total", "resumed_from", "transferred", "verification", "sha256_verified",
        "http_status")}


def _response(job):
    state = job["status"]
    action = _NEXT[state]
    if state == "complete" and job["direction"] == "upload":
        action = "project_readback" if job.get("kind") == "project" else "verify_readback"
    return _reply(True, job["reason"], _summary(job), status=state, action=action)


def _account():
    try:
        token = load_access_token(__file__)
    except (ValueError, OSError, KeyError, RuntimeError, SystemExit):
        raise JobError("authorization_required") from None
    client = Client(token)
    binding = hashlib.sha256(("baidupan-job-account-v1:" + client.identity()).encode("ascii"))
    return binding.hexdigest(), client, token


def _launch(root, key, attempt):
    # No command string, inherited protocol streams or arbitrary worker targets.
    keep = {"HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA", "HOMEDRIVE", "HOMEPATH",
            "SYSTEMROOT", "WINDIR", "SYSTEMDRIVE", "LANG", "TEMP", "TMP", "TMPDIR",
            "PATH", "BYPY_TOKEN_FILE", "BDPAN_STATE_KEY_FILE"}
    env = {k: v for k, v in os.environ.items() if k.upper() in keep}
    options = {}
    if os.name == "nt":
        options["creationflags"] = subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP
    else:
        options["start_new_session"] = True
    proc = subprocess.Popen(
        [sys.executable, "-I", "-B", "-X", "utf8", str(Path(__file__).resolve()),
         "--worker", str(root), key, str(attempt)], stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, close_fds=True, env=env, **options)
    # Reap while the host lives. A host shutdown must not wait for the worker.
    threading.Thread(target=proc.wait, daemon=True).start()


def _paths(job, *, new=False):
    root = local_path(job["local_root"], kind="directory")
    source = job["direction"] == "upload"
    path = local_path(job["local"], root, kind="file" if source else ("new" if new else "any"))
    require(path != root and path.parent.is_dir(), "invalid_local_target")
    cloud_path(job["remote"], cloud_path(job["cloud_root"]), file=True)
    require(not path.name.startswith(".bdpan-") and not job["remote"].split("/")[-1].startswith(".bdpan-"),
            "reserved_name")
    return path


class JobManager:
    def __init__(self, jobs_dir, cloud_root, local_root, *, allow_upload=False, allow_download=False,
                 queue_only=False, allow_projects=False):
        self.allow_projects = allow_projects
        self.queue_only = queue_only
        self.root = local_path(jobs_dir)
        self.cloud = cloud_path(cloud_root)
        self.local = local_path(local_root, kind="directory")
        require(self.root != self.local and self.local not in self.root.parents
                and self.root not in self.local.parents, "job_directory_overlaps")
        self.directions = [name for name, flag in (("upload", allow_upload), ("download", allow_download))
                           if flag]

    def tools(self):
        catalog = []

        def add(action, description, fields, required, read=False):
            catalog.append(dict(name=PREFIX + action, description=description,
                                inputSchema=dict(type="object", properties=fields, required=required,
                                                 additionalProperties=False),
                                annotations=dict(readOnlyHint=read, destructiveHint=False,
                                                 idempotentHint=read or action in ("start", "pause", "project_start", "project_readback"),
                                                 openWorldHint=not read and action != "pause")))
        add("list", "List jobs in this scope. Use next_after for subsequent pages.",
            {"after": _ID_SCHEMA}, [], True)
        add("status", "Read a durable checkpoint and detect an interrupted worker.",
            {"job_id": _ID_SCHEMA}, ["job_id"], True)
        if self.directions:
            add("start", "Start a single-file transfer. Reuse the same random hex request_id for replays.",
                dict(request_id=_ID_SCHEMA, direction=dict(type="string", enum=self.directions),
                     local=dict(type="string", description="Absolute local file under the configured root"),
                     remote=dict(type="string", description="Absolute cloud file under the configured root"),
                     sha256=dict(type="string", pattern="^[a-fA-F0-9]{64}$"),
                     pause_after_bytes=_LIMIT),
                ["request_id", "direction", "local", "remote", "sha256"])
            add("pause", "Request a pause at the next safe checkpoint. Poll until paused.",
                {"job_id": _ID_SCHEMA}, ["job_id"])
            for op, text in (("resume", "Resume only an interrupted or paused transfer."),
                             ("retry", "Retry only a recoverable failure. Three retries per job.")):
                add(op, text, {"job_id": _ID_SCHEMA, "pause_after_bytes": _LIMIT}, ["job_id"])
        if self.allow_projects:
            import bdpan_projects
            bdpan_projects.tools(add, self.directions, _ID_SCHEMA, _LIMIT)
        return catalog

    def _matches(self, job):
        return (job["cloud_root"] == self.cloud and job["local_root"] == str(self.local)
                and (self.allow_projects or job.get("kind") != "project"))

    def _start(self, store, args, account=None):
        key = args["request_id"]
        require(args["direction"] in self.directions, "direction_disabled")
        require(all(type(args[k]) is str for k in ("local", "remote", "sha256"))
                and re.fullmatch("[a-fA-F0-9]{64}", args["sha256"]))
        spec = dict(local=args["local"], remote=args["remote"], sha256=args["sha256"].lower(),
                    direction=args["direction"], cloud_root=self.cloud, local_root=str(self.local),
                    first_limit=args.get("pause_after_bytes"))
        if os.path.lexists(store.file(key, ".job")):
            job = store.read(key)
            require(job.get("kind") != "project" and all(job[k] == v for k, v in spec.items()),
                    "request_id_conflict")
            store.reconcile(job)
            return _response(job)
        _paths(spec, new=True)
        require(not os.path.lexists(store.file(key, ".checkpoint")), "orphan_checkpoint")
        for other in store.ids():
            previous = store.read(other)
            if previous.get("kind") == "project" and previous["status"] != "complete":
                from bdpan_projects import overlaps
                require(not overlaps(previous, spec), "destination_reserved")
            if (previous["status"] == "blocked" and previous["reason"] in
                    ("sha256", "exists", "authorization_required") and not previous["committed"]
                    and not os.path.lexists(store.file(other, ".checkpoint"))):
                continue
            if previous["direction"] == spec["direction"] and previous["status"] != "complete":
                same = (previous["remote"] == spec["remote"] if spec["direction"] == "upload"
                        else Path(previous["local"]) == Path(spec["local"]))
                require(not same, "destination_reserved")
        if account is None:
            return None  # Preflight only. Resolve the account without holding the control lock.
        job = dict(spec, version=1, store=str(store.root), job_id=key, account=account,
                   attempt=0, retries=0, committed=0, total=None,
                   verification="none", sha256_verified=False, http_status=None)
        return self._schedule(store, job, args, new=True)

    def _schedule(self, store, job, args, *, new=False):
        if job.get("kind") == "project":
            job["files_skipped"] = 0
        job.update(status="queued", reason="worker_starting", attempt=job["attempt"] + 1,
                   resumed_from=None, transferred=0, limit=args.get("pause_after_bytes"))
        if self.queue_only:
            job.update(status="waiting", reason="awaiting_worker")
        store.save(job, new=new)
        if self.queue_only:
            return _response(job)
        try:
            _launch(store.root, job["job_id"], job["attempt"])
        except (OSError, RuntimeError, subprocess.SubprocessError):
            job.update(status="interrupted", reason="worker_launch_failed")
            store.save(job)
        return _response(job)

    def _run(self, action, args):
        spec = next((t["inputSchema"] for t in self.tools() if t["name"] == PREFIX + action), None)
        require(spec and type(args) is dict and set(spec["required"]) <= args.keys()
                and args.keys() <= spec["properties"].keys())
        for field in ("job_id", "request_id", "after"):
            if field in args:
                require(type(args[field]) is str and re.fullmatch(ID, args[field]))
        if "pause_after_bytes" in args:
            limit = args["pause_after_bytes"]
            require(type(limit) is int and 0 < limit <= _LIMIT["maximum"])
        if action == "project_plan":
            import bdpan_projects
            return bdpan_projects.start(self, None, action, args)
        store = JobStore(local_path(self.root))
        if action.startswith("project_"):
            import bdpan_projects
            return bdpan_projects.start(self, store, action, args)
        if action == "start":
            with store.control():
                replay = self._start(store, args)
                if replay is not None:
                    return replay
            account, _, _ = _account()
            with store.control():
                return self._start(store, args, account)
        with store.control():
            if action == "list":
                rows = []
                for key in store.ids():
                    if key <= args.get("after", ""):
                        continue
                    job = store.read(key)
                    if self._matches(job):
                        store.reconcile(job)
                        rows.append(_summary(job))
                    if len(rows) == 51:
                        break
                after = rows[49]["job_id"] if len(rows) > 50 else None
                return _reply(True, "job_page", dict(jobs=rows[:50], next_after=after),
                              status="complete", action="next_page" if after else "none")

            job = store.read(args["job_id"])
            require(self._matches(job), "job_missing")
            store.reconcile(job)
            if action == "status":
                return _response(job)
            require(job["direction"] in self.directions, "direction_disabled")
            if action == "pause":
                if job["status"] in ("waiting", "queued", "running"):
                    queued = job["status"] in ("waiting", "queued")
                    job.update(status="paused" if queued else "pausing",
                               reason="paused" if queued else "pause_requested")
                    store.save(job)
                return _response(job)
            if action == "retry":
                require(job["status"] == "failed" and job["retries"] < RETRIES, "retry_denied")
                job["retries"] += 1
            else:
                require(job["status"] in ("interrupted", "paused"), "resume_denied")
            if job.get("kind") != "project":
                _paths(job)
            return self._schedule(store, job, args)

    def call(self, name, args):
        try:
            require(name.startswith(PREFIX))
            return self._run(name[len(PREFIX):], args)
        except JobError as exc:
            return _reply(False, str(exc))
        except StateError:
            return _reply(False, "check_state_protection")
        except Problem:
            return _reply(False, "account_check_failed")
        except (ValueError, TypeError, KeyError):
            return _reply(False, "invalid_scope_or_arguments")
        except (Exception, SystemExit):
            return _reply(False, "job_unavailable")


class Paused(Exception):
    pass


def _transfer(store, job, progress):
    project = job.get("kind") == "project"
    if not project:
        path = _paths(job)
    account, client, token = _account()
    require(job["account"] == account, "account_changed")
    if project:
        import bdpan_projects
        return bdpan_projects.transfer(store, job, progress, client, token)
    checkpoint = store.file(job["job_id"], ".checkpoint")
    require(not job["committed"] or os.path.lexists(checkpoint), "missing_checkpoint")
    if job["direction"] == "upload":
        from bdpan_resume_upload import send
        return send(path, job["remote"], client.list_files, lambda: token,
                    checkpoint, job["sha256"], progress=progress)
    from bdpan_resume_download import resume
    return resume(job["remote"], path, checkpoint, job["sha256"],
                  client.list_files, lambda: token, progress=progress)


def _failure(exc, job):
    if isinstance(exc, Paused):
        return "paused", "paused"
    if isinstance(exc, JobError):
        return "blocked", str(exc)
    if isinstance(exc, StateError):
        return "blocked", "state_protection"
    if isinstance(exc, DownloadError):
        if exc.code in ("uncertain", "conflict", "exists", "changed", "md5", "sha256", "range",
                        "state", "identity", "disk", "size", "auth"):
            return "blocked", exc.code
    network = (isinstance(exc, (requests.ConnectionError, requests.Timeout,
                                requests.exceptions.ChunkedEncodingError))
               and not isinstance(exc, requests.exceptions.SSLError))
    if isinstance(exc, Problem) and exc.code in ("uinfo_transport", "directory_transport"):
        network = True
    if network:
        return ("failed", "network_interrupted") if job["retries"] < RETRIES else (
            "blocked", "retry_limit")
    return "blocked", "check_transfer"


def worker(root, key, attempt, *, external=False):
    store = JobStore(root)
    with store.lease(key):
        with store.control():
            job = store.read(key)
            if job["status"] != ("waiting" if external else "queued") or job["attempt"] != attempt:
                return
            job.update(status="running", reason="checking_inputs")
            store.save(job)

        def progress(phase, committed, total):
            with store.control():
                current = store.read(key)
                require(current["attempt"] == attempt and current["status"] in ("running", "pausing"),
                        "stale_worker")
                if job["resumed_from"] is None:
                    job["resumed_from"] = committed
                delta = committed - job["resumed_from"]
                require(0 <= delta <= committed <= total, "progress_invalid")
                job.update(total=total, committed=committed, transferred=delta, reason=phase)
                if current["status"] == "pausing" or (job["limit"] and delta >= job["limit"]):
                    if phase == "creating_directory":
                        job["creating_dir"] = False
                    raise Paused
                store.save(job)

        try:
            result = _transfer(store, job, progress)
            download = job["direction"] == "download"
            require(result["sha256"] == job["sha256"] and
                    (not download or result.get("sha256_verified") is True), "integrity_error")
            job.update(status="complete", reason="content_verified" if download else "uploaded_metadata",
                       committed=result["bytes"], total=result["bytes"], http_status=result.get("http_status"),
                       resumed_from=result["resumed_from"], transferred=result["transferred"],
                       verification="sha256" if download else "metadata", sha256_verified=download)
        except (Exception, SystemExit) as exc:
            state, reason = _failure(exc, job)
            if job["direction"] == "upload" and not isinstance(exc, Paused):
                from bdpan_resume_download import _read
                if job.get("kind") == "project":
                    import bdpan_projects
                    checkpoint = bdpan_projects.checkpoint(store, job)
                else:
                    checkpoint = store.file(key, ".checkpoint")
                if os.path.lexists(checkpoint):
                    try:
                        phase = _read(checkpoint)["phase"]
                    except Exception:
                        state, reason = "blocked", "state"
                    else:
                        if phase == "creating":
                            state, reason = "blocked", "uncertain"
                        elif phase == "moving" and reason in ("network_interrupted", "check_transfer"):
                            # send() can only look up the recorded file ID in this phase.
                            state, reason = "interrupted", "check_publication"
            job.update(status=state, reason=reason)
        with store.control():
            require(store.read(key)["attempt"] == attempt, "stale_worker")
            store.save(job)


if __name__ == "__main__":
    if len(sys.argv) != 5 or sys.argv[1] != "--worker":
        sys.exit("Use the configured MCP host.")
    try:
        worker(Path(sys.argv[2]), sys.argv[3], int(sys.argv[4]))
    except (Exception, SystemExit):
        sys.exit(1)
