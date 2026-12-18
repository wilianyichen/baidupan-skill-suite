"""Direct XPAN share reception. No automatic landing directory or move."""
import argparse
import contextlib
import hashlib
import json
import os
from pathlib import Path
import sys
import tempfile
import getpass

from bdpan_arrival import ArrivalError, _manifest, _external
from bdpan_target import validate_destination, Target, Problem, need
from bdpan_xpan_share import Client, decimal, parse_link
from bdpan_discover import cloud
from bdpan_resume_download import _regular, _lock, _publish
from bdpan_protection import StateError, StateProtector, sync_parent
from bdpan_transfer import _local_dir, _name

LABEL = "baidupan-receive-v1"
LIMIT = 12*1024*1024


def canonical(obj):
    return json.dumps(obj,sort_keys=True,ensure_ascii=False,separators=(",",":")).encode("utf8")


def fingerprint(obj):
    return hashlib.sha256(canonical(obj)).hexdigest()


@contextlib.contextmanager
def journal(path):
    """Lock before reading. A second process must never replay an old plan."""
    p=Path(path)
    need(p.is_absolute() and p.suffix.lower()=='.json' and not str(p).startswith("\\\\"),"state_path")
    _name(p.name)
    lock=p.with_suffix(".json.lock")
    protector=StateProtector(LABEL,p,lock)
    _local_dir(p.parent,True)
    if os.path.lexists(lock):
        _regular(lock)
    with lock.open("a+b") as gate:
        _regular(lock,gate)
        _lock(gate)
        def contents():
            if not os.path.lexists(p):
                return None
            need(_regular(p).st_size<=LIMIT,"state_too_large")
            with p.open("rb") as f:
                _regular(p,f)
                return f.read(LIMIT+1)

        prior=contents()
        job={}
        if prior is not None:
            wrapper=json.loads(prior)
            job=json.loads(protector.open(wrapper["protected"]))
            need(job.get("schema")==1 and job.get("journal")==str(p)
                 and job["phase"]==wrapper["phase"],"state_mismatch")
        def save(phase,**values):
            nonlocal prior
            job.update(values,phase=phase,schema=1,journal=str(p))
            data=canonical({"phase":phase,"protected":protector.seal(canonical(job))})
            need(len(data)<=LIMIT,"state_too_large")
            out=tempfile.NamedTemporaryFile(dir=p.parent,prefix=".receive-",delete=False)
            tmp=Path(out.name)
            try:
                with out:
                    out.write(data)
                    out.flush()
                    os.fsync(out.fileno())
                need(contents()==prior,"state_changed")
                if prior is None:
                    _publish(tmp,p)
                else:
                    os.replace(tmp,p)
                sync_parent(p)
                prior=data
                need(contents()==prior,"journal_io")
            finally:
                tmp.unlink(missing_ok=True)
        yield job,save


def inventory(client,target,source="",picks=None):
    """Freeze the requested items and their descendants, not arbitrary siblings."""
    validate_destination(target)
    if source:
        cloud(source)
    need(picks is not None or not source,"whole_requires_root")
    rows=client.entries(source)
    if picks is None:
        chosen=rows
    else:
        need(picks and len(set(picks))==len(picks),"invalid_selection")
        selected=set(picks)
        chosen=[r for r in rows if r["path"] in selected]
        need(len(chosen)==len(picks),"selection_missing")
    need(chosen,"nothing_selected")
    chosen=sorted(chosen,key=lambda x:x["path"])
    paths={r["path"]for r in chosen}
    for path in paths:
        base=path.rpartition("/")[0]
        while base:
            need(base not in paths,"overlap")
            base=base.rpartition("/")[0]
    todo=[(r,r["server_filename"]) for r in chosen]
    expected={}
    ids={}
    seen=set()
    scans=0
    while todo:
        row,relative=todo.pop()
        fid=row["fs_id"]
        need(fid not in seen and relative not in expected,"duplicate_or_cycle")
        seen.add(fid)
        need(len(seen)<=50000,"manifest_limit")
        ids[relative]=fid
        expected[relative]=None if row["isdir"] else row['size']
        if row["isdir"]:
            scans+=1
            need(scans<=500,"directory_limit")
            for child in client.entries(row["path"]):
                todo.append((child,relative+"/"+child["server_filename"]))
    _manifest(expected)
    keys=[r["fs_id"] for r in chosen]
    if keys:
        need(len(",".join(keys))<24000,"argument_limit")
    plan=dict(target=target,source=source,selected=sorted(picks) if picks is not None else None,
              tops=[x["server_filename"]for x in chosen],keys=keys,expected=expected,
              identities=ids,share=fingerprint([client.shorturl,client.owner,client.share_id]))
    need(len(canonical(plan))<2600000,"state_too_large")
    return plan


