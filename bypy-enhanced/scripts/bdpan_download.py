"""Baidu Netdisk filemetas -> dlink download, no overwrites or credential logging.

Protocol: https://pkg.go.dev/github.com/baidu-netdisk/baidu-drive-sdk-go/baidudriver/api#DownloadService.Meta
"""
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import tempfile
from urllib.parse import parse_qsl, urljoin, urlsplit

import requests


_META = "https://pan.baidu.com/rest/2.0/xpan/multimedia"
_REDIRECT = {301, 302, 303, 307, 308}


class DownloadError(Exception):
    """Safe for a CLI. Do not attach requests objects, URLs or raw error text."""

    def __init__(self, code, message):
        self.code = code
        self.message = message
        super().__init__(f"{message} [{code}]")


def _check(condition, code, message):
    if not condition:
        raise DownloadError(code, message)


def _number(value):
    _check(re.fullmatch(r"[0-9]{1,20}", str(value)), "identity", "缺少有效的文件 ID 或字节数")
    return int(value)


def _api_code(obj):
    if isinstance(obj, dict):
        for key in ("errno", "error_code"):
            value = obj.get(key)
            if re.fullmatch(r"-?[0-9]{1,8}", str(value)) and int(value):
                return int(value)
    return None


def _reject(step, code, status):
    reason = "接口返回错误"
    if code in (9013, 31326):
        reason = "下载授权受限，请检查官方账号安全提示，已停止重试"
    elif code in (-6, 110, 111) or status == 401:
        reason = "请检查应用授权"
    elif status == 403:
        reason = "下载请求被拒绝"
    raise DownloadError(code or status, f"{step} HTTP {status}，{reason}")


def _payload_status(response):
    if response.status_code != 200:
        # Bound the error input. Never forward the response text or the signed URL.
        try:
            first = next(response.iter_content(4096), b"")
            code = _api_code(json.loads(first))
        except (ValueError, TypeError, requests.RequestException):
            code = None
        _reject("下载文件", code, response.status_code)


def _identity(row):
    _check(isinstance(row, dict) and row.get("isdir") in (0, "0"),
           "identity", "必须是普通文件")
    path = row.get("path")
    _check(isinstance(path, str) and path.startswith("/") and
           not set(path.split("/")[1:]).intersection({"", ".", ".."}) and
           "\\" not in path and "\x00" not in path, "identity", "云端路径非法")
    for field in ("server_filename", "filename"):
        _check(not row.get(field) or row[field] == path.rsplit("/", 1)[1],
               "identity", "文件名与云端路径不一致")
    fid = _number(row.get("fs_id"))
    _check(fid > 0, "identity", "文件 ID 无效")
    return fid, path, _number(row.get("size"))


def _meta(session, identity, token):
    params = {"method": "filemetas", "access_token": token,
              "fsids": json.dumps([identity[0]]), "dlink": "1"}
    with session.get(_META, params=params, timeout=(15, 45), allow_redirects=False) as r:
        try:
            obj = r.json()
        except ValueError:
            obj = None
        code = _api_code(obj)
        if r.status_code != 200 or code:
            _reject("申请下载链接", code, r.status_code)
        _check(isinstance(obj, dict) and str(obj.get("errno")) == "0" and
               isinstance(obj.get("list"), list) and len(obj["list"]) == 1,
               "metadata", "下载元数据不完整")
        row = obj["list"][0]
        if _api_code(row):
            _reject("申请下载链接", _api_code(row), r.status_code)
        _check(_identity(row) == identity, "identity", "目录与下载元数据不一致")
        return row.get("dlink")


def _validate_link(link, token, initial):
    _check(isinstance(link, str) and not re.search(r"[\x00-\x20\\]", link),
           "link", "下载链接缺失或格式异常")
    u = urlsplit(link)
    host = u.hostname or ""
    trusted = host == "pan.baidu.com" or host.endswith(".pcs.baidu.com")
    if not initial:
        trusted = trusted or host.endswith(".baidupcs.com")
    _check(u.scheme == "https" and trusted and u.port in (None, 443)
           and not u.fragment and "@" not in u.netloc
           and re.fullmatch(r"[a-z0-9-]+(?:\.[a-z0-9-]+)*", host),
           "link", "拒绝非预期下载地址")
    keys = {k.lower() for k, _ in parse_qsl(u.query, keep_blank_values=True)}
    _check(not keys.intersection({"access_token", "refresh_token", "client_secret"})
           and (initial or len(token) < 8 or token not in link),
           "link", "拒绝带有额外凭据的下载地址")


