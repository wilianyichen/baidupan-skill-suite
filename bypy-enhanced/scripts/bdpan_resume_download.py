"""Crash-resumable Baidu downloads using authenticated, bounded HTTP byte ranges.

The caller supplies a trusted SHA-256. The state file contains only local paths,
object identity, counters and digests. Never persist a token or a signed URL.
"""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import sys
import tempfile
from urllib.parse import urljoin

import requests

from bdpan_download import (DownloadError, _check, _check_written, _identity,
                            _meta, _number, _payload_status, _REDIRECT,
                            _target, _validate_link)
from bdpan_protection import sync_parent
from bdpan_transfer import _local_dir, _lookup, _manifest, _name

_INTERVAL = 1024 * 1024


def _regular(path, handle=None):
    s = path.lstat()
    _check(stat.S_ISREG(s.st_mode) and s.st_nlink == 1 and
           not getattr(s, "st_file_attributes", 0) & 0x400,
           "disk", "状态或暂存件不是独立普通文件")
    if handle is not None:
        _check(os.path.samestat(s, os.fstat(handle.fileno())),
               "disk", "暂存件身份发生变化")
    return s


def _read(path):
    _check(_regular(path).st_size <= 65536, "state", "状态文件过大")
    with path.open("rb") as f:
        _regular(path, f)
        result = json.loads(f.read(65537), object_pairs_hook=_manifest)
    _check(isinstance(result, dict), "state", "状态无效")
    return result


def _publish(tmp, dest):
    _target(dest)
    if os.name == "nt":
        os.rename(tmp, dest)  # Windows refuses if dest was created meanwhile.
    else:
        os.link(tmp, dest)
        tmp.unlink()


def _save(path, previous, record):
    f = tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=path.parent,
                                    prefix=".bdpan-checkpoint-", delete=False)
    tmp = Path(f.name)
    try:
        with f:
            json.dump(record, f, ensure_ascii=False)
            f.flush()
            os.fsync(f.fileno())
        if previous is None:
            _publish(tmp, path)
        else:
            _check(_read(path) == previous, "state", "状态已变动")
            os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)
    return record


def _lock(f):
    """OS locks are automatically released on process termination."""
    try:
        if os.name == "nt":
            import msvcrt
            f.seek(0)
            msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        raise DownloadError("busy", "暂存件已有下载任务在使用") from None


def _validate_response(r, start, total):
    if r.status_code not in (200, 206):
        _payload_status(r)
    if start:
        _check(r.status_code == 206, "range", "服务端未接受断点请求，拒绝追加")
    if r.status_code == 206:
        value = r.headers.get("Content-Range", "")
        m = re.fullmatch(r"bytes ([0-9]+)-([0-9]+)/([0-9]+)", value, re.I)
        _check(m and tuple(map(int, m.groups())) == (start, total - 1, total),
               "range", "Content-Range 起点、终点或总长度不符")
    else:
        _check("Content-Range" not in r.headers,
               "range", "完整响应包含异常区间")
    _check(r.headers.get("Content-Encoding", "identity").lower() == "identity",
           "encoding", "拒绝编码后的字节流")
    if "Content-Length" in r.headers:
        _check(_number(r.headers["Content-Length"]) == total - start,
               "size", "响应字节数不符")


def _fetch(client, token, ident, start, consume):
    url = _meta(client, ident, token)
    headers = {"User-Agent": "pan.baidu.com", "Accept-Encoding": "identity"}
    if start:
        headers["Range"] = f"bytes={start}-{ident[2]-1}"
    for hop in range(6):
        _validate_link(url, token, hop == 0)
        params = {"access_token": token} if not hop else None
        with client.get(url, params=params, headers=headers, stream=True,
                        timeout=(15, 90), allow_redirects=False) as r:
            if r.status_code in _REDIRECT:
                location = r.headers.get("Location")
                _check(location, "redirect", "重定向缺少地址")
                url = urljoin(url, location)
                continue
            _validate_response(r, start, ident[2])
            consume(r.iter_content(256 * 1024))
            return r.status_code, r.headers.get("Content-Range")
    raise DownloadError("redirect", "下载重定向次数超限")