MODE = "xpan-direct-v2"


def describe(job):
    need(job.get("mode")==MODE,"legacy_or_missing_state")
    p, status = job["plan"], job["phase"]
    files = [n for n in p["expected"].values() if n is not None]
    result = dict(status=status, target=p["target"], chosen=p["tops"], direct=True,
                  files=len(files), directories=len(p["expected"])-len(files), bytes=sum(files),
                  sha256_verified=False, accepted=status=="verified", no_resubmit=status!="planned")
    if status=="planned":
        result.update(approval=job["approval"], writes=0, manifest=p["expected"],
                      password_on_submit=job["protected"])
    if status=="verified":
        result.update(verification="receipt_ids_tree_size",
                      paths=[p["target"].rstrip("/")+"/"+n for n in p["tops"]])
    if job.get("reason"):
        result["reason"] = job["reason"]
    return result


def prepare(client, target, source, picks):
    account = client.identity()
    p = inventory(client,target,source,picks)
    need(client.owner != account, "own_share")
    p["recipient"] = fingerprint(account)
    p["destination_id"] = Target(client.list_files).probe(target,p["expected"])
    return p


def receipt_ids(result, p):
    need(isinstance(result, dict) and str(result.get("errno"))=="0", "unconfirmed_response")
    extra = result.get("extra")
    for obj in (result,extra):
        need(isinstance(obj,dict) and all(str(obj.get(k,0))=="0" for k in ("errno","error_code")),
             "receipt_unconfirmed")
    items = extra.get("list") if isinstance(extra,dict) else None
    need(isinstance(items,list) and len(items)==len(p["tops"]), "receipt_incomplete")
    names = {p["target"].rstrip("/")+"/"+n:n for n in p["tops"]}
    saved = {}
    for row in items:
        need(isinstance(row,dict) and row.get("to") in names, "unexpected_destination")
        need(all(str(row.get(k,0))=="0" for k in ("errno","error_code")),"receipt_item_failed")
        name = names.pop(row["to"])
        if "from_fs_id" in row:
            need(decimal(row["from_fs_id"])==p["identities"][name], "unexpected_source_id")
        need("to_fs_id" in row, "receipt_missing_identity")
        saved[name] = decimal(row["to_fs_id"])
    need(not names and len(set(saved.values()))==len(saved),"receipt_ambiguous")
    return saved


def submit(job,save,token,approval):
    need(job.get("mode")==MODE and job.get("phase")=="planned", "do_not_resubmit")
    p = job["plan"]
    need(approval==job["approval"]==fingerprint([MODE,p]), "approval_mismatch")
    password = _secret("请再次输入这份分享的四位提取码 ") if job["protected"] else ""
    need(not job["protected"] or password, "password_required")
    client = Client(token(),job["shorturl"],password)
    new = prepare(client,p["target"],p["source"],p["selected"])
    need(p==new, "source_account_or_target_changed")
    # Persist the one-way transition BEFORE any transfer bytes can leave this process.
    save("submitting",shorturl=None)
    try:
        received = receipt_ids(client.submit(p["target"],p["keys"]),p)
    except (Exception, SystemExit) as exc:
        save("unconfirmed",reason=exc.code if isinstance(exc,Problem) else "outcome_unknown")
        raise
    save("submitted",receipt=received)
    return describe(job)


def check(job,save,token):
    need(job.get("mode")==MODE, "legacy_or_missing_state")
    need(job["phase"] in ("submitting","unconfirmed","submitted","pending","verified"), "not_submitted")
    p = job["plan"]
    client = Client(token())
    need(fingerprint(client.identity())==p["recipient"],"account_changed")
    if job["phase"]=="verified":
        save("pending")
    snapshot = Target(client.list_files).inspect(p["target"],p["expected"],p["destination_id"])
    if not job.get("receipt"):
        out = describe(job)
        out.update(matching_tree_visible=snapshot is not None, accepted=False)
        return out
    if snapshot is None:
        save("pending")
        return describe(job)
    need(all(snapshot[name][0]==fid for name,fid in job["receipt"].items()),"receipt_id_mismatch")
    digest = fingerprint(snapshot)
    need(job.get("snapshot",digest)==digest, "changed_since_check")
    save("verified", snapshot=digest)
    return describe(job)


