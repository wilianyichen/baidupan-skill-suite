"""Scoped upload plans and independent, durable readback jobs.

Keep the immutable catalog separate from the small progress journal. A file
only enters the completed prefix after publication has its own durable receipt.
"""
import hashlib
import json
import os
from pathlib import Path
import re
import tempfile

from bdpan_arrival import _key
from bdpan_job_store import ID, JobError, require
from bdpan_project_manifest import scan
from bdpan_project_tree import inspect_tree, mkdir_one
from bdpan_protection import StateProtector, sync_parent
from bdpan_resume_download import _publish, _read, _regular
from bdpan_tools import cloud_path, local_path

MAX_CATALOG = 64 * 1024**2


def tools(add, directions, id_schema, limit):
    text = dict(type="string", minLength=1)
    fields = dict(local=dict(**text, description="Project directory strictly under local root"),
                  remote=dict(**text, description="New project directory under an existing cloud parent"))
    if "upload" in directions:
        add("project_plan", "Offline. Hash the exact upload tree including empty directories.",
            fields, list(fields), True)
        add("project_start", "Upload the reviewed project digest to a new directory, without overwrite.",
            dict(**fields, request_id=id_schema, digest=dict(type="string", pattern="^[0-9a-f]{64}$"),
                 pause_after_bytes=limit), ["request_id", "local", "remote", "digest"])
    if "download" in directions:
        add("project_readback", "Restore a completed project upload into a fresh local directory. "
            "Check the entire tree against its original catalog without relying on the source.",
            dict(request_id=id_schema, source_job_id=id_schema, local=text, pause_after_bytes=limit),
            ["request_id", "source_job_id", "local"])


def overlaps(first, second):
    if first["direction"] != second["direction"]:
        return False
    if first["direction"] == "upload":
        a, b = (tuple(_key(s) for s in j["remote"].split("/")) for j in (first, second))
    else:
        a, b = (tuple(_key(s) for s in Path(j["local"]).parts) for j in (first, second))
    return a[:len(b)] == b or b[:len(a)] == a


def _write_catalog(store, key, plan):
    """Bind an immutable snapshot to this upload. Never serialize credentials."""
    payload = json.dumps(dict(job_id=key, plan=plan), ensure_ascii=False,
                         separators=(",", ":")).encode()
    blob = store.codec.seal(payload).encode("ascii")
    require(len(blob) <= MAX_CATALOG, "catalog_too_large")
    path = store.file(key, ".catalog")
    with tempfile.NamedTemporaryFile(dir=store.root, delete=False, prefix=".bdpan-project-") as f:
        tmp = Path(f.name)
        try:
            f.write(blob)
            f.flush()
            os.fsync(f.fileno())
            f.close()
            _publish(tmp, path)
            sync_parent(path)
        finally:
            f.close()
            tmp.unlink(missing_ok=True)
    return hashlib.sha256(blob).hexdigest()


def _catalog(store, job):
    key = job.get("source_job_id", job["job_id"])
    path = store.file(key, ".catalog")
    require(_regular(path).st_size <= MAX_CATALOG, "catalog_too_large")
    with path.open("rb") as f:
        _regular(path, f)
        raw = f.read(MAX_CATALOG + 1)
    require(hashlib.sha256(raw).hexdigest() == job["catalog_sha256"], "catalog_changed")
    doc = json.loads(store.codec.open(raw.decode("ascii")))
    require(doc["job_id"] == key and doc["plan"]["digest"] == job["sha256"], "catalog_changed")
    return doc["plan"]


def _replay(store, spec, key):
    from bdpan_jobs import _response
    if os.path.lexists(store.file(key, ".job")):
        job = store.read(key)
        require(all(job.get(k) == v for k, v in spec.items()), "request_id_conflict")
        store.reconcile(job)
        return _response(job)
    for other in store.ids():
        job = store.read(other)
        if job["status"] != "complete":
            require(not overlaps(job, spec), "destination_reserved")
    return None