def _file_id(attrs):
    return [str(attrs.st_dev), str(attrs.st_ino)]


def _recheck_published(dest, part, saved, total, expected):
    """Only recognize our own finished file. Never overwrite, rename or adopt a copy."""
    _check(not os.path.lexists(part) and saved["committed"] == total
           and saved.get("prefix_sha256") == expected
           and (total or saved["status"] == "verified" or saved.get("payload_verified") is True),
           "exists", "目标已存在，无法确认归属")
    before = _regular(dest)
    original = saved.get("part_id")
    if saved["status"] == "verified":
        original = saved.get("published_id", original)
    _check(before.st_ino and _file_id(before) == original,
           "exists", "已有目标与断点身份不符")
    _check_written(dest, total, expected)
    after = _regular(dest)
    _check(os.path.samestat(before, after) and before.st_size == after.st_size
           and before.st_mtime_ns == after.st_mtime_ns,
           "disk", "目标在复核期间发生变化")
    return dict(bytes=total, sha256=expected, sha256_verified=True, resumed_from=total,
                transferred=0, http_status=None, content_range=None, output=str(dest),
                rechecked=True)


def resume(remote, local, state_file, expected, list_files, get_token, *, progress=None):
    """A progress callback can pause by raising at a durable, pre-publication boundary."""
    _check(progress is None or callable(progress), "state", "无效的进度回调")
    _check(re.fullmatch(r"[a-fA-F0-9]{64}", expected), "sha256", "需要可信完整 SHA-256")
    expected = expected.lower()
    state = Path(state_file)
    dest = Path(local).absolute()
    _check(state.is_absolute() and state != dest, "path", "状态须为独立的绝对路径")
    for p in (dest, state):
        _name(p.name)
        _local_dir(p.parent, create=True)
    part_key = hashlib.sha256(os.fsencode(os.path.normcase(str(state)))).hexdigest()
    part = dest.with_name(".bdpan-" + part_key[:24] + ".part")
    _check(part not in (state, dest), "path", "状态、目标与暂存不能同名")
    saved = _read(state) if os.path.lexists(state) else None
    if saved is None or not os.path.lexists(dest):
        _target(dest)
    ident = _identity(_lookup(list_files, remote, False))
    fid, path, total = ident
    base = dict(schema="baidu-resume-download-v1", remote=path, fs_id=str(fid),
                bytes=total, local=str(dest), part=str(part), sha256=expected)
    start = 0
    if saved is not None:
        _check(all(saved.get(k) == v for k, v in base.items()) and
               saved.get("status") in ("partial", "verified"), "state", "远端身份、目标路径或预期摘要已改变")
        start = saved.get("committed")
        _check(type(start) is int and 0 <= start <= total, "state", "无效的断点位置")
        if os.path.lexists(dest):
            return _recheck_published(dest, part, saved, total, expected)
        _check(saved["status"] == "partial", "state", "已完成的下载目标缺失")
        _regular(part)
    digest = hashlib.sha256()
    transferred = 0
    status = content_range = None
    with part.open("r+b" if saved is not None else "x+b") as f:
        _lock(f)
        attrs = _regular(part, f)
        base["part_id"] = _file_id(attrs)
        if saved is not None:
            _check(saved.get("part_id") == base["part_id"] and start <= attrs.st_size <= total
                   and attrs.st_size - start <= _INTERVAL, "disk", "暂存件身份或长度异常")
            remaining = start
            while remaining:
                block = f.read(min(remaining, _INTERVAL))
                _check(block, "disk", "已提交部分意外截断")
                digest.update(block)
                remaining -= len(block)
            _check(digest.hexdigest() == saved.get("prefix_sha256"),
                   "disk", "断点前缀校验失败，已保留现场")
        else:
            os.fsync(f.fileno())
            sync_parent(part)
            saved = _save(state, None, dict(base, committed=0, status="partial",
                                            prefix_sha256=digest.hexdigest()))
            sync_parent(state)
        if progress is not None:
            progress("partial", start, total)

        def checkpoint(complete=False):
            nonlocal saved
            f.flush()
            os.fsync(f.fileno())
            _regular(part, f)
            saved = _save(state, saved, dict(base, status="partial", committed=f.tell(),
                                             prefix_sha256=digest.hexdigest(), payload_verified=complete))
            sync_parent(state)
            if progress is not None:
                progress("partial", saved["committed"], total)

        def consume(blocks):
            nonlocal transferred
            # Only a verified response may replace an uncommitted tail.
            current = _regular(part, f)
            _check(os.path.samestat(attrs, current) and attrs.st_size == current.st_size
                   and attrs.st_mtime_ns == current.st_mtime_ns and _read(state) == saved,
                   "disk", "恢复前暂存件或断点已变化")
            f.seek(start)
            if attrs.st_size > start:
                f.truncate(start)
            for block in blocks:
                _check(start + transferred + len(block) <= total,
                       "size", "下载长度超出预期")
                while block:
                    count = min(len(block), _INTERVAL - (f.tell() - saved["committed"]))
                    _check(count > 0 and f.write(block[:count]) == count,
                           "io", "下载暂存写入失败")
                    digest.update(block[:count])
                    block = block[count:]
                    transferred += count
                    if f.tell() - saved["committed"] == _INTERVAL and f.tell() < total:
                        checkpoint()
            _check(start + transferred == total, "size", "下载长度不足")
            _check(digest.hexdigest() == expected, "sha256", "下载件与可信摘要不一致")
            checkpoint(complete=True)

        if start < total or (total == 0 and saved.get("payload_verified") is not True):
            token = get_token()
            _check(isinstance(token, str) and token.strip(), "auth", "缺少应用授权")
            with requests.Session() as session:
                session.trust_env = False
                status, content_range = _fetch(session, token, ident, start, consume)
    _check(digest.hexdigest() == expected, "sha256", "完整摘要校验失败")
    _check_written(part, total, expected)
    final = _regular(part)
    _check(base["part_id"] == _file_id(final) and _read(state) == saved,
           "disk", "发布前临时件已变化")
    _publish(part, dest)
    sync_parent(dest)
    published = _regular(dest)
    if not os.path.samestat(final, published):
        # Windows exFAT can assign a new file ID on rename. Bind that ID only
        # after a successful no-overwrite publication and a fresh content check.
        _check_written(dest, total, expected)
        after = _regular(dest)
        _check(os.path.samestat(published, after) and published.st_mtime_ns == after.st_mtime_ns,
               "disk", "发布后的文件在复核期间发生变化")
    receipt = dict(bytes=total, sha256=expected, sha256_verified=True,
                   resumed_from=start, transferred=transferred, http_status=status,
                   content_range=content_range, output=str(dest))
    _save(state, saved, dict(saved, status="verified", published_id=_file_id(published), **receipt))
    sync_parent(state)
    return receipt


def cli(argv, list_files, get_token):
    parser = argparse.ArgumentParser(prog="bdpan_enhanced.py resume-download")
    parser.add_argument("remote")
    parser.add_argument("local")
    parser.add_argument("--state", required=True, help="绝对路径，续传时复用同一状态文件")
    parser.add_argument("--sha256", required=True, help="独立取得的整文件 SHA-256")
    args = parser.parse_args(argv[1:])
    try:
        result = resume(args.remote, args.local, args.state, args.sha256, list_files, get_token)
        print(json.dumps(result, ensure_ascii=False))
        return 0
    except DownloadError as exc:
        print(str(exc), file=sys.stderr)
    except requests.RequestException:
        print("传输中断，保留已提交断点", file=sys.stderr)
    except Exception as exc:
        print(f"续传停止，请检查路径、状态及权限 ({type(exc).__name__})", file=sys.stderr)
    return 1
