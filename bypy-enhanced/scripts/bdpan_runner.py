"""Consume at most one explicitly authorized waiting job, then exit."""
import argparse
from contextlib import redirect_stderr, redirect_stdout
import json
import os
from pathlib import Path
import re
import sys

if __name__ == "__main__":
    scripts = Path(__file__).resolve().parent
    sys.path[:0] = [str(scripts), str(scripts.parents[1])]


class Parser(argparse.ArgumentParser):
    def error(self, message):
        raise ValueError("invalid_arguments")


def _parse(argv):
    from bdpan_job_store import ID

    p = Parser(prog="bdpan_runner.py", allow_abbrev=False, description=__doc__)
    p.add_argument("--jobs-dir", required=True)
    p.add_argument("--cloud-root", required=True)
    p.add_argument("--local-root", required=True)
    p.add_argument("--allow-download", action="store_true")
    p.add_argument("--allow-projects", action="store_true", help="Include scoped multi-file jobs")
    p.add_argument("--allow-upload", action="store_true")
    choice = p.add_mutually_exclusive_group(required=True)
    choice.add_argument("--job-id", help="Run only this waiting job")
    choice.add_argument("--next", action="store_true", help="Run one matching waiting job, by ID")
    args = p.parse_args(argv)
    if not (args.allow_download or args.allow_upload):
        raise ValueError("missing_direction")
    if args.job_id is not None and not re.fullmatch(ID, args.job_id):
        raise ValueError("invalid_job_id")
    return args


def _error(code):
    return dict(ok=False, status="error", code=code, data={})


def run(args):
    import bdpan_jobs
    from bdpan_job_store import JobStore

    manager = bdpan_jobs.JobManager(args.jobs_dir, args.cloud_root, args.local_root,
                                    allow_upload=args.allow_upload, allow_download=args.allow_download,
                                    allow_projects=args.allow_projects)
    store = JobStore(manager.root)
    with store.control():
        keys = [args.job_id] if args.job_id is not None else store.ids()
        for key in keys:
            job = store.read(key)
            if (job["status"] == "waiting" and job["direction"] in manager.directions
                    and manager._matches(job)):
                attempt = job["attempt"]
                break
        else:
            if args.job_id is not None:
                return 1, _error("job_not_eligible")
            return 0, dict(ok=True, status="idle", code="no_waiting_job", data={})

    # worker acquires its own OS lease and rechecks the same attempt under control.
    bdpan_jobs.worker(manager.root, key, attempt, external=True)
    result = manager.call("baidupan_job_status", {"job_id": key})
    if not result.get("ok") or result["data"].get("job_id") != key:
        return 1, _error("status_unavailable")
    if result["data"]["attempt"] != attempt:
        return 1, _error("attempt_changed")
    return (0 if result["status"] in ("paused", "complete") else 1), result


def main(argv=None):
    try:
        args = _parse(argv)
    except ValueError:
        rc, result = 2, _error("invalid_arguments")
    except Exception:
        rc, result = 1, _error("runner_unavailable")
    else:
        try:
            # Helpers may emit diagnostics. Only expose the public status response.
            with open(os.devnull, "w", encoding="utf-8") as sink, \
                    redirect_stdout(sink), redirect_stderr(sink):
                rc, result = run(args)
        except (Exception, SystemExit):
            rc, result = 1, _error("runner_unavailable")
        except KeyboardInterrupt:
            rc, result = 130, _error("runner_interrupted")
    print(json.dumps(result, ensure_ascii=True, allow_nan=False, separators=(",", ":")))
    return rc


if __name__ == "__main__":
    sys.exit(main())