def start(manager, store, action, args):
    from bdpan_jobs import _account, _reply

    require(all(type(args[k]) is str for k in args.keys() - {"pause_after_bytes"}))
    local = args["local"]
    if action == "project_plan":
        plan = scan(local, manager.local, args["remote"], manager.cloud)
        summary = dict(digest=plan["digest"], files=len(plan["files"]),
                       directories=len(plan["directories"]), bytes=plan["bytes"])
        return _reply(True, "project_planned", summary, status="complete", action="review_plan")

    key = args["request_id"]
    upload = action == "project_start"
    spec = dict(kind="project", local=local, local_root=str(manager.local), cloud_root=manager.cloud,
                direction="upload" if upload else "download", first_limit=args.get("pause_after_bytes"))
    if upload:
        require(re.fullmatch("[0-9a-f]{64}", args["digest"]))
        spec.update(remote=args["remote"], sha256=args["digest"])
    else:
        require(re.fullmatch(ID, args["source_job_id"]))
        with store.control():
            source = store.read(args["source_job_id"])
            require(manager._matches(source) and source.get("kind") == "project"
                    and source["direction"] == "upload" and source["status"] == "complete",
                    "completed_upload_required")
        spec.update(source_job_id=source["job_id"], remote=source["remote"], sha256=source["sha256"],
                    catalog_sha256=source["catalog_sha256"])
    with store.control():
        prior = _replay(store, spec, key)
        if prior is not None:
            return prior
    if upload:
        plan = scan(local, manager.local, spec["remote"], manager.cloud)
        require(plan["digest"] == spec["sha256"], "project_changed")
    else:
        require(not overlaps(dict(direction="download", local=source["local"]), spec),
                "project_source_overlap")
        dest = local_path(local, manager.local, kind="new")
        require(dest.parent.is_dir(), "invalid_local_target")
        plan = _catalog(store, source)
    account, _, _ = _account()
    if not upload:
        require(source["account"] == account, "account_changed")
    with store.control():
        prior = _replay(store, spec, key)
        if prior is not None:
            return prior
        require(not os.path.lexists(store.file(key, ".catalog"))
                and not os.path.lexists(store.file(key, ".checkpoint")), "orphan_checkpoint")
        if upload:
            spec["catalog_sha256"] = _write_catalog(store, key, plan)
        job = dict(spec, version=1, store=str(store.root), job_id=key, account=account,
                   attempt=0, retries=0, committed=0, total=plan["bytes"],
                   files_total=len(plan["files"]), files_complete=0, files_skipped=0,
                   directories=len(plan["directories"]), dirs_ready=0, current_offset=0,
                   verification="none", sha256_verified=False, http_status=None)
        return manager._schedule(store, job, args, new=True)


def checkpoint(store, job, index=None):
    n = job["files_complete"] if index is None else index
    return store.file(job["job_id"], ".f%d.checkpoint" % n)


def _upload_state(store, job, item, index):
    """Require a protected receipt bound to the exact item, not just an ordinal."""
    from bdpan_resume_upload import LABEL
    path = checkpoint(store, job, index)
    record = _read(path)
    source = Path(job["local"]) / item["path"]
    protector = StateProtector(LABEL, path, source, path.with_name(path.name + ".lock"))
    state = json.loads(protector.open(record["sealed"]))
    identity = state["identity"]
    require(identity["source"] == str(source) and identity["dest"] == job["remote"] + "/" + item["path"]
            and identity["sha256"] == item["sha256"] and identity["size"] == item["size"]
            and state["committed"] == record["committed"] and state["phase"] == record["phase"],
            "receipt_changed")
    return state