def _secret(prompt):
    if sys.stdin.isatty():
        return getpass.getpass(prompt).strip()
    line = sys.stdin.buffer.readline(2049)
    need(len(line)<=2048, "input_too_long")
    return line.decode("utf-8-sig").strip()


def read_link(with_code=False):
    url = _secret("请粘贴百度网盘分享链接 ")
    return parse_link(url, _secret("请输四位提取码 ") if with_code else "")


class Parser(argparse.ArgumentParser):
    def error(self,message):
        self.exit(2,"参数无效，请查看 receive --help。不要把链接或提取码写到命令行。\n")


def parser():
    p = Parser(prog="bdpan_enhanced.py receive",allow_abbrev=False)
    sub = p.add_subparsers(dest="mode",required=True)
    for name, help_text in (
        ("doctor","仅检查本机依赖，不确认云端权限"),
        ("destination","只读验证已有网盘目录可列出，不显示目录内容"),
        ("list","读取分享的一层目录，链接从标准输入提供"),
        ("plan","只读核实分享与目标，保存本地选择"),
        ("submit","核对计划后仅向所选目录直接转存一次"),
        ("check","只读核对回执、目标身份及树结构"),
        ("status","离线查看本地记录")):
        arg = sub.add_parser(name,help=help_text,allow_abbrev=False)
        if name in ("plan","submit","check","status"):
            arg.add_argument("--state",required=True,type=Path,help="本机独立绝对路径，扩展名 .json")
        if name in ("list","plan"):
            arg.add_argument("--source-dir",default="")
            arg.add_argument("--with-code",action="store_true",help="提取码通过第二行输入")
        if name in ("plan","destination"):
            arg.add_argument("--target",required=True,help="明确指定已有网盘目录，建议按项目归类。无默认值")
        if name=="plan":
            group = arg.add_mutually_exclusive_group(required=True)
            group.add_argument("--all",action="store_true")
            group.add_argument("--pick",action="append",help="分享内相对根的路径，可重复")
        if name=="submit":
            arg.add_argument("--approve",required=True)
    return p


def cli(argv,list_files,get_token):
    a = parser().parse_args(argv[1:])
    job = {}
    def token():
        return _external("authorization_required",get_token)
    try:
        if a.mode=="doctor":
            from bdpan_extensions import report
            health = report()
            need(health["receive_ready_local"],"local_setup")
            result = dict(mode=MODE, offline=True, ready_local=True, account_checked=False,
                          direct=True, default_target=None, fallback=False, cloud_verified=False)
        elif a.mode=="destination":
            target = validate_destination(a.target)
            client = Client(token())
            count = Target(client.list_files).available(target)
            result = dict(target=target, readable=True, children=count, writes=0, transfer_verified=False)
        elif a.mode=="list":
            source = "" if a.source_dir=="/" else a.source_dir
            client = Client(token(),*read_link(a.with_code))
            rows = client.entries(source)
            result = dict(listed=len(rows),writes=0,entries=[{k:r[k] for k in ("path","isdir","size")}for r in rows])
        else:
            with journal(a.state) as (job,save):
                if a.mode=="plan":
                    need(not job,"state_already_used")
                    target = validate_destination(a.target)
                    shorturl,password = read_link(a.with_code)
                    client = Client(token(),shorturl,password)
                    p = prepare(client,target,"" if a.source_dir=="/" else a.source_dir,a.pick)
                    save("planned",mode=MODE,plan=p,shorturl=shorturl,protected=bool(password),
                         approval=fingerprint([MODE,p]))
                    result = describe(job)
                elif a.mode=="submit":
                    result = submit(job,save,token,a.approve)
                elif a.mode=="check":
                    result = check(job,save,token)
                elif job and not job.get("mode"):
                    result = dict(legacy=True,status=job["phase"],accepted=False,no_resubmit=True)
                else:
                    result = describe(job)
        print(json.dumps(result,ensure_ascii=False))
        return 0
    except (Exception,SystemExit) as exc:
        code = exc.code if isinstance(exc,(Problem,ArrivalError)) else type(exc).__name__
        if isinstance(exc,StateError):
            code = str(exc)
        phase = job.get("phase","none") if isinstance(job,dict) else "unknown"
        print(json.dumps(dict(error=code,phase=phase,accepted=False,
                              do_not_resubmit=phase!="planned"),ensure_ascii=False),file=sys.stderr)
        return 1