def _stream(session, link, token, file, expected):
    # As required by Baidu's official DownloadService.Download.
    headers = {"User-Agent": "pan.baidu.com", "Accept-Encoding": "identity"}
    for hop in range(6):
        _validate_link(link, token, hop == 0)
        params = {"access_token": token} if hop == 0 else None
        with session.get(link, params=params, headers=headers, stream=True,
                         timeout=(15, 90), allow_redirects=False) as r:
            if r.status_code in _REDIRECT:
                location = r.headers.get("Location")
                _check(location, "redirect", "重定向缺少地址")
                link = urljoin(link, location)
                continue
            _payload_status(r)
            length = r.headers.get("Content-Length")
            if length is not None:
                _check(_number(length) == expected, "size", "远端响应长度不符")
            received = 0
            digest = hashlib.sha256()
            for block in r.iter_content(256 * 1024):
                received += len(block)
                _check(received <= expected, "size", "下载长度超出预期")
                file.write(block)
                digest.update(block)
            _check(received == expected, "size", "文件回读不完整")
            return digest.hexdigest()
    raise DownloadError("redirect", "下载重定向次数超限")


def _target(path):
    dest = Path(path).absolute()
    _check(".." not in dest.parts and dest.name and not dest.is_reserved() and
           (os.name != "nt" or (":" not in dest.name and not dest.name.endswith((" ", ".")))),
           "path", "目标文件名非法")
    for parent in reversed(dest.parents):
        attrs = parent.lstat()
        _check(stat.S_ISDIR(attrs.st_mode) and not getattr(attrs, "st_file_attributes", 0) & 0x400,
               "path", "目标路径必须是已存在的非链接目录")
    _check(not os.path.lexists(dest), "exists", "目标已存在，未覆盖或续写")
    return dest


def _check_written(temp, expected_size, received_digest):
    """Reopen the flushed temporary file and verify every stored byte before publishing."""
    attrs = temp.lstat()
    _check(stat.S_ISREG(attrs.st_mode) and attrs.st_nlink == 1 and
           not getattr(attrs, "st_file_attributes", 0) & 0x400,
           "disk", "暂存文件已被替换或出现链接")
    _check(attrs.st_size == expected_size, "size", "本地文件长度不符")
    disk_digest = hashlib.sha256()
    with temp.open("rb") as written:
        for block in iter(lambda: written.read(1024 * 1024), b""):
            disk_digest.update(block)
    _check(disk_digest.hexdigest() == received_digest,
           "disk", "本地暂存件与下载流的 SHA-256 不一致")


def _receive(session, identity, dest, token, expected_sha256):
    link = _meta(session, identity, token)
    # Even a zero-length file must go through an authorized, successful response.
    f = tempfile.NamedTemporaryFile(dir=dest.parent, prefix=".bdpan-", suffix=".part", delete=False)
    temp = Path(f.name)
    try:
        with f:
            digest = _stream(session, link, token, f, identity[2])
            _check(expected_sha256 is None or digest == expected_sha256.lower(),
                   "sha256", "下载件 SHA-256 与给定摘要不一致")
            f.flush()
            os.fsync(f.fileno())
        _check_written(temp, identity[2], digest)
        _target(dest)
        if os.name == "nt":
            # On Windows os.rename fails if the destination already exists.
            os.rename(temp, dest)
            temp = None
        else:
            os.link(temp, dest)
        return {"bytes": identity[2], "sha256": digest,
                "sha256_verified": expected_sha256 is not None}
    finally:
        if temp is not None:
            temp.unlink(missing_ok=True)


def download_file(info, output, token, *, expected_sha256=None, session=None):
    """Use a list row and a fresh local file path. The caller must create the parent.

    Supply a dedicated, unauthenticated HTTP session only for transport injection.
    'sha256_verified' means the full byte stream matched an independently supplied hash.
    """
    try:
        _check(isinstance(token, str) and token.strip(), "auth", "缺少应用授权")
        _check(expected_sha256 is None or (isinstance(expected_sha256, str) and
               re.fullmatch(r"[a-fA-F0-9]{64}", expected_sha256)),
               "sha256", "预期 SHA-256 格式有误")
        dest = _target(output)
        identity = _identity(info)
        if session is not None:
            return _receive(session, identity, dest, token, expected_sha256)
        with requests.Session() as client:
            client.trust_env = False
            return _receive(client, identity, dest, token, expected_sha256)
    except DownloadError:
        raise
    except requests.RequestException:
        raise DownloadError("network", "下载连接或传输中断") from None
    except FileExistsError:
        raise DownloadError("exists", "目标已存在，未覆盖") from None
    except OSError:
        raise DownloadError("io", "请检查本地路径、权限或可用空间") from None
    except Exception:
        raise DownloadError("invalid", "下载参数或服务端响应无效") from None