def _inspect(store, upload, plan, client, count, stage=None):
    ids = inspect_tree(client.list_files, upload["remote"], plan, count, stage=stage,
                       directory_ids=upload["directory_ids"])
    for i, item in enumerate(plan["files"][:count]):
        proof = _upload_state(store, upload, item, i)
        require(proof["phase"] == "done" and proof["committed"] == item["size"]
                and proof["fid"] == ids[item["path"]], "published_file_changed")
    return ids


def _directories(job, plan, client, token, progress):
    """An interrupted mkdir with an unknown outcome is never blindly repeated."""
    require(not job.get("creating_dir"), "mkdir_uncertain")
    upload = job["direction"] == "upload"
    local = Path(job["local"])
    seen = job["dirs_ready"]
    chain = hashlib.sha256()
    for index, rel in enumerate(["", *plan["directories"]]):
        if upload:
            path = job["remote"] + ("/" + rel if rel else "")
            parent = path.rpartition("/")[0]
            cloud_path(parent, job["cloud_root"])
            matches = [row for row in client.list_files(parent) if _key(row["path"]) == _key(path)]
            if index < seen:
                require(len(matches) == 1 and str(matches[0]["isdir"]) == "1"
                        and matches[0]["path"] == path, "directory_changed")
                ident = str(matches[0]["fs_id"])
            else:
                require(not matches, "destination_exists")
                job["creating_dir"] = True
                progress("creating_directory", job["committed"], job["total"])
                ident = str(mkdir_one(path, token))
        else:
            path = local_path(local / rel, job["local_root"], kind="directory" if index < seen else "new")
            if index >= seen:
                job["creating_dir"] = True
                progress("creating_directory", job["committed"], job["total"])
                path.mkdir(mode=0o700)
                sync_parent(path)
            info = path.lstat()
            ident = str((info.st_dev, info.st_ino))
        chain.update(ident.encode("ascii") + b"\0")
        if index + 1 == seen:
            require(job["directory_ids"] == chain.hexdigest(), "directory_changed")
        if index >= seen:
            job.update(creating_dir=False, dirs_ready=index + 1, directory_ids=chain.hexdigest())
            progress("directories", job["committed"], job["total"])


def _local_prefix(store, job, plan):
    from bdpan_verify_readback import _scan, _recheck, _signature
    base = Path(job["local"])
    n = job["files_complete"]
    files, dirs = _scan(base)
    wanted = {f["path"] for f in plan["files"][:n]}
    if n < len(plan["files"]) and os.path.lexists(checkpoint(store, job)):
        dest = base / plan["files"][n]["path"]
        suffix = hashlib.sha256(os.fsencode(os.path.normcase(str(checkpoint(store, job))))).hexdigest()
        part = dest.with_name(".bdpan-" + suffix[:24] + ".part")
        for path in (part, dest):
            if os.path.lexists(path):
                wanted.add(path.relative_to(base).as_posix())
    require(wanted == files and set(plan["directories"]) == dirs, "local_tree_changed")
    signatures = {}
    for item in plan["files"][:n]:
        path = local_path(base / item["path"], base, kind="file")
        signatures[path] = _recheck(path, item["size"], item["sha256"])
    require(_scan(base) == (files, dirs) and
            all(_signature(_regular(p)) == signature for p, signature in signatures.items()),
            "local_tree_changed")
    chain = hashlib.sha256()
    for rel in ["", *plan["directories"]]:
        info = local_path(base / rel, base, kind="directory").lstat()
        chain.update(str((info.st_dev, info.st_ino)).encode("ascii") + b"\0")
    require(job["directory_ids"] == chain.hexdigest(), "directory_changed")


def transfer(store, job, progress, client, token):
    from bdpan_resume_download import resume
    from bdpan_resume_upload import send
    plan = _catalog(store, job)
    base = local_path(job["local"], job["local_root"])
    remote = cloud_path(job["remote"], job["cloud_root"], file=True)
    upload = job["direction"] == "upload"
    entries, total = plan["files"], plan["bytes"]
    n = job["files_complete"]
    prefix = sum(f["size"] for f in entries[:n])
    stage = None
    state = checkpoint(store, job)
    require(prefix <= job["committed"] <= total, "progress_invalid")
    require(prefix == job["committed"] or os.path.lexists(state), "missing_checkpoint")
    if upload:
        require(scan(base, job["local_root"], remote, job["cloud_root"]) == plan, "project_changed")
        if n < len(entries) and os.path.lexists(state):
            saved = _upload_state(store, job, entries[n], n)
            require(saved["phase"] != "creating", "uncertain")
            if saved["phase"] in ("moving", "done"):
                # send() only reconciles publication for these phases.
                item = entries[n]
                result = send(base / item["path"], remote + "/" + item["path"],
                              client.list_files, lambda: token, state, item["sha256"])
                require(result["transferred"] == 0 and result["bytes"] == item["size"],
                        "publication_unknown")
                n += 1
                prefix += item["size"]
                job.update(files_complete=n, committed=prefix)
            elif saved["phase"] == "ready":
                parent = (remote + "/" + entries[n]["path"]).rpartition("/")[0]
                stage = parent + "/.bdpan-stage-" + saved["nonce"]
    else:
        source = store.read(job["source_job_id"])
        require(source["status"] == "complete" and source["account"] == job["account"]
                and source["catalog_sha256"] == job["catalog_sha256"]
                and source["remote"] == remote, "completed_upload_required")
        _inspect(store, source, plan, client, len(entries))

    offset = 0
    if n < len(entries) and os.path.lexists(checkpoint(store, job)):
        offset = _read(checkpoint(store, job))["committed"]
        require(type(offset) is int and 0 <= offset <= entries[n]["size"], "progress_invalid")
    require(job["committed"] <= prefix + offset, "checkpoint_regressed")
    # Download sidecar offsets are only candidates until resume() validates
    # the file identity and prefix hash. Keep the last sealed count meanwhile.
    start = prefix + offset if upload else job["committed"]
    job.update(files_skipped=0, current_offset=start - prefix)
    progress("checking_project", start, total)
    _directories(job, plan, client, token, progress)
    if upload:
        _inspect(store, job, plan, client, n, stage)
    else:
        _local_prefix(store, job, plan)

    job["files_skipped"] = n
    for i in range(n, len(entries)):
        item = entries[i]
        local = local_path(base / item["path"], base, kind="file" if upload else "any")
        dest = cloud_path(remote + "/" + item["path"], remote, file=True)

        checked = False

        def part(phase, committed, size):
            nonlocal start, checked
            if not checked and not upload and i == n:
                require(committed == offset, "checkpoint_changed")
                start = prefix + committed
                job["resumed_from"] = start
            checked = True
            require(size == item["size"] and prefix + committed >= job["committed"], "progress_invalid")
            job["current_offset"] = committed
            progress(phase, prefix + committed, total)

        state = checkpoint(store, job, i)
        if upload:
            result = send(local, dest, client.list_files, lambda: token,
                          state, item["sha256"], progress=part)
        else:
            result = resume(dest, local, state, item["sha256"], client.list_files,
                            lambda: token, progress=part)
            require(result["sha256_verified"] is True, "integrity_error")
            if not checked and i == n:
                require(result["resumed_from"] == offset, "checkpoint_changed")
                start = prefix + offset
                job["resumed_from"] = start
        require(result["bytes"] == item["size"] and result["sha256"] == item["sha256"],
                "integrity_error")
        prefix += item["size"]
        job.update(files_complete=i + 1, current_offset=0)
        progress("item_complete", prefix, total)

    _inspect(store, job if upload else source, plan, client, len(entries))
    if upload:
        require(scan(base, job["local_root"], remote, job["cloud_root"]) == plan, "project_changed")
    else:
        _local_prefix(store, job, plan)
    return dict(sha256=plan["digest"], sha256_verified=not upload, bytes=total,
                resumed_from=start, transferred=total - start)
